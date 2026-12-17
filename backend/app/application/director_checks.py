"""Server-owned director check seeds and bounded, read-only local patch previews."""

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.agent_tools import AgentToolContext, AgentToolDefinition
from app.application.director_validation import check_work
from app.application.generation_leases import clock
from app.application.model_gateway import utc
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.director_creation import ITERATIVE_DIRECTOR_VERSIONS
from app.domain.director_revision import (
    CHECK_TOOL,
    DirectorCheckParameters,
    DirectorCheckResult,
    DirectorIssue,
    DirectorRevisionSeed,
    DirectorWorkingStoryboard,
)
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import WorkflowRun


def project_director_observation(observation: dict, phase: object) -> None:
    """The seed or investigation tool supplies the script. Trim only the model's copy."""
    if phase not in (
        "PLANNING_ONLY",
        "CHECK_DIRECTOR",
        "DIRECT_WORKING_SCENE",
        "DIRECT_SCENE_ONLY",
    ):
        return
    observation["task_context"]["required"]["local"].pop("script", None)
    if observation["startup"]:
        observation["startup"]["startup_input"].pop("script", None)
    for evidence in observation["evidence"]:
        research = evidence.get("director_investigation", {})
        for item in research.get("result", {}).get("materials", []):
            if item["source_kind"] == "SCRIPT":
                content = item.pop("content", {})
                item["scene_ids"] = [scene["scene_id"] for scene in content.get("scenes", [])]


def revision_view(data: dict) -> dict:
    """Show the model the current repair scope. The tool checks the entire sealed source."""
    issues = data["checks"]["issues"]
    scenes = data["source"]["scenes"]
    focus = next((issue["scene_id"] for issue in issues if issue["scene_id"]), None)
    if issues and not focus:
        # A global conflict may need evidence from multiple scenes.
        return data | {"repair_scene_id": None}
    overview = []
    adjacent = {}
    for index, scene in enumerate(scenes):
        if scene["scene_id"] == focus:
            adjacent = {
                "previous": scenes[index - 1]["shots"][-1] if index else None,
                "next": scenes[index + 1]["shots"][0] if index + 1 < len(scenes) else None,
            }
            overview.append(scene)
            continue
        shots = scene["shots"]
        overview.append(
            {
                "scene_id": scene["scene_id"],
                "scene_no": scene["scene_no"],
                "shot_count": len(shots),
                "first_shot_no": shots[0]["shot_no"],
                "last_shot_no": shots[-1]["shot_no"],
            }
        )
    view = data | {"source": {"scenes": overview}, "repair_scene_id": focus}
    for key in ("script", "plan"):
        view[key] = data[key] | {
            "scenes": [scene for scene in data[key]["scenes"] if scene["scene_id"] == focus]
        }
    if adjacent:
        view["adjacent_shots"] = adjacent
    return view


def check_seed(db: Session, run: WorkflowRun, key: str) -> tuple[AgentLoop, DirectorRevisionSeed]:
    from app.application.director_performance import director_contracts

    contracts = director_contracts(run.workflow_version)
    if run.workflow_version not in ITERATIVE_DIRECTOR_VERSIONS:
        raise DomainError("DIRECTOR_REVISION_SCOPE", "此运行未授权导演检查修订", 422)
    loop = db.scalar(
        select(AgentLoop).where(
            AgentLoop.run_id == run.id,
            AgentLoop.operation_sha256
            == digest({"run": str(run.id), "stage": "storyboard", "operation": key}),
        )
    )
    try:
        if loop is None:
            raise ValueError
        request = loop.seed_json
        if (
            request["agent_name"] != "director"
            or request["result_schema_version"] != contracts.revision_version
        ):
            raise ValueError
        seed = contracts.revision_seed.model_validate(request["messages"][0]["data"])
        if (
            seed.operation_key != key
            or digest(seed.source.model_dump(mode="json")) != seed.source_sha256
        ):
            raise ValueError
    except (ValidationError, ValueError, KeyError, IndexError):
        raise DomainError(
            "DIRECTOR_REVISION_SCOPE", "检查必须引用原精确持久评价操作", 422
        ) from None
    return loop, seed


def merge_patch(
    seed: DirectorRevisionSeed, parameters: DirectorCheckParameters
) -> DirectorWorkingStoryboard:
    if (
        parameters.operation_key != seed.operation_key
        or parameters.source_sha256 != seed.source_sha256
    ):
        raise DomainError("DIRECTOR_REVISION_SCOPE", "补丁不能更换操作或精确来源哈希", 422)
    patch = parameters.patch
    if patch is None:
        return seed.source.model_copy(deep=True)
    if seed.remaining_patches == 0:
        raise DomainError("DIRECTOR_REVISION_EXHAUSTED", "修订次数已耗尽，须携问题转人工", 409)
    selected = next(
        (scene for scene in seed.source.scenes if scene.scene_id == patch.scene_id), None
    )
    if (
        selected is None
        or not 0 <= patch.start <= patch.end <= len(selected.shots)
        or (patch.start == patch.end and not patch.shots)
        or len(selected.shots) - (patch.end - patch.start) + len(patch.shots) == 0
    ):
        raise DomainError("DIRECTOR_PATCH_SCOPE", "补丁须选择同一场景内的连续范围且保留场景", 422)
    if any(
        shot.scene_id != selected.scene_id or shot.scene_no != selected.scene_no
        for shot in patch.shots
    ):
        raise DomainError("DIRECTOR_PATCH_SCOPE", "替换镜头不能更换所选场景身份", 422)
    work = seed.source.model_copy(deep=True)
    scene = next(scene for scene in work.scenes if scene.scene_id == patch.scene_id)
    scene.shots[patch.start : patch.end] = [shot.model_copy(deep=True) for shot in patch.shots]
    number = 0
    for scene in work.scenes:
        for slot, shot in enumerate(scene.shots):
            number += 1
            shot.shot_no = number
            # An insertion or deletion shifts the references in all later scenes too.
            if hasattr(shot, "performance"):
                shot.performance.continuity_from_shot = number - 1 if slot else None
    work = type(seed.source).model_validate(work.model_dump(mode="json"))
    if work == seed.source:
        raise DomainError("DIRECTOR_PATCH_EMPTY", "补丁须实际修订工作稿", 422)
    return work


def director_check_tool(settings: Settings, workflow_version: str = "") -> AgentToolDefinition:
    from app.application.director_performance import director_contracts

    contracts = director_contracts(workflow_version)

    def check(context: AgentToolContext, parameters) -> dict:
        assert isinstance(parameters, contracts.parameters)
        run = context.db.get(WorkflowRun, context.run_id)
        assert run is not None
        loop, seed = check_seed(context.db, run, parameters.operation_key)
        # Resuming keeps the last durable status until the next outcome. The live
        # fenced lease distinguishes execution from an unanswered or abandoned pause.
        if (
            loop.status not in {"RUNNING", "WAITING_HUMAN", "WAITING_EXTERNAL", "RECOVERY_REQUIRED"}
            or loop.lease_token is None
            or loop.lease_expires_at is None
            or utc(loop.lease_expires_at) <= clock(context.db)
        ):
            raise DomainError("DIRECTOR_REVISION_SCOPE", "只能检查当前活动的导演评价操作", 422)
        # Recheck live permission and frozen input even when the patch itself is malformed.
        from app.application.director_validation import revision_input

        revision_input(context.db, run, seed.plan, settings)
        checksum = digest(parameters.model_dump(mode="json"))
        try:
            work = merge_patch(seed, parameters)
        except (DomainError, ValueError) as exc:
            result = DirectorCheckResult(
                accepted=False,
                valid=False,
                check_sha256=checksum,
                issue_count=1,
                issues_truncated=False,
                issues=[
                    DirectorIssue(
                        code=exc.code if isinstance(exc, DomainError) else "DIRECTOR_PATCH_INVALID",
                        message=exc.message
                        if isinstance(exc, DomainError)
                        else "补丁中的镜头字段不符合分镜要求",
                    )
                ],
            )
        else:
            result = check_work(context.db, run, work, seed.plan, settings, checksum)
        return result.model_dump(mode="json")

    return AgentToolDefinition(
        name=CHECK_TOOL,
        allowed_agents=frozenset({"director"}),
        allowed_steps=frozenset({"storyboard"}),
        parameters_model=contracts.parameters,
        result_model=DirectorCheckResult,
        scope_validator=lambda context, parameters: None,
        handler=check,
    )
