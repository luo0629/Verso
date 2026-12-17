"""Advance durable short-drama production on the workflow queue."""

import logging
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_runtime_state import scope_for_run
from app.application.art_concept_jobs import concept_jobs
from app.application.commands import cancel_workflow_state, emit
from app.application.generation_imports import cancel_imports, import_for_job
from app.application.generation_state import request_cancel
from app.application.model_gateway import lock_gate
from app.application.producer_interaction import (
    command_receipt,
    command_rows,
    pending_commands,
    queue_command,
    record_receipt,
)
from app.application.producer_plan_history import (
    canonical_task,
    find_task_delegation,
    read_current_plan,
)
from app.application.production_versions import bind, find_binding
from app.application.render_inputs import SourceObject
from app.application.render_manifests import checked_snapshot
from app.application.render_reports import delivery_acceptance
from app.application.short_drama import progress_for, require_exact_inputs
from app.application.short_drama_budget import MEDIA_SCOPE
from app.application.short_drama_delivery import (
    DeliveryPlan,
    queue_short_drama_delivery,
    render_key,
    require_run_authorization,
)
from app.application.short_drama_diagnostics import (
    ART_BLOCKER_CODES,
    DETAIL,
    PROGRESS_EVENT,
    ShortDramaFailure,
    at_phase,
    public_short_drama_error,
    text_failure,
)
from app.application.short_drama_reviews import apply_art_selection, approve_board
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_state import terminate_agent_state, transition_agent_step
from app.domain.art_generation import ArtDelivery, ArtDesignReuse
from app.domain.producer_interaction import (
    VOICE_CASTING_ACTION,
    ProducerDelegateCommand,
)
from app.domain.short_drama import ShortDramaTask
from app.domain.versions import SHORT_DRAMA_DELIVERY_PLAN, SHORT_DRAMA_VOICE_INPUT
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import AgentLoop
from app.persistence.base import utcnow
from app.persistence.models import Episode, GenerationJob, Project, Shot, Storyboard, WorkflowRun
from app.persistence.render_jobs import RenderJob
from app.persistence.render_manifests import RenderArtifact, RenderManifest
from app.persistence.rendering import RenderExecution
from app.persistence.versions import VersionBinding

logger = logging.getLogger(__name__)
ACTIVE = {"QUEUED", "RUNNING", "WAITING_REVIEW"}


def set_progress(db: Session, run: WorkflowRun, phase: str, **facts) -> None:
    current = progress_for(db, run)
    value = {"phase": phase, **facts}
    if current.get("art_outcome") == "REUSED":
        value.setdefault("art_outcome", "REUSED")
    if current != value:
        emit(db, run, PROGRESS_EVENT, value)


def text_reconciliation(db: Session, workflow: WorkflowRun, actor: str) -> ShortDramaFailure | None:
    if db.scalar(
        select(AgentLoop.id)
        .where(
            AgentLoop.run_id == workflow.id,
            AgentLoop.status == "RECOVERY_REQUIRED",
            AgentLoop.outcome_json["stop_code"].as_string() == "GATEWAY_RECONCILIATION_REQUIRED",
        )
        .limit(1)
    ):
        return text_failure(
            DomainError("GATEWAY_RECONCILIATION_REQUIRED", "请核对原模型请求"),
            actor,
            workflow.input_json.get("_text_service"),
            task=ShortDramaTask(id=workflow.id, family="WORKFLOW"),
        )
    return None


def lock_specialists(db: Session, run_id: UUID) -> dict[UUID, WorkflowRun]:
    # Reviews and worker delivery take their workflow lock before the project lock.
    return {
        child.id: child
        for child in db.scalars(
            select(WorkflowRun)
            .join(AgentRunLimit, AgentRunLimit.run_id == WorkflowRun.id)
            .where(AgentRunLimit.parent_run_id == run_id, AgentRunLimit.root_run_id == run_id)
            .order_by(WorkflowRun.id)
            .with_for_update(of=WorkflowRun)
            .execution_options(populate_existing=True)
        )
    }


def stop_specialists(db: Session, specialists: dict[UUID, WorkflowRun]) -> None:
    for child in specialists.values():
        if child.status in ACTIVE:
            cancel_workflow_state(db, child)


def stop_media(db: Session, run: WorkflowRun, project_id: UUID) -> None:
    jobs = set(
        db.scalars(
            select(GenerationJob)
            .join(VersionBinding, VersionBinding.resource_id == GenerationJob.id)
            .where(
                VersionBinding.project_id == project_id,
                VersionBinding.resource_type == MEDIA_SCOPE,
                VersionBinding.snapshot_json["run_id"].as_string() == str(run.id),
                GenerationJob.project_id == project_id,
            )
            .order_by(GenerationJob.id)
            .with_for_update(of=GenerationJob)
            .execution_options(populate_existing=True)
        )
    )
    jobs.update(concept_jobs(db, root_run_id=run.id))
    for job in sorted(jobs, key=lambda item: item.id):
        if (
            job.status not in {"SUCCEEDED", "FAILED", "CANCELLED"}
            and job.cancel_requested_at is None
        ):
            request_cancel(db, job.id, job.revision, job.created_by)
        cancel_imports(db, job.id)


def render_for(db: Session, run: WorkflowRun, project_id: UUID) -> RenderJob | None:
    return db.scalar(
        select(RenderJob).where(
            RenderJob.project_id == project_id,
            RenderJob.creation_key == render_key(run.id),
        )
    )


def finish_render(db: Session, run: WorkflowRun, project_id: UUID, render: RenderJob) -> None:
    execution = db.get(RenderExecution, render.id, populate_existing=True)
    if execution is None:
        raise DomainError("SHORT_DRAMA_RENDER_MISSING", "找不到本次渲染记录", 409)
    progress = progress_for(db, run)
    facts = {"storyboard_id": progress.get("storyboard_id"), "render_job_id": str(render.id)}
    if execution.status in {"FAILED", "CANCELLED"}:
        raise DomainError(
            execution.error_code or "SHORT_DRAMA_RENDER_FAILED", "成片渲染未完成", 409
        )
    if execution.status != "SUCCEEDED":
        set_progress(db, run, "RENDERING", **facts, render_progress=render.progress)
        return
    artifact = db.scalar(select(RenderArtifact).where(RenderArtifact.job_id == render.id))
    if (
        artifact is None
        or artifact.file_id != execution.output_file_id
        or artifact.manifest_id != render.manifest_id
    ):
        raise DomainError("SHORT_DRAMA_RENDER_MISSING", "成片缺少可验证的交付文件", 409)
    manifest = db.get(RenderManifest, artifact.manifest_id)
    if manifest is None:
        raise DomainError("SHORT_DRAMA_RENDER_MISSING", "成片缺少冻结渲染清单", 409)
    timeline = checked_snapshot(manifest).timeline
    fallback_ids = [
        clip.shot_id
        for track in timeline.tracks
        for clip in track.clips
        if clip.acceptance and clip.acceptance.fallback
    ]
    if fallback_ids:
        facts["fallback_shots"] = list(
            db.scalars(
                select(Shot.shot_no)
                .where(Shot.storyboard_id == timeline.storyboard_id, Shot.id.in_(fallback_ids))
                .order_by(Shot.shot_no)
            )
        )
    phase = delivery_acceptance(db, artifact, run.input_json["created_by"]).phase
    if phase == "PREVIEW" and facts.get("fallback_shots"):
        from app.application.render_admission import admission_facts
        from app.application.short_drama_delivery import require_automatic_export

        if require_automatic_export(db, manifest, admission_facts(db, manifest)) != run:
            raise DomainError("SHORT_DRAMA_EXPORT_INVALID", "预览缺少原制作授权", 409)
    elif phase != "COMPLETED":
        raise DomainError("SHORT_DRAMA_DELIVERY_QA", "成片未通过自动交付检查", 409)
    assert run.agent_state_json is not None
    run.agent_state_json = transition_agent_step(
        run.agent_state_json,
        scope_for_run(run, project_id),
        expected_revision=run.agent_state_json["revision"],
        step_id="producer",
        target="SUCCEEDED",
    ).model_dump(mode="json")
    run.status = "SUCCEEDED"
    run.revision += 1
    output_key = "preview_id" if phase == "PREVIEW" else "delivery_id"
    result = {output_key: str(artifact.id)}
    set_progress(
        db,
        run,
        "PREVIEW" if phase == "PREVIEW" else "DELIVERED",
        **facts,
        **result,
        render_progress=100,
    )
    emit(db, run, "workflow.finished", {"status": run.status, **result})


def advance(
    db: Session, settings: Settings, run: WorkflowRun, specialists: dict[UUID, WorkflowRun]
) -> None:
    from app.application.art_generation import art_output
    from app.application.producer_interaction import enqueue_short_drama_voice_assignment
    from app.application.short_drama_audio import (
        DIALOGUE_PLAN,
        read_voice_casting_input,
        speech_failure,
    )

    episode, actor, spec = require_run_authorization(db, run)
    project_id = episode.project_id
    script = require_exact_inputs(db, episode, spec)
    if render := render_for(db, run, project_id):
        with at_phase("RENDERING"):
            finish_render(db, run, project_id, render)
        return
    control = db.get(AgentRunLimit, run.id)
    if control is None:
        raise DomainError("SHORT_DRAMA_INACTIVE", "本次短剧制作缺少执行范围", 409)
    commands = command_rows(db, run, project_id)
    if not commands:
        raise DomainError("SHORT_DRAMA_COMMAND_MISSING", "本次制作缺少原制片命令", 409)
    for command in commands:
        completed = command_receipt(db, project_id, command.resource_id)
        if completed is None:
            current = progress_for(db, run)
            phase = (current.get(DETAIL) or {}).get("phase", current["phase"])
            if issue := text_reconciliation(db, run, actor):
                set_progress(db, run, "RECONCILING", **{DETAIL: issue.record(phase)})
            elif current["phase"] == "RECONCILING":
                set_progress(db, run, phase)
            return
        if completed["status"] != "COMMITTED":
            error = DomainError(
                completed.get("error_code") or "SHORT_DRAMA_PLAN_BLOCKED",
                "制片命令未通过制作检查",
            )
            if command.snapshot_json["action"] == "DELEGATE" and error.code in ART_BLOCKER_CODES:
                with at_phase("ART"):
                    raise error
            if command.snapshot_json["action"] == VOICE_CASTING_ACTION:
                with at_phase("AUDIO"):
                    if (completed.get(DETAIL) or {}).get("service_kind") == "SPEECH":
                        casting = read_voice_casting_input(db, project_id, run.id)
                        raise speech_failure(error, casting.speech_service)
                    raise text_failure(error, actor, run.input_json.get("_text_service"))
            raise text_failure(error, actor, run.input_json.get("_text_service"))
    plan = read_current_plan(db, run, actor)
    art_child = None
    director = None
    for planned in plan.plan.tasks:
        phase = "ART" if planned.task.kind == "art_director" else "STORYBOARD"
        delegation = find_task_delegation(db, run.id, canonical_task(plan, planned.task_key))
        if delegation is None:
            with at_phase("ART"):
                from app.application.visual_bible import production_style

                art_delivery: ArtDelivery | ArtDesignReuse | None = (
                    art_output(db, art_child.id) if art_child is not None else None
                )
                art_reused = isinstance(art_delivery, ArtDesignReuse)
                if art_delivery is not None:
                    project = db.get(Project, project_id)
                    assert project is not None
                    production_style(db, project, run.id, script=script, delivery=art_delivery)
            set_progress(db, run, phase, **({"art_outcome": "REUSED"} if art_reused else {}))
            queue_command(
                db,
                settings,
                run.id,
                actor,
                ProducerDelegateCommand(
                    action="DELEGATE",
                    expected_revision=run.revision,
                    plan_id=plan.plan_id,
                    plan_sha256=plan.plan_sha256,
                    task_key=planned.task_key,
                ),
                f"short-drama:{planned.task_key}",
                automatic=True,
            )
            return
        child = specialists.get(delegation.child_run_id)
        if child is None or child.episode_id != episode.id:
            raise DomainError("SHORT_DRAMA_CHILD_MISSING", "找不到本次制作的专业任务", 409)
        if phase == "ART":
            from app.application.short_drama_visuals import visual_job_failure

            for job in concept_jobs(db, run_id=child.id):
                local = import_for_job(db, job)
                failure = (
                    (local.error_code or "MEDIA_CHECK_REQUIRED")
                    if local is not None and local.state == "FAILED"
                    else "SHORT_DRAMA_VISUAL_RESULT_UNKNOWN"
                    if job.status == "MANUAL_REVIEW"
                    else None
                )
                if failure and job.locally_cleared_at is None:
                    with at_phase("ART"):
                        raise visual_job_failure(
                            db, job, DomainError(failure, "美术概念图制作未完成", 409)
                        )
        if child.status == "WAITING_REVIEW":
            with at_phase(phase):
                ready = (
                    apply_art_selection(db, run, child, project_id)
                    if phase == "ART"
                    else approve_board(db, settings, run, child, project_id)
                )
            if ready:
                if phase == "STORYBOARD":
                    assert child.resume_json is not None
                    set_progress(db, run, phase, storyboard_id=child.resume_json["version_id"])
                return
        if child.status in ACTIVE:
            if issue := text_reconciliation(db, child, actor):
                set_progress(db, run, "RECONCILING", **{DETAIL: issue.record(phase)})
                return
            if progress_for(db, run)["phase"] == "RECONCILING":
                set_progress(db, run, phase)
            if db.scalar(
                select(AgentLoop.id)
                .where(
                    AgentLoop.run_id == child.id,
                    AgentLoop.status == "WAITING_HUMAN",
                )
                .limit(1)
            ):
                with at_phase(phase):
                    code = (
                        "ART_CLARIFICATION_REQUIRED"
                        if phase == "ART"
                        else "SHORT_DRAMA_SPECIALIST_BLOCKED"
                    )
                    raise DomainError(code, "专业任务缺少继续制作所需的输入", 409)
            return
        if child.status != "SUCCEEDED":
            with at_phase(phase):
                error = DomainError(
                    child.error_code or "SHORT_DRAMA_SPECIALIST_FAILED", "专业任务未成功完成"
                )
                if phase == "ART" and error.code in ART_BLOCKER_CODES:
                    raise error
                raise text_failure(
                    error,
                    actor,
                    child.input_json.get("_text_service"),
                    task=ShortDramaTask(id=child.id, family="WORKFLOW"),
                )
        if phase == "ART":
            art_child = child
        else:
            director = child
    if director is None:
        raise DomainError("SHORT_DRAMA_BOARD_SCOPE", "缺少本次制作的精确分镜", 409)
    board = db.scalar(
        select(Storyboard).where(
            Storyboard.run_id == director.id,
            Storyboard.script_version_id == script.id,
            Storyboard.status == "APPROVED",
        )
    )
    if board is None:
        raise DomainError("SHORT_DRAMA_BOARD_SCOPE", "找不到本次制作的已检查分镜", 409)

    from app.application.short_drama_audio import (
        SOUND_PLAN,
        advance_short_drama_audio,
        dialogue_reconciliation,
    )
    from app.application.short_drama_visuals import (
        advance_short_drama_visuals,
        preflight_visuals,
        visual_reconciliation,
    )

    facts: dict = {"storyboard_id": str(board.id)}
    if find_binding(db, project_id, SOUND_PLAN, run.id) is None:
        with at_phase("SHOTS"):
            preflight_visuals(db, settings, run, board.id)
    if (
        find_binding(db, project_id, SHORT_DRAMA_VOICE_INPUT, run.id) is not None
        and find_binding(db, project_id, DIALOGUE_PLAN, run.id) is None
    ):
        with at_phase("AUDIO"):
            enqueue_short_drama_voice_assignment(db, run, episode, actor)
        set_progress(db, run, "AUDIO", **facts)
        return
    with at_phase("AUDIO"):
        sound = advance_short_drama_audio(db, settings, run, board.id)
    if sound is None:
        issue = dialogue_reconciliation(db, project_id, run.id)
        if issue is None:
            set_progress(db, run, "AUDIO", **facts)
        else:
            set_progress(db, run, "RECONCILING", **facts, **{DETAIL: issue.record("AUDIO")})
        return

    with at_phase("SHOTS"):
        shots = advance_short_drama_visuals(
            db,
            settings,
            run,
            board.id,
            shot_durations=sound.shot_durations,
            dialogue_durations=sound.dialogue_durations,
        )
    if shots is None:
        issue = visual_reconciliation(db, run, board.id)
        if issue is None:
            set_progress(db, run, "SHOTS", **facts)
        else:
            set_progress(db, run, "RECONCILING", **facts, **{DETAIL: issue.record("SHOTS")})
        return
    delivery = DeliveryPlan(
        storyboard_id=board.id,
        shots=tuple(shots),
        voice_asset_versions=sound.voice_asset_versions,
        sound_clips=sound.sound_clips,
        shot_durations=sound.shot_durations,
    )
    stage_delivery(db, run, project_id, delivery)


def stage_delivery(db: Session, run: WorkflowRun, project_id: UUID, plan: DeliveryPlan) -> None:
    bind(db, project_id, SHORT_DRAMA_DELIVERY_PLAN, run.id, plan.model_dump(mode="json"))
    set_progress(db, run, "RENDERING", storyboard_id=str(plan.storyboard_id), render_progress=0)


def prepare_delivery(
    factory: sessionmaker[Session], settings: Settings, identity: UUID, project_id: UUID, raw: dict
) -> tuple[DeliveryPlan, frozenset[SourceObject]]:
    try:
        plan = DeliveryPlan.model_validate(raw)
    except ValidationError as exc:
        raise DomainError("SHORT_DRAMA_INPUT_CHANGED", "已冻结的合成输入无效", 409) from exc
    with factory() as db:
        run = db.get(WorkflowRun, identity)
        if run is None or run.status != "RUNNING" or render_for(db, run, project_id):
            return plan, frozenset()
        episode, _, spec = require_run_authorization(db, run, read_only=True)
        require_exact_inputs(db, episode, spec)
        sources = plan.source_objects(db, project_id)
    # No session, project lock or model admission gate during private object I/O.
    for source in sources:
        source.verify(settings)
    return plan, sources


def submit_delivery(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    project_id: UUID,
    plan: DeliveryPlan,
    verified: frozenset[SourceObject],
) -> None:
    episode, _, spec = require_run_authorization(db, run)
    require_exact_inputs(db, episode, spec)
    if render := render_for(db, run, project_id):
        finish_render(db, run, project_id, render)
        return
    receipt = find_binding(db, project_id, SHORT_DRAMA_DELIVERY_PLAN, run.id)
    if receipt is None or receipt.snapshot_json != plan.model_dump(mode="json"):
        raise DomainError("SHORT_DRAMA_INPUT_CHANGED", "合成输入已变化", 409)
    render_result = queue_short_drama_delivery(
        db,
        settings,
        run,
        plan.storyboard_id,
        plan.shots,
        voice_asset_versions=plan.voice_asset_versions,
        sound_clips=plan.sound_clips,
        shot_durations=plan.shot_durations,
        verified=verified,
    )
    set_progress(
        db,
        run,
        "RENDERING",
        storyboard_id=str(plan.storyboard_id),
        render_job_id=str(render_result.id),
        render_progress=0,
    )


def advance_pending(factory: sessionmaker[Session], settings: Settings) -> None:
    with factory() as db:
        identities = db.execute(
            select(
                WorkflowRun.id,
                WorkflowRun.updated_at,
                Episode.project_id,
                VersionBinding.snapshot_json,
            )
            .select_from(WorkflowRun)
            .join(Episode, Episode.id == WorkflowRun.episode_id)
            .outerjoin(
                VersionBinding,
                and_(
                    VersionBinding.resource_id == WorkflowRun.id,
                    VersionBinding.project_id == Episode.project_id,
                    VersionBinding.resource_type == SHORT_DRAMA_DELIVERY_PLAN,
                ),
            )
            .where(
                WorkflowRun.workflow_type == "producer",
                WorkflowRun.status == "RUNNING",
                WorkflowRun.error_code.is_distinct_from("WORKFLOW_RECOVERY_LIMIT"),
                WorkflowRun.input_json["short_drama"]["script_version_id"].as_string().is_not(None),
            )
            .order_by(WorkflowRun.updated_at, WorkflowRun.id)
            .limit(12)
        ).all()
    for identity, observed_at, project_id, raw in identities:
        try:
            prepared = None
            preparation_error = None
            if raw is not None:
                try:
                    prepared = prepare_delivery(factory, settings, identity, project_id, raw)
                except DomainError as exc:
                    preparation_error = exc
            with factory.begin() as db:
                if raw is None or db.get_bind().dialect.name == "sqlite":
                    lock_gate(db)
                # Match producer cancellation's child-first order. Cleanup can already own
                # the project, so yield this tick instead of waiting with workflow locks.
                specialists = lock_specialists(db, identity)
                run = db.get(WorkflowRun, identity, with_for_update={"skip_locked": True})
                if (
                    run is None
                    or run.updated_at != observed_at
                    or run.status != "RUNNING"
                    or run.error_code == "WORKFLOW_RECOVERY_LIMIT"
                ):
                    continue
                if (
                    raw is not None
                    and db.get(Project, project_id, with_for_update={"skip_locked": True}) is None
                ):
                    continue
                try:
                    with db.begin_nested():
                        if run.error_code == "ACCOUNT_BALANCE_INSUFFICIENT":
                            raise text_failure(
                                DomainError("ACCOUNT_BALANCE_INSUFFICIENT", "账户余额不足", 402),
                                run.input_json["created_by"],
                                run.input_json.get("_text_service"),
                                task=ShortDramaTask(id=run.id, family="WORKFLOW"),
                            )
                        if preparation_error is not None:
                            raise preparation_error
                        if prepared is not None:
                            with at_phase("RENDERING"):
                                submit_delivery(db, settings, run, project_id, *prepared)
                        else:
                            advance(db, settings, run, specialists)
                except DomainError as exc:
                    previous = progress_for(db, run)
                    previous_issue = previous.get(DETAIL) or {}
                    previous_phase = previous_issue.get("phase", previous["phase"])
                    error = (
                        exc
                        if isinstance(exc, ShortDramaFailure)
                        else ShortDramaFailure(exc, service_kind=None)
                    )
                    issue = (
                        previous_issue
                        if previous_issue.get("code") == exc.code
                        else error.record(previous_phase)
                    )
                    facts = {
                        key: value
                        for key, value in previous.items()
                        if key not in {"phase", DETAIL}
                    }
                    if exc.status_code >= 500:
                        raise
                    episode = db.get(Episode, run.episode_id)
                    assert episode is not None and run.agent_state_json is not None
                    stop_specialists(db, specialists)
                    stop_media(db, run, episode.project_id)
                    for command in pending_commands(db, run, episode.project_id):
                        record_receipt(db, run, episode.project_id, command, "STOPPED", exc.code)
                    run.agent_state_json = terminate_agent_state(
                        run.agent_state_json,
                        scope_for_run(run, episode.project_id),
                        reason="EXECUTION_FAILED",
                    ).model_dump(mode="json")
                    run.status, run.error_code = "FAILED", exc.code
                    run.revision += 1
                    set_progress(
                        db,
                        run,
                        "FAILED",
                        stopped_phase=issue["phase"],
                        **facts,
                        **{DETAIL: issue},
                    )
                    code = public_short_drama_error(exc.code)
                    emit(db, run, "workflow.failed", {"code": code})
                    logger.warning(
                        "short_drama.failed run_id=%s phase=%s code=%s task_id=%s",
                        run.id,
                        issue["phase"],
                        code,
                        issue.get("task", {}).get("id"),
                    )
                run.updated_at = utcnow()
        except Exception:
            logger.exception("short_drama.progression_failed", extra={"run_id": str(identity)})
