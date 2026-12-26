"""Located, deterministic checks reuse the original shot, asset and duration contracts."""

from typing import TypedDict

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.agents.contracts import (
    ScriptContent,
    ShotContent,
    StoryboardContent,
    continuous_predecessor,
    motion_problem,
    read_script_content,
)
from app.application.content_duration import duration_bounds
from app.application.content_references import validate_storyboard_assets
from app.application.director_research import approved_input
from app.application.gateway_text import execution_actor
from app.application.short_drama_director import short_drama_media_issues
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.director_planning import DirectorPlan
from app.domain.director_revision import (
    DirectorCheckResult,
    DirectorIssue,
    DirectorMetrics,
    DirectorRepair,
    DirectorRepairBasis,
    DirectorSceneMetrics,
    DirectorWorkingStoryboard,
)
from app.domain.versions import digest
from app.persistence.models import Episode, WorkflowRun


class _ShotLocation(TypedDict):
    scene_id: str
    slot: int


def revision_input(
    db: Session, run: WorkflowRun, plan: DirectorPlan, settings: Settings
) -> ScriptContent:
    script, _ = approved_input(db, run, execution_actor(db, run), settings)
    if script.id != plan.script_version_id or digest(script.content_json) != plan.script_sha256:
        raise DomainError("DIRECTOR_REVISION_SCOPE", "检查须保留原精确批准剧本和计划", 409)
    return read_script_content(script.content_json)


def repair_issues(
    issues: list[DirectorIssue],
    work: DirectorWorkingStoryboard,
    script: ScriptContent,
    plan: DirectorPlan,
) -> list[DirectorIssue]:
    """Derive repair scope only from the checked draft and its approved inputs."""
    scenes = {s.scene_id: s for s in work.scenes}
    lines = {s.scene_id: [line.line_id for line in s.dialogue] for s in script.scenes}
    durations = {s.scene_id: s.estimated_duration_ms for s in plan.scenes}
    result = []
    for issue in issues:
        scene_id, slot = issue.scene_id, issue.slot
        if not scene_id or scene_id not in scenes or scene_id not in lines:
            result.append(issue)
            continue
        shots = scenes[scene_id].shots
        slots = list(range(len(shots)))
        shot = shots[slot] if slot is not None and slot in slots else None
        repair = None
        if issue.code == "DIRECTOR_MOTION" and shot and slot and shot.motion:
            previous = shots[slot - 1]
            if (
                shot.motion.continuity_mode == "continuous"
                and shot.scene_id == scene_id
                and continuous_predecessor(previous, shot)
                and previous.motion
                and previous.motion.end.strip()
            ):
                repair = DirectorRepair(
                    actual=shot.motion.start,
                    expected=previous.motion.end,
                    basis=DirectorRepairBasis(scene_id=scene_id, slot=slot - 1, field="motion.end"),
                    allowed_fields=["motion.start"],
                    linked_fields=["visual_description", "motion.action", "motion.end"],
                    recheck_slots=slots[slot - 1 : slot + 2],
                )
        elif issue.code == "DIRECTOR_SHOT_DURATION" and shot and slot is not None:
            repair = DirectorRepair(
                actual=shot.duration_ms,
                expected=[500, 30000],
                basis=DirectorRepairBasis(scene_id=scene_id, slot=slot, field="duration_ms"),
                allowed_fields=["duration_ms"],
                linked_fields=["duration_ms"],
                linked_slots=[i for i in slots if i != slot],
                recheck_slots=[slot],
            )
        elif issue.code == "DIRECTOR_SCENE_DURATION" and scene_id in durations:
            repair = DirectorRepair(
                actual=sum(s.duration_ms for s in shots),
                expected=durations[scene_id],
                basis=DirectorRepairBasis(scene_id=scene_id, field="plan.estimated_duration_ms"),
                allowed_fields=["duration_ms"],
                linked_fields=["duration_ms"],
                linked_slots=slots,
                recheck_slots=slots,
            )
        elif issue.code in {
            "DIRECTOR_DIALOGUE_MISSING",
            "DIRECTOR_DIALOGUE_DUPLICATE",
            "DIRECTOR_DIALOGUE_REFERENCE",
            "DIRECTOR_DIALOGUE_ORDER",
            "PERFORMANCE_DIALOGUE_ORDER",
        }:
            repair = DirectorRepair(
                actual=[line for s in shots for line in s.dialogue_line_ids],
                expected=lines[scene_id],
                basis=DirectorRepairBasis(scene_id=scene_id, field="script.dialogue"),
                allowed_fields=["dialogue_line_ids"],
                linked_slots=slots,
                recheck_slots=slots,
            )
        elif issue.code == "SHORT_DRAMA_SFX_REQUIRED" and shot and slot is not None:
            repair = DirectorRepair(
                actual=list(shot.sound_effects),
                expected="仅使用已授权项目音效或留空",
                basis=DirectorRepairBasis(scene_id=scene_id, slot=slot, field="sound_effects"),
                allowed_fields=["sound_effects"],
                recheck_slots=[slot],
            )
        result.append(issue.model_copy(update={"repair": repair}))
    return result


def check_work(
    db: Session,
    run: WorkflowRun,
    work: DirectorWorkingStoryboard,
    plan: DirectorPlan,
    settings: Settings,
    checksum: str,
) -> DirectorCheckResult:
    from app.domain.director_performance import is_performance_director

    if is_performance_director(run.workflow_version):
        from app.application.director_performance import check_performance_work

        return check_performance_work(db, run, work, plan, settings, checksum)
    script = revision_input(db, run, plan, settings)
    episode = db.get(Episode, run.episode_id)
    assert episode is not None
    issues = short_drama_media_issues(db, run, episode.project_id, work)
    expected = {line.line_id: scene for scene in script.scenes for line in scene.dialogue}
    ordered_lines = {line: index for index, line in enumerate(expected)}
    script_scenes = {scene.scene_id: scene for scene in script.scenes}
    estimates = {scene.scene_id: scene.estimated_duration_ms for scene in plan.scenes}
    if [scene.scene_id for scene in work.scenes] != [scene.scene_id for scene in script.scenes]:
        issues.append(
            DirectorIssue(code="DIRECTOR_SCENE_ORDER", message="须完整保留剧本场景及原顺序")
        )
    seen: set[str] = set()
    covered: set[str] = set()
    last_line = -1
    number = 0
    occurrences = 0
    metrics = []
    for scene in work.scenes:
        origin = script_scenes.get(scene.scene_id)
        if origin is None or scene.scene_no != origin.scene_no:
            issues.append(
                DirectorIssue(
                    code="DIRECTOR_SCENE_IDENTITY",
                    message="工作场景身份或编号不属于原剧本",
                    scene_id=scene.scene_id,
                )
            )
        for slot, shot in enumerate(scene.shots):
            number += 1
            location: _ShotLocation = {"scene_id": scene.scene_id, "slot": slot}
            if problem := motion_problem(scene.shots[slot - 1] if slot else None, shot):
                issues.append(
                    DirectorIssue(
                        code="DIRECTOR_MOTION", message=problem, field="motion", **location
                    )
                )
            if shot.shot_no != number:
                issues.append(
                    DirectorIssue(
                        code="DIRECTOR_SHOT_ORDER",
                        message="全局镜头编号须从1连续递增",
                        field="shot_no",
                        **location,
                    )
                )
            if shot.scene_id != scene.scene_id or shot.scene_no != scene.scene_no:
                issues.append(
                    DirectorIssue(
                        code="DIRECTOR_SHOT_SCENE",
                        message="镜头须保留所属场景的精确身份及编号",
                        field="scene_id",
                        **location,
                    )
                )
            if not 500 <= shot.duration_ms <= 30000:
                issues.append(
                    DirectorIssue(
                        code="DIRECTOR_SHOT_DURATION",
                        message="每镜时长须在[500,30000]毫秒内",
                        field="duration_ms",
                        **location,
                    )
                )
            for line_id in shot.dialogue_line_ids:
                occurrences += 1
                owner = expected.get(line_id)
                if owner is None or owner.scene_id != scene.scene_id:
                    issues.append(
                        DirectorIssue(
                            code="DIRECTOR_DIALOGUE_REFERENCE",
                            message="对白引用须属于原剧本当前场景",
                            line_id=line_id,
                            **location,
                        )
                    )
                else:
                    covered.add(line_id)
                if line_id in seen:
                    issues.append(
                        DirectorIssue(
                            code="DIRECTOR_DIALOGUE_DUPLICATE",
                            message="同一对白只能被镜头覆盖一次",
                            line_id=line_id,
                            **location,
                        )
                    )
                seen.add(line_id)
                if line_id in ordered_lines:
                    index = ordered_lines[line_id]
                    if index < last_line:
                        issues.append(
                            DirectorIssue(
                                code="DIRECTOR_DIALOGUE_ORDER",
                                message="对白引用须保持原剧本顺序",
                                line_id=line_id,
                                **location,
                            )
                        )
                    last_line = index
            try:
                strict = ShotContent.model_validate(shot.model_dump(mode="json"))
            except ValidationError as exc:
                fields = [".".join(map(str, item["loc"])) for item in exc.errors()[:16]]
                issues.append(
                    DirectorIssue(
                        code="DIRECTOR_SHOT_CONTRACT",
                        message="镜头违反原严格字段或重复引用合同",
                        field=",".join(fields)[:160],
                        **location,
                    )
                )
                continue
            # Check one strict shot with local number 1; global order was checked above.
            candidate = StoryboardContent(shots=[strict.model_copy(update={"shot_no": 1})])
            try:
                candidate.validate_against(script)
                # Media evidence must retain the reviewed global shot identity.
                validate_storyboard_assets(
                    db,
                    episode.project_id,
                    candidate.model_copy(update={"shots": [strict]}),
                    episode_id=episode.id,
                )
            except (ValueError, DomainError) as exc:
                issues.append(
                    DirectorIssue(
                        code=exc.code
                        if isinstance(exc, DomainError)
                        else "DIRECTOR_SHOT_REFERENCE",
                        message=exc.message
                        if isinstance(exc, DomainError)
                        else "镜头须保持有效说话人、场景及剧本精确资产绑定",
                        **location,
                    )
                )
        actual = sum(shot.duration_ms for shot in scene.shots)
        estimate = estimates.get(scene.scene_id, 0)
        metrics.append(
            DirectorSceneMetrics(
                scene_id=scene.scene_id,
                duration_ms=actual,
                expected_duration_ms=estimate,
                shot_count=len(scene.shots),
            )
        )
        if actual != estimate:
            issues.append(
                DirectorIssue(
                    code="DIRECTOR_SCENE_DURATION",
                    message=f"场景镜头合计{actual}ms，须等于原计划{estimate}ms",
                    scene_id=scene.scene_id,
                )
            )
    for line_id, origin_scene in expected.items():
        if line_id not in covered:
            issues.append(
                DirectorIssue(
                    code="DIRECTOR_DIALOGUE_MISSING",
                    message="原剧本对白尚未被镜头覆盖",
                    scene_id=origin_scene.scene_id,
                    line_id=line_id,
                )
            )
    lower, upper = duration_bounds(
        run.input_json["target_duration_ms"], settings.text_duration_tolerance_percent
    )
    duration = sum(scene.duration_ms for scene in metrics)
    if not lower <= duration <= upper:
        issues.append(
            DirectorIssue(
                code="STORYBOARD_DURATION_OUT_OF_RANGE",
                message=f"镜头总时长{duration}ms不在允许的[{lower},{upper}]ms内",
            )
        )
    return DirectorCheckResult(
        accepted=True,
        valid=not issues,
        check_sha256=checksum,
        content_sha256=digest(work.model_dump(mode="json")),
        issue_count=len(issues),
        issues_truncated=len(issues) > 48,
        issues=repair_issues(issues[:48], work, script, plan),
        metrics=DirectorMetrics(
            expected_lines=len(expected),
            covered_lines=len(covered),
            dialogue_occurrences=occurrences,
            shot_count=number,
            duration_ms=duration,
            lower_duration_ms=lower,
            upper_duration_ms=upper,
            scenes=metrics,
        ),
    )


def publication_content(
    work: DirectorWorkingStoryboard, plan: DirectorPlan | None = None
) -> StoryboardContent:
    """Reparse every shot; working model instances must never bypass strict validators."""
    from app.domain.director_performance import (
        PerformanceDirectorPlan,
        PerformanceWorkingStoryboard,
    )

    if isinstance(work, PerformanceWorkingStoryboard):
        from app.application.director_performance import performance_publication_content

        assert isinstance(plan, PerformanceDirectorPlan)
        return performance_publication_content(work, plan)
    return StoryboardContent.model_validate(
        {"shots": [shot.model_dump(mode="json") for scene in work.scenes for shot in scene.shots]}
    )
