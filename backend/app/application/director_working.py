"""Persistent scene drafts for the iterative director; no formal candidates are written."""

from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_runtime import run_persistent_agent_loop
from app.application.director_creation import creation_attempt
from app.application.director_performance import director_contracts, offset_working_shot
from app.application.director_planning import _registry
from app.application.director_submission import check_scope, scene_submission
from app.application.director_validation import revision_input
from app.application.screenwriter_creation import creation_loops, operation
from app.application.short_drama_director import director_model_input
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest
from app.domain.agent_runtime import AgentLoopResult
from app.domain.director_performance import PerformanceDirectorPlan
from app.domain.director_planning import DirectorPlan
from app.domain.director_revision import (
    DirectorWorkingFragment,
    DirectorWorkingStoryboard,
)
from app.domain.director_submission import PERFORMANCE_SUBMISSION, SCENE_SUBMISSION
from app.persistence.models import WorkflowRun


def _validate(
    db: Session,
    settings: Settings,
    run_id: UUID,
    plan_id: UUID,
    plan: DirectorPlan,
    scene_no: int,
    fragment: DirectorWorkingFragment,
) -> None:
    run = db.get(WorkflowRun, run_id)
    assert run is not None
    revision_input(db, run, plan, settings)
    check_scope(fragment, plan_id, plan, scene_no)


def create_working_fragment(
    factory: sessionmaker[Session],
    settings: Settings,
    run_id: UUID,
    plan_id: UUID,
    plan: DirectorPlan,
    scene_no: int,
    previous: list[DirectorWorkingFragment],
) -> AgentLoopResult[DirectorWorkingFragment]:
    with factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        assert run is not None
        script = revision_input(db, run, plan, settings)
        contracts = director_contracts(run.workflow_version)
        performance = isinstance(plan, PerformanceDirectorPlan)
        prefix = f"{contracts.working_version}:scene:{scene_no}:attempt:"
        loops = [
            loop
            for loop in creation_loops(db, run.id, "director")
            if operation(loop).startswith(prefix)
        ]
        selected = next((loop for loop in loops if loop.status == "COMPLETED"), None)
        selected = selected or (loops[-1] if loops else None)
        key = prefix + str(creation_attempt(run))
        if selected and (selected.status != "STOPPED" or operation(selected) == key):
            request = AgentModelRequest.model_validate(selected.seed_json)
        else:
            seed = contracts.working_seed(
                plan_loop_id=plan_id,
                plan=plan,
                scene=script.scenes[scene_no - 1],
                characters=script.characters,
                character_assets=script.character_assets,
                previous_shots=[shot for fragment in previous for shot in fragment.shots][-2:],
            )
            prompt, messages = director_model_input(
                db, run, contracts.working_prompt, seed.model_dump(mode="json")
            )
            request = AgentModelRequest(
                run_id=run.id,
                agent_name="director",
                stage="storyboard",
                operation_key=key,
                agent_version=run.workflow_version,
                prompt_version=contracts.working_version,
                result_schema_version=PERFORMANCE_SUBMISSION if performance else SCENE_SUBMISSION,
                system_instruction=prompt,
                messages=messages,
            )
        submission = scene_submission(
            db,
            request,
            plan_id,
            plan,
            script,
            scene_no,
            contracts.fragment,
            performance=performance,
            previous_count=sum(len(fragment.shots) for fragment in previous),
        )
    return run_persistent_agent_loop(
        factory,
        settings,
        request,
        _registry(settings),
        contracts.fragment,
        submission=submission,
        validate_result=lambda db, result: _validate(
            db, settings, run_id, plan_id, plan, scene_no, result
        ),
    )


def assemble_working(
    plan_id: UUID, plan: DirectorPlan, fragments: list[DirectorWorkingFragment]
) -> DirectorWorkingStoryboard:
    if len(fragments) != len(plan.scenes):
        raise DomainError("DIRECTOR_INCOMPLETE", "全部场景齐备后才能校验工作稿", 422)
    from app.domain.director_performance import PERFORMANCE_DIRECTOR_VERSION

    contracts = director_contracts(
        PERFORMANCE_DIRECTOR_VERSION if isinstance(plan, PerformanceDirectorPlan) else ""
    )
    scenes = []
    offset = 0
    for number, fragment in enumerate(fragments, 1):
        check_scope(fragment, plan_id, plan, number)
        scenes.append(
            contracts.scene(
                scene_id=fragment.scene_id,
                scene_no=fragment.scene_no,
                shots=[offset_working_shot(shot, offset) for shot in fragment.shots],
            )
        )
        offset += len(fragment.shots)
    return contracts.work(scenes=scenes)
