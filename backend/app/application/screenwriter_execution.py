"""Short business transactions around professional creation and the existing review graph."""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_runtime.store import AgentLoopStore, claim_loop, keep_loop_alive
from app.application.agent_runtime_state import scope_for_run
from app.application.agent_workflows import (
    WorkflowExecutionDeferred,
    WorkflowRecoveryFailed,
    active_workflow,
    fail_workflow,
    wait_for_agent,
)
from app.application.artifacts import ArtifactStore, save_script_candidate
from app.application.commands import emit
from app.application.context_consumption import consume_context
from app.application.context_snapshots import read_contexts
from app.application.context_sources import public_startup
from app.application.dependencies import lock_dependency_graph
from app.application.gateway_text import execution_actor, validate_publication
from app.application.model_gateway import lock_gate
from app.application.model_services import run_settings
from app.application.production_versions import text_settings
from app.application.screenwriter_creation import (
    PROFESSIONAL_VERSIONS,
    assemble_script,
    create_fragment,
    create_plan,
)
from app.application.story_outline import save_outline_candidate
from app.application.workflow_machine import advance
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_state import (
    AgentRunState,
    AgentStepId,
    restore_agent_state,
    transition_agent_step,
)
from app.domain.screenwriter_creation import ScriptFragment
from app.domain.screenwriter_planning import EpisodePlan, SeasonPlan
from app.domain.script_drafts import DRAFT_WORKFLOWS, REWRITE_WORKFLOWS
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import Episode, Script, WorkflowRun
from app.providers.context import bind_contexts
from app.providers.text import build_provider

logger = logging.getLogger(__name__)


def _finish_outline(factory: sessionmaker[Session], run_id: UUID, revision: int, outcome) -> None:
    assert outcome.result is not None and isinstance(outcome.result.plan, SeasonPlan)
    with factory.begin() as db:
        run = active_workflow(db, run_id, revision)
        artifact_id, version = save_outline_candidate(db, run, outcome.result.plan.outline)
        episode = db.get(Episode, run.episode_id)
        assert episode is not None
        scope = scope_for_run(run, episode.project_id)
        state = restore_agent_state(run.agent_state_json, None, scope)
        run.agent_state_json = transition_agent_step(
            state,
            scope,
            expected_revision=state.revision,
            step_id="outline",
            target="SUCCEEDED",
            draft_id=UUID(artifact_id),
            termination_reason="COMPLETED",
        ).model_dump(mode="json")
        run.status, run.error_code, run.pending_review = "SUCCEEDED", None, None
        run.revision += 1
        emit(
            db,
            run,
            "workflow.finished",
            {"status": run.status, "outline_id": artifact_id, "version_no": version},
        )


def _finish_draft(db: Session, run: WorkflowRun, project_id: UUID, candidate: UUID) -> None:
    scope = scope_for_run(run, project_id)
    state = restore_agent_state(run.agent_state_json, None, scope)
    run.agent_state_json = transition_agent_step(
        state,
        scope,
        expected_revision=state.revision,
        step_id="rewrite" if run.workflow_type in REWRITE_WORKFLOWS else "script",
        target="SUCCEEDED",
        draft_id=candidate,
    ).model_dump(mode="json")
    run.status, run.error_code, run.pending_review = "SUCCEEDED", None, None
    run.revision += 1
    emit(db, run, "workflow.finished", {"status": run.status, "script_version_id": str(candidate)})


def _review_graph(
    factory: sessionmaker[Session], settings: Settings, run_id: UUID, revision: int
) -> None:
    # The completed plan journal supplies a fenced lease for the original review graph.
    # No transaction or row lock spans graph execution / provider I/O.
    with factory.begin() as db:
        run = active_workflow(db, run_id, revision)
        assert run.agent_state_json is not None
        plan_ref = run.agent_state_json["extensions"][
            "director.planning" if run.workflow_type == "storyboard" else "screenwriter.planning"
        ]
        loop = db.get(AgentLoop, UUID(plan_ref["loop_id"]))
        assert loop is not None and loop.status == "COMPLETED"
        token = claim_loop(db, loop)
        loop_id = loop.id
        episode = db.get(Episode, run.episode_id)
        assert episode is not None
        project_id = episode.project_id
        scope = scope_for_run(run, project_id)
        contexts = read_contexts(db, project_id, run)
        settings = text_settings(db, project_id, run, settings)
        provider_settings = run_settings(settings, run.input_json.get("_text_service"), db)
        inputs, resume = public_startup(run.input_json), run.resume_json
        restore_agent_state(run.agent_state_json, None, scope)
    store = AgentLoopStore(factory, loop_id, token)
    with keep_loop_alive(store):

        def save_state(updated: AgentRunState) -> None:
            with factory.begin() as db:
                store.guard(db, execution=False)
                current = active_workflow(db, run_id, revision)
                saved = restore_agent_state(current.agent_state_json, None, scope)
                if updated != saved and updated.revision != saved.revision + 1:
                    raise DomainError(
                        "AGENT_STATE_CONFLICT", "工作图状态已变化，须从原运行恢复", 409
                    )
                current.agent_state_json = updated.model_dump(mode="json")

        def current_state() -> AgentRunState:
            with factory.begin() as db:
                store.guard(db, execution=False)
                current = active_workflow(db, run_id, revision)
                return restore_agent_state(current.agent_state_json, None, scope)

        artifacts = ArtifactStore(
            factory,
            run_id,
            run.episode_id,
            inputs["target_duration_ms"],
            settings.text_duration_tolerance_percent,
        )
        from app.application.director_execution import DirectorWaiting, generate_storyboard

        def already_saved(_inputs: dict) -> dict:
            raise DomainError("SCREENWRITER_INCOMPLETE", "终稿尚未保存，不能进入审核", 409)

        rewrite = run.workflow_type == "script_rewrite"
        if (
            not rewrite
            and contexts
            and (
                run.workflow_type == "storyboard"
                or (
                    resume
                    and resume.get("resource_type") == "script"
                    and resume.get("decision") == "APPROVE"
                )
            )
        ):
            with factory.begin() as db:
                current = active_workflow(db, run_id, revision)
                selected = consume_context(db, project_id, current, "storyboard", settings)
                contexts["storyboard"] = selected["storyboard"]
        try:
            pending, complete, _ = advance(
                artifacts,
                inputs,
                resume,
                scope,
                current_state,
                save_state,
                contexts,
                bind_contexts(build_provider(provider_settings), contexts),
                rewrite=already_saved if rewrite else None,
                director_only=run.workflow_type == "storyboard",
                director=(lambda: generate_storyboard(factory, settings, run_id, revision))
                if "director" in run.input_json
                else None,
            )
        except DirectorWaiting:
            return
        with factory.begin() as db:
            store.guard(db, execution=False)
            current = active_workflow(db, run_id, revision)
            current.resume_json, current.error_code = None, None
            current.revision += 1
            if pending:
                from app.application.text_reviews import pause_for_run

                current.status = "WAITING_REVIEW"
                current.pending_review = pending
                pause_for_run(db, current)
                emit(db, current, "workflow.waiting_review", current.pending_review)
            else:
                current.status = "SUCCEEDED" if complete else "REJECTED"
                current.pending_review = None
                emit(db, current, "workflow.finished", {"status": current.status})


def execute_screenwriter(
    factory: sessionmaker[Session], settings: Settings, run_id: UUID, revision: int
) -> bool:
    with factory() as db:
        run = db.get(WorkflowRun, run_id)
        if run is None or run.workflow_version not in PROFESSIONAL_VERSIONS:
            return False
    try:
        with factory.begin() as db:
            lock_gate(db)
            run = db.get(WorkflowRun, run_id, populate_existing=True, with_for_update=True)
            assert run is not None
            if run.revision != revision or run.status not in {"QUEUED", "RUNNING"}:
                return True
            validate_publication(db, run_id)
            episode = db.get(Episode, run.episode_id)
            assert episode is not None
            settings = text_settings(db, episode.project_id, run, settings)
            scope = scope_for_run(run, episode.project_id)
            state = restore_agent_state(run.agent_state_json, None, scope)
            stage: AgentStepId = (
                "outline"
                if run.workflow_type == "story_outline"
                else "rewrite"
                if run.workflow_type in REWRITE_WORKFLOWS
                else "script"
            )
            if next(step for step in state.steps if step.step_id == stage).status == "PENDING":
                state = transition_agent_step(
                    state, scope, expected_revision=state.revision, step_id=stage, target="RUNNING"
                )
                run.agent_state_json = state.model_dump(mode="json")
            if run.status == "QUEUED":
                emit(db, run, "workflow.started", {"revision": revision})
            run.status = "RUNNING"
            actor = execution_actor(db, run)
            candidate = (
                db.scalar(select(Script.id).where(Script.run_id == run.id))
                if stage in {"script", "rewrite"}
                else None
            )
        if candidate is None:
            outcome = create_plan(factory, settings, run_id, actor)
            if wait_for_agent(factory, run_id, revision, outcome):
                return True
            if stage == "outline":
                _finish_outline(factory, run_id, revision, outcome)
                return True
            assert outcome.loop_id is not None and outcome.result is not None
            if stage == "rewrite":
                from app.agents.contracts import read_script_content

                content = read_script_content(run.input_json["rewrite_input"]["source_script"])
                if "narrative_context" in run.input_json:
                    from app.agents.contracts import ScriptContentV3

                    value = content.model_dump(mode="json")
                    value["narrative_context"] = run.input_json["narrative_context"]
                    content = ScriptContentV3.model_validate(value)
            else:
                assert isinstance(outcome.result.plan, EpisodePlan)
                fragments: list[ScriptFragment] = []
                for scene_no in range(1, len(outcome.result.plan.scenes) + 1):
                    fragment = create_fragment(
                        factory,
                        settings,
                        run_id,
                        outcome.loop_id,
                        outcome.result,
                        scene_no,
                        fragments,
                    )
                    if wait_for_agent(factory, run_id, revision, fragment):
                        return True
                    assert fragment.result is not None
                    fragments.append(fragment.result)
                content = assemble_script(outcome.loop_id, outcome.result, fragments)
            if run.input_json["screenwriter"].get("revision_rounds") is not None:
                from app.application.screenwriter_revision import revise_script

                evaluated, final_content = revise_script(
                    factory, settings, run_id, outcome.result, content
                )
                if wait_for_agent(factory, run_id, revision, evaluated):
                    return True
                assert final_content is not None
                content = final_content
            with factory.begin() as db:
                run = active_workflow(db, run_id, revision)
                lock_dependency_graph(db, scope.project_id)
                candidate = db.scalar(select(Script.id).where(Script.run_id == run.id))
                if candidate is None:
                    identity, _ = save_script_candidate(
                        db,
                        run.id,
                        run.episode_id,
                        content,
                        run.input_json["target_duration_ms"],
                        settings.text_duration_tolerance_percent,
                    )
                    candidate = UUID(identity)
                if run.workflow_type in DRAFT_WORKFLOWS:
                    _finish_draft(db, run, scope.project_id, candidate)
                    return True
        elif run.workflow_type in DRAFT_WORKFLOWS:
            with factory.begin() as db:
                run = active_workflow(db, run_id, revision)
                _finish_draft(db, run, scope.project_id, candidate)
            return True
        _review_graph(factory, settings, run_id, revision)
    except DomainError as exc:
        if exc.code in {"AGENT_LOOP_BUSY", "AGENT_EXECUTION_LOST"}:
            raise WorkflowExecutionDeferred(exc.code) from None
        if exc.code == "SCREENWRITER_DELIVERY_STALE":
            return True
        if exc.code == "AGENT_NOT_ACTIVE":
            with factory() as db:
                # Another delivery may have handed the completed script to review.
                if db.scalar(select(Script.id).where(Script.run_id == run_id)) is not None:
                    return True
        fail_workflow(factory, run_id, revision, exc.code)
    except WorkflowRecoveryFailed:
        raise
    except Exception as exc:
        logger.error("screenwriter_failed run_id=%s error_type=%s", run_id, type(exc).__name__)
        fail_workflow(factory, run_id, revision, "WORKFLOW_EXECUTION_FAILED")
    return True
