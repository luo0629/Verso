"""Bind one director submission to its frozen scene after the model action is journaled."""

import logging
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.agents.contracts import ScriptContent
from app.application.agent_runtime.runtime import AgentSubmission
from app.application.director_planning import plan_materials
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest, AgentUserMessage
from app.domain.agent_runtime import DECISION_INSTRUCTIONS
from app.domain.director_creation import DirectorFragment
from app.domain.director_planning import DirectorPlan
from app.domain.director_revision import DirectorWorkingFragment
from app.domain.director_submission import (
    PERFORMANCE_SUBMISSION,
    SCENE_SUBMISSION,
    PerformanceSubmission,
    SceneSubmission,
)

logger = logging.getLogger(__name__)
SCENE_CORRECTIONS = 3
_CORRECTIONS = {
    "DIRECTOR_EVIDENCE_RANGE": ("evidence_indices", "序号必须在给出的证据范围内，从 1 开始。"),
    "DIRECTOR_EVIDENCE_DUPLICATE": ("evidence_indices", "删除重复序号，每份依据只能引用一次。"),
    "DIRECTOR_EVIDENCE_MISSING": ("evidence_indices", "须同时引用本场剧本、视觉规范和生产能力。"),
    "DIRECTOR_SCENE_DIALOGUE": ("shots.dialogue_line_ids", "移除其他场景的台词，只引用本场对白。"),
    "DIRECTOR_SCENE_CONTENT": ("shots", "核对镜头字段、连续编号和动作衔接，保留完整动作。"),
    "DIRECTOR_FRAGMENT_DURATION": ("shots.duration_ms", "按本场计划重新分配镜头时长。"),
    "DIRECTOR_FRAGMENT_REFERENCE": (
        "shots.dialogue_line_ids / characters / assets",
        "逐镜核对本场原台词编号、出镜说话人及角色与场景的资产绑定。",
    ),
    "GATEWAY_INVALID_RESPONSE": (
        "result",
        "按字段路径修正缺失或类型错误的字段，遵循本场输出格式。",
    ),
}


def check_scope(
    fragment: DirectorFragment | DirectorWorkingFragment,
    plan_id: UUID,
    plan: DirectorPlan,
    scene_no: int,
) -> None:
    if fragment.plan_loop_id != plan_id:
        raise DomainError("DIRECTOR_FRAGMENT_PLAN", "工作稿与原导演计划不一致", 409)
    if fragment.scene_id != plan.scenes[scene_no - 1].scene_id:
        raise DomainError("DIRECTOR_FRAGMENT_SCENE_ID", "工作稿与原场景身份不一致", 409)
    if fragment.scene_no != scene_no:
        raise DomainError("DIRECTOR_FRAGMENT_SCENE_NO", "工作稿与原场景序号不一致", 409)
    if not {item.model_dump_json() for item in fragment.evidence} <= {
        item.model_dump_json() for item in plan.evidence
    }:
        raise DomainError("DIRECTOR_FRAGMENT_EVIDENCE", "镜头须引用已保存计划的精确证据", 422)


def scene_submission[T: (DirectorFragment, DirectorWorkingFragment)](
    db: Session,
    request: AgentModelRequest,
    plan_id: UUID,
    plan: DirectorPlan,
    script: ScriptContent,
    scene_no: int,
    fragment_model: type[T],
    *,
    performance: bool = False,
    previous_count: int = 0,
) -> AgentSubmission[T]:
    scene = script.scenes[scene_no - 1]
    first = request.messages[0]
    if not isinstance(first, AgentUserMessage) or first.data.get("plan_loop_id") != str(plan_id):
        raise DomainError("DIRECTOR_FRAGMENT_PLAN", "工作稿引用的计划编号与冻结输入不一致", 409)
    if first.data.get("plan") != plan.model_dump(mode="json"):
        raise DomainError("DIRECTOR_FRAGMENT_PLAN", "工作稿引用的计划与冻结输入不一致", 409)
    if scene.scene_no != scene_no:
        raise DomainError("DIRECTOR_FRAGMENT_SCENE_NO", "原场景序号与当前场次不一致", 409)
    if scene.scene_id != plan.scenes[scene_no - 1].scene_id:
        raise DomainError("DIRECTOR_FRAGMENT_SCENE_ID", "原场景与计划场景不一致", 409)
    if first.data.get("scene") != scene.model_dump(mode="json"):
        raise DomainError("DIRECTOR_SCRIPT_INVALID", "本场剧本与冻结输入不一致", 409)

    script_indices: list[int] = [
        i for i, item in enumerate(plan.evidence, 1) if item.source_kind == "SCRIPT"
    ]
    # The planner checked whole-script coverage. With paged research, locate this scene's page.
    if len(script_indices) > 1:
        materials = plan_materials(db, plan_id)
        script_indices = [
            i
            for i in script_indices
            if any(
                row["scene_id"] == scene.scene_id
                for row in materials.get(plan.evidence[i - 1].model_dump_json(), {}).get(
                    "scenes", []
                )
            )
        ]
    if not script_indices:
        raise DomainError("DIRECTOR_PLAN_EVIDENCE", "计划缺少本场剧本依据", 409)
    foreign_lines = {
        line.line_id
        for other in script.scenes
        if other.scene_id != scene.scene_id
        for line in other.dialogue
    }

    def bind(value: BaseModel) -> T:
        assert isinstance(value, SceneSubmission)
        indices = value.evidence_indices
        if any(i < 1 or i > len(plan.evidence) for i in indices):
            raise DomainError("DIRECTOR_EVIDENCE_RANGE", "证据序号越界", 422)
        if len(set(indices)) != len(indices):
            raise DomainError("DIRECTOR_EVIDENCE_DUPLICATE", "证据序号重复", 422)
        evidence = [plan.evidence[i - 1] for i in indices]
        if set(indices).isdisjoint(script_indices) or not {"VISUAL", "CAPABILITY"} <= {
            item.source_kind for item in evidence
        }:
            raise DomainError("DIRECTOR_EVIDENCE_MISSING", "缺少本场制作依据", 422)
        if any(foreign_lines.intersection(shot.dialogue_line_ids) for shot in value.shots):
            raise DomainError("DIRECTOR_SCENE_DIALOGUE", "台词来自其他场景", 422)
        scope = {"scene_id": scene.scene_id, "scene_no": scene_no}
        shots = [shot.model_dump(mode="json") | scope for shot in value.shots]
        # Only a complete, unambiguous global sequence can be mapped to local slots.
        if (
            previous_count
            and len(shots) > 1
            and all(
                shot["shot_no"] == previous_count + index for index, shot in enumerate(shots, 1)
            )
        ):
            for index, shot in enumerate(shots, 1):
                shot["shot_no"] = index
                if performance and index > 1:
                    detail = shot["performance"]
                    if detail["continuity_from_shot"] == previous_count + index - 1:
                        detail["continuity_from_shot"] = index - 1
        try:
            return fragment_model.model_validate(
                {
                    **scope,
                    "plan_loop_id": plan_id,
                    "shots": shots,
                    "evidence": evidence,
                }
            )
        except ValidationError as exc:
            logger.warning(
                "director run=%s scene=%d invalid fields=%s",
                request.run_id,
                scene_no,
                [issue["loc"] for issue in exc.errors(include_input=False)[:5]],
            )
            raise DomainError("DIRECTOR_SCENE_CONTENT", "镜头内容不符合分镜要求", 422) from None

    def feedback(code: str, attempt: int, issues: str | None) -> AgentUserMessage | None:
        if code not in _CORRECTIONS:
            return None
        field, hint = _CORRECTIONS[code]
        if issues == "$:value_error":
            hint = DECISION_INSTRUCTIONS
        elif issues and ("extra_forbidden" in issues or "$.result." not in issues):
            return None
        logger.warning(
            "director run=%s scene=%d field=%s code=%s corrections=%d",
            request.run_id,
            scene_no,
            issues or field,
            code,
            attempt - 1,
        )
        if attempt > SCENE_CORRECTIONS:
            return None
        return AgentUserMessage(
            data={
                "scene_correction": {
                    "scene_no": scene_no,
                    "attempt": attempt,
                    "limit": SCENE_CORRECTIONS,
                    "code": code,
                    "field": issues or field,
                    "correction": hint,
                    "target_duration_ms": plan.scenes[scene_no - 1].estimated_duration_ms,
                    "evidence_count": len(plan.evidence),
                    "script_indices": [*script_indices],
                }
            }
        )

    return AgentSubmission(
        schema_version=PERFORMANCE_SUBMISSION if performance else SCENE_SUBMISSION,
        model=PerformanceSubmission if performance else SceneSubmission,
        bind=bind,
        feedback=feedback,
    )
