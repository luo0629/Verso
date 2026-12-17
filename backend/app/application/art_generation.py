"""Atomic delivery from the real art loop to existing proposal versions and reviews."""

from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_runtime.store import checked_loop
from app.application.art_direction import checked_art_comparison, propose_art
from app.application.art_direction_evidence import (
    direction_loop,
    find_direction_loop,
    operation_sha256,
)
from app.application.art_proposal_store import save_proposal
from app.application.art_reuse import (
    capture_art_design_reuse,
    completed_art_direction,
    saved_art_design_reuse,
    short_drama_art_parent,
)
from app.application.art_reviews import selection, submit_art
from app.application.audit import audit
from app.application.commands import require_run
from app.application.director_research import approved_input
from app.application.gateway_text import execution_actor, validate_publication
from app.application.model_gateway import lock_gate
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.art_direction import ArtDirectionDraft, ArtDirectionResult, ArtDirectionTask
from app.domain.art_generation import (
    DELIVERY_KEY,
    DELIVERY_KIND,
    REUSE_KIND,
    ArtDelivery,
    ArtDeliveryInput,
    ArtDesignReuse,
    ArtGenerationResult,
)
from app.domain.art_proposals import ArtProposal
from app.domain.art_review import ArtSave, ArtSubmit
from app.domain.human_reviews import ReviewSnapshot
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.art_proposals import ArtProposalRecord, ArtProposalVersion
from app.persistence.human_reviews import HumanReviewRequest
from app.persistence.models import Episode


def saved_art_delivery(db: Session, loop: AgentLoop, action: AgentLoopAction) -> ArtDelivery:
    try:
        delivery = ArtDelivery.model_validate(action.result_json)
        provenance = ArtDeliveryInput.model_validate(action.request_json)
        row = db.get(ArtProposalRecord, delivery.proposal_id)
        version = db.get(ArtProposalVersion, delivery.version_id)
        review = db.get(HumanReviewRequest, delivery.review_request_id)
        if row is None or version is None or review is None:
            raise ValueError("Missing delivered business records")
        frozen = ReviewSnapshot.model_validate(review.snapshot_json)
        chosen = selection(db, version.id)
        _, seed = direction_loop(db, loop.run_id)
        direction = ArtDirectionResult(
            draft=ArtDirectionDraft(
                proposal=ArtProposal.model_validate(version.proposal_json),
                evidence=provenance.evidence,
                assessments=provenance.assessments,
            ),
            comparison_sha256=provenance.comparison_sha256,
        )
        if (
            action.kind != DELIVERY_KIND
            or action.request_sha256 != digest(action.request_json)
            or delivery.loop_id != loop.id
            or delivery.run_id != loop.run_id
            or delivery.project_id != loop.project_id
            or provenance.input_sha256 != loop.input_sha256
            or provenance.agent_request_sha256 != loop.request_sha256
            or provenance.seed.project_id != loop.project_id
            or provenance.seed.episode_id != delivery.episode_id
            or row.project_id != loop.project_id
            or version.proposal_id != row.id
            or version.creation_key != loop.id
            or frozen.version_id != version.id
            or frozen.object_id != row.id
            or frozen.project_id != loop.project_id
            or frozen.episode_id != delivery.episode_id
            or review.handler != "ART_PROPOSAL"
            or review.project_id != loop.project_id
            or review.episode_id != delivery.episode_id
            or chosen.option_id != delivery.option_id
            or chosen.comparison_sha256 != provenance.comparison_sha256
            or provenance.seed != seed
            or provenance.direction_sha256 != delivery.direction_sha256
            or digest(direction.model_dump(mode="json")) != delivery.direction_sha256
        ):
            raise ValueError("Inconsistent art delivery receipt")
    except (ValidationError, ValueError) as error:
        raise DomainError("ART_DELIVERY_INVALID", "美术交付回执与原精确候选不一致", 409) from error
    return delivery


def _saved_art_output(db: Session, loop: AgentLoop) -> ArtDelivery | ArtDesignReuse | None:
    action = db.scalar(
        select(AgentLoopAction).where(
            AgentLoopAction.loop_id == loop.id, AgentLoopAction.action_key == DELIVERY_KEY
        )
    )
    if action is None:
        return None
    if action.kind == REUSE_KIND:
        return saved_art_design_reuse(db, loop, action)
    return saved_art_delivery(db, loop, action)


def art_output(db: Session, run_id: UUID) -> ArtDelivery | ArtDesignReuse | None:
    loop = find_direction_loop(db, run_id)
    return _saved_art_output(db, loop) if loop is not None else None


def publish_art_direction(
    factory: sessionmaker[Session], settings: Settings, loop_id: UUID, actor: str
) -> ArtDelivery | ArtDesignReuse:
    """Deliver a server-held final result once, without another model or formal asset write."""
    with factory.begin() as db:
        lock_gate(db)
        loop = db.get(AgentLoop, loop_id, populate_existing=True)
        if loop is None:
            raise DomainError("NOT_FOUND", "美术决策循环不存在", 404)
        run = require_run(db, loop.run_id, actor, lock=True)
        validate_publication(db, run.id)
        episode = db.get(Episode, run.episode_id)
        assert episode is not None
        if (
            actor != loop.actor_id
            or actor != execution_actor(db, run)
            or episode.project_id != loop.project_id
            or loop.operation_sha256 != operation_sha256(run.id, db=db)
        ):
            raise DomainError("ART_DIRECTION_SCOPE", "只能交付原操作者和范围内的美术决策", 403)
        if prior := _saved_art_output(db, loop):
            return prior
        loop = checked_loop(db, loop.id, actor=actor)
        result = completed_art_direction(loop).result
        assert result is not None
        comparison = checked_art_comparison(db, settings, run.id, result)
        _, seed = direction_loop(db, run.id)
        _, trace = approved_input(db, run, actor, settings)
        proposal = result.draft.proposal
        parent = short_drama_art_parent(db, run)
        reuse = False
        if parent is not None:
            selected = comparison.automatic_option(proposal.preferred_option_id)
            if selected is None:
                raise DomainError("SHORT_DRAMA_ART_PROTECTED", "没有可自动采用的美术方案", 409)
            option_id = selected.option_id
            reuse = not selected.changes
        else:
            option_id = proposal.preferred_option_id or proposal.options[0].option_id
        checksum = digest(result.model_dump(mode="json"))
        provenance = ArtDeliveryInput(
            seed=seed,
            input_sha256=loop.input_sha256,
            agent_request_sha256=loop.request_sha256,
            startup_manifest_id=UUID(trace["startup_manifest_id"]),
            direction_sha256=checksum,
            evidence=result.draft.evidence,
            assessments=result.draft.assessments,
            comparison_sha256=result.comparison_sha256,
        ).model_dump(mode="json")
        delivery: ArtDelivery | ArtDesignReuse
        if parent is not None and reuse:
            delivery = capture_art_design_reuse(db, parent, loop, seed, result, comparison)
            kind, audit_action, resource_id = REUSE_KIND, "art_design.reused", run.id
        else:
            row, version, _ = save_proposal(
                db,
                loop.project_id,
                actor,
                ArtSave(creation_key=loop.id, proposal=result.draft.proposal),
            )
            review = submit_art(
                db,
                loop.project_id,
                row.id,
                actor,
                ArtSubmit(
                    version_id=version.id,
                    expected_revision=row.revision,
                    option_id=option_id,
                    comparison_sha256=result.comparison_sha256,
                ),
            )
            delivery = ArtDelivery(
                project_id=loop.project_id,
                episode_id=episode.id,
                run_id=run.id,
                loop_id=loop.id,
                proposal_id=row.id,
                version_id=version.id,
                review_request_id=review.id,
                option_id=option_id,
                direction_sha256=checksum,
            )
            kind, audit_action, resource_id = DELIVERY_KIND, "art_proposal.generated", row.id
        db.add(
            AgentLoopAction(
                id=uuid5(loop.id, DELIVERY_KEY),
                loop_id=loop.id,
                action_key=DELIVERY_KEY,
                kind=kind,
                request_sha256=digest(provenance),
                request_json=provenance,
                gateway_call_id=None,
                result_json=delivery.model_dump(mode="json"),
            )
        )
        db.flush()
        audit(
            db,
            loop.project_id,
            actor,
            audit_action,
            resource_id,
            delivery.model_dump(mode="json"),
        )
        return delivery


def generate_art_proposal(
    factory: sessionmaker[Session],
    settings: Settings,
    run_id: UUID,
    actor: str,
    task: ArtDirectionTask,
) -> ArtGenerationResult:
    """Reuse autonomous investigation; publish only its fully validated complete outcome."""
    task = ArtDirectionTask.model_validate(task.model_dump(mode="json"))
    with factory.begin() as db:
        lock_gate(db)
        run = require_run(db, run_id, actor, lock=True)
        validate_publication(db, run.id)
        if actor != execution_actor(db, run):
            raise DomainError("FORBIDDEN", "美术决策须使用原运行发起者", 403)
        loop = find_direction_loop(db, run.id)
        if loop is not None and (replayed := _saved_art_output(db, loop)) is not None:
            _, seed = direction_loop(db, run.id)
            if actor != loop.actor_id or seed.task != task:
                raise DomainError("ART_TASK_CONFLICT", "同一美术交付不能更换操作者或冻结目标", 409)
            direction = completed_art_direction(loop)
            return ArtGenerationResult(direction=direction, delivery=replayed)
    direction = propose_art(factory, settings, run_id, actor, task)
    delivery = None
    if direction.status == "COMPLETED":
        assert direction.loop_id is not None
        delivery = publish_art_direction(factory, settings, direction.loop_id, actor)
    return ArtGenerationResult(direction=direction, delivery=delivery)
