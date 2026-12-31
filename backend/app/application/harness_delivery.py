"""Bind Pi terminal arguments to Python-owned schemas and domain receipts."""

from contextlib import contextmanager
from itertools import islice
from threading import Lock
from typing import Annotated
from uuid import UUID

from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field, ValidationError
from referencing import Registry
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.contracts import read_script_content
from app.agents.script_rewrite import RewriteResult
from app.application import director_planning, director_revision, producer_planning
from app.application.agent_runtime.execution import AgentOutputProjection, AgentSubmission, Binding
from app.application.art_direction import validate_art_direction
from app.application.continuity_reviewer import validate_reviewer_result
from app.application.director_performance import director_contracts
from app.application.director_submission import check_scope, scene_submission
from app.application.director_validation import revision_input
from app.application.harness_control import action, conflict, denied, plan
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest, AgentToolMessage
from app.domain.agent_runtime import AgentDecision
from app.domain.agent_tools import AgentToolFeedback
from app.domain.art_direction import ArtDirectionResult
from app.domain.continuity_reviews import ContinuityReview
from app.domain.director_collaboration import CollaborativeDirectorDecision
from app.domain.director_creation import COLLABORATIVE_DIRECTOR_VERSIONS
from app.domain.director_performance import is_performance_director
from app.domain.generation_requests import safe_metadata
from app.domain.producer_series import plan_model
from app.domain.series_planning import read_outline_content
from app.domain.versions import digest
from app.domain.video_temporal_reviewer import TemporalAssessment
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import WorkflowRun

_active: dict[UUID, Binding] = {}
_guard = Lock()


@contextmanager
def active_binding(loop_id: UUID, binding: Binding):
    with _guard:
        if loop_id in _active:
            raise DomainError("AGENT_LOOP_BUSY", "此循环已有执行者", 409)
        _active[loop_id] = binding
    try:
        yield
    finally:
        with _guard:
            del _active[loop_id]


def registered(loop_id: UUID) -> Binding | None:
    return _active.get(loop_id)


class PiToolMessage(AgentToolMessage):
    """Only Pi's materialized history uses provider-native composite call IDs."""

    call_id: Annotated[str, Field(pattern=r"^[!-~]{1,512}$")]


def project(
    db: Session, loop: AgentLoop, projection: AgentOutputProjection, args: dict
) -> BaseModel:
    seed = AgentModelRequest.model_validate(loop.seed_json)
    tools = db.scalars(
        select(AgentLoopAction)
        .where(AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "TOOL")
        .order_by(AgentLoopAction.created_at, AgentLoopAction.id)
    )
    call_ids = {
        "loop-" + digest([seed.operation_key, part["id"]]): part["id"]
        for model in db.scalars(
            select(AgentLoopAction).where(
                AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "MODEL"
            )
        )
        for part in ((model.result_json or {}).get("message") or {}).get("content", [])
        if part.get("type") == "toolCall"
    }
    history = list(seed.messages)
    for tool in tools:
        if tool.result_json:
            feedback = AgentToolFeedback.model_validate(tool.result_json)
            history.append(PiToolMessage(call_id=call_ids[tool.action_key], feedback=feedback))
    model = projection.wire_model
    value = model.model_validate(
        {"decision": "COMPLETE", "result": args, "human_request": None}
        if issubclass(model, AgentDecision)
        else args
    )
    decision = projection.materialize(seed.model_copy(update={"messages": history}), value)
    if not isinstance(decision, AgentDecision) or decision.result is None:
        raise denied()
    return decision.result


def director_submission(
    db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, name: str
) -> AgentSubmission | None:
    active = registered(loop.id)
    if active:
        return active.submission
    if loop.seed_json["agent_name"] != "director":
        return None
    contracts = director_contracts(run.workflow_version)
    if name == "submit_director_plan":
        return director_planning._plan_submission(contracts, run.id)
    if name != "submit_scene_draft":
        return None
    from app.domain.director_creation import DirectorFragment

    first = loop.seed_json["messages"][0]["data"]
    frozen = contracts.plan.model_validate(first["plan"])
    contract = action(db, loop, "contract")
    assert contract
    previous = first.get("previous_shots", [])
    model = (
        DirectorFragment
        if contract.request_json.get("result") == "DirectorFragment"
        else contracts.fragment
    )
    return scene_submission(
        db,
        AgentModelRequest.model_validate(loop.seed_json),
        UUID(first["plan_loop_id"]),
        frozen,
        revision_input(db, run, frozen, settings),
        first["scene"]["scene_no"],
        model,
        performance=is_performance_director(run.workflow_version),
        previous_count=previous[-1]["shot_no"] if previous else 0,
    )


def correction(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    loop: AgentLoop,
    code: str,
    issues: str | None,
) -> dict | None:
    contract = action(db, loop, "contract")
    if not contract:
        return None
    submission = director_submission(db, settings, run, loop, contract.request_json["delivery"])
    if not submission:
        return None
    attempt = 1 + sum(
        bool((a.result_json or {}).get("feedback"))
        for a in db.scalars(
            select(AgentLoopAction).where(
                AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind.in_(("MODEL", "SUBMIT"))
            )
        )
    )
    feedback = submission.feedback(code, attempt, issues)
    return feedback.data if feedback else None


def bind(
    db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, name: str, args: dict
) -> BaseModel:
    seed = AgentModelRequest.model_validate(loop.seed_json)
    key = seed.operation_key
    first = loop.seed_json["messages"][0]["data"]
    contract = action(db, loop, "contract")
    assert contract
    kind = contract.request_json.get("result")
    match seed.agent_name, name:
        case "producer", "submit_result" if kind == "VoiceCastingResult":
            from app.application.short_drama_voice_casting import VoiceCastingResult

            result = VoiceCastingResult.model_validate(args)
            if (
                {c.role_id for c in result.choices} != {r["role_id"] for r in first["roles"]}
                or len(result.choices) != len(first["roles"])
                or not {c.voice_id for c in result.choices} <= {v["id"] for v in first["voices"]}
            ):
                raise DomainError(
                    "SHORT_DRAMA_VOICE_SELECTION_INVALID", "音色分配超出授权范围", 422
                )
            return result
        case "continuity_reviewer", "submit_result" if kind == "FeedbackDecision":
            from app.application.continuity_feedback import (
                FeedbackDecision,
                FeedbackSeed,
                validate_feedback_decision,
            )

            feedback = FeedbackDecision.model_validate(args)
            validate_feedback_decision(
                db,
                feedback,
                settings=settings,
                run_id=run.id,
                actor=loop.actor_id,
                seed=FeedbackSeed.model_validate(first),
            )
            return feedback
        case "producer", "submit_producer_plan" if "observation" in first:
            from app.application import producer_replanning

            proposal = producer_replanning.replan_model(run.workflow_version).model_validate(args)
            producer_replanning._validate(
                db, run.id, UUID(first["observation"]["id"]), proposal, settings
            )
            return proposal
        case "screenwriter", "submit_outline" if kind:
            from app.application import screenwriter_planning as writer

            series = "narrative_context" in run.input_json
            plan_type = writer.SeriesScreenwriterPlan if series else writer.ScreenwriterPlan
            projection = writer._episode_output(seed, plan_type, series=series)
            planned = plan_type.model_validate(
                project(db, loop, projection, args) if projection else args
            )
            writer._validate(
                db, run.id, planned, int(key.split(":attempt:")[1]) if ":attempt:" in key else 0
            )
            return planned
        case "screenwriter", "submit_script" if kind:
            from app.application import screenwriter_creation as creation

            series = "narrative_context" in run.input_json
            fragment_type = creation.SeriesScriptFragment if series else creation.ScriptFragment
            writer_plan = creation.SeriesScreenwriterPlan if series else creation.ScreenwriterPlan
            written = fragment_type.model_validate(args)
            creation._validate_fragment(
                db,
                run.id,
                UUID(first["plan_loop_id"]),
                writer_plan.model_validate(first["plan"]),
                first["scene_no"],
                written,
            )
            return written
        case "screenwriter", "submit_scene_rewrite" if kind:
            from app.application import screenwriter_revision as revision

            critique_type = (
                revision.SeriesScriptCritique
                if "narrative_context" in run.input_json
                else revision.ScriptCritique
            )
            critique = critique_type.model_validate(args)
            revision._validate(db, run.id, key, critique, settings, ":human:" in key)
            return critique
        case "director", "submit_revision_decision":
            contracts = director_contracts(run.workflow_version)
            model = (
                CollaborativeDirectorDecision
                if run.workflow_version in COLLABORATIVE_DIRECTOR_VERSIONS
                else contracts.decision
            )
            report = model.model_validate(args)
            director_revision._validate(db, run.id, key, report, settings, ":human:" in key)
            return report
        case "director", "submit_director_plan":
            contracts = director_contracts(run.workflow_version)
            submission = director_planning._plan_submission(contracts, run.id)
            director_plan = submission.bind(submission.model.model_validate(args))
            attempt = int(key.split(":attempt:")[1]) if ":attempt:" in key else 0
            director_planning._validate(db, run.id, director_plan, settings, attempt)
            return director_plan
        case "director", "submit_scene_draft":
            plan_id = UUID(first["plan_loop_id"])
            frozen = director_contracts(run.workflow_version).plan.model_validate(first["plan"])
            number = first["scene"]["scene_no"]
            scene = director_submission(db, settings, run, loop, name)
            assert scene
            fragment = scene.bind(scene.model.model_validate(args))
            check_scope(fragment, plan_id, frozen, number)
            from app.application import director_creation, director_working

            if kind == "DirectorFragment":
                from app.domain.director_creation import DirectorFragment

                director_creation._validate_fragment(
                    db,
                    settings,
                    run.id,
                    plan_id,
                    frozen,
                    number,
                    DirectorFragment.model_validate(fragment.model_dump(mode="json")),
                )
            else:
                director_working._validate(db, settings, run.id, plan_id, frozen, number, fragment)
            return fragment
        case "producer", "submit_producer_plan":
            from app.application.short_drama_planning import SHORT_DRAMA_PLAN_OUTPUT

            production = plan_model(run.workflow_version).model_validate(
                project(db, loop, SHORT_DRAMA_PLAN_OUTPUT, args)
                if seed.result_schema_version == SHORT_DRAMA_PLAN_OUTPUT.schema_version
                else args
            )
            producer_planning._validate(db, run.id, production, settings)
            return production
        case "art_director", "submit_art_proposal" | "submit_art_opinion":
            art = ArtDirectionResult.model_validate(args)
            validate_art_direction(db, settings, run.id, art)
            return art
        case "continuity_reviewer", "submit_continuity_report":
            from app.application.continuity_report import REVIEW_OUTPUT

            review = ContinuityReview.model_validate(
                project(db, loop, REVIEW_OUTPUT, args) if kind else args
            )
            validate_reviewer_result(db, settings, run.id, review)
            return review
        case "continuity_reviewer", "submit_temporal_report":
            assessment = TemporalAssessment.model_validate(args)
            if [item.time_ms for item in assessment.observations] != [
                s["time_ms"] for s in first["samples"]
            ]:
                raise DomainError("VIDEO_REVIEW_EVIDENCE_INVALID", "采样证据不符", 422)
            return assessment
        case "screenwriter", "submit_outline":
            return read_outline_content(args)
        case "screenwriter", "submit_script":
            return read_script_content(args)
        case "screenwriter", "submit_scene_rewrite":
            return RewriteResult.model_validate(args)
    raise denied()


def rejected(errors: list[dict], recoverable: bool = True) -> dict:
    return {"accepted": False, "recoverable": recoverable, "errors": errors}


def validate(
    db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, name: str, args: dict
) -> dict:
    contract = action(db, loop, "contract")
    if contract:
        schema = contract.request_json["schema"]
        if (
            name != contract.request_json["delivery"]
            or contract.request_json.get("resultHash", digest(schema)) != loop.result_schema_sha256
        ):
            raise denied()
        validator = Draft202012Validator(schema, registry=Registry())
        errors = [
            {"path": e.json_path, "code": e.validator}
            for e in islice(validator.iter_errors(args), 16)
        ]
        if errors:
            return rejected(errors)
    safe_metadata(args)
    active = registered(loop.id)
    if not contract:
        raise denied()
    if active:
        if active.projection:
            value = project(db, loop, active.projection, args)
        elif active.submission:
            value = active.submission.bind(active.submission.model.model_validate(args))
        else:
            value = active.result.model_validate(args)
        if active.validate:
            active.validate(db, value)
    elif name == "submit_result" and not contract.request_json.get("result"):
        return {"accepted": True, "result": args}
    else:
        value = bind(db, settings, run, loop, name, args)
    return {"accepted": True, "result": value.model_dump(mode="json")}


def submit(db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, data: dict) -> dict:
    name, args = data["name"], data["args"]
    if not isinstance(name, str) or not isinstance(args, dict):
        return rejected([{"path": "$", "code": "INVALID_ARGUMENTS"}])
    row = plan(
        db, loop, data["idempotency_key"], "SUBMIT", {"name": name, "argsSha256": digest(args)}
    )
    if row.result_json is not None:
        return row.result_json
    try:
        with db.begin_nested():
            result = validate(db, settings, run, loop, name, args)
    except ValidationError as exc:
        result = rejected(
            [
                {"path": ".".join(map(str, e["loc"])) or "$", "code": e["type"]}
                for e in exc.errors(include_input=False)[:16]
            ]
        )
    except DomainError as exc:
        result = rejected([{"path": "$", "code": exc.code}], exc.status_code == 422)
    except ValueError:
        result = rejected([{"path": "$", "code": "INVALID_ARGUMENTS"}])
    if not result["accepted"]:
        contract = action(db, loop, "contract")
        if contract and contract.request_json.get("result"):
            error = result["errors"][0]["code"]
            code = error if error.isupper() else "GATEWAY_INVALID_RESPONSE"
            result.update(code=code, recoverable=False)
            if feedback := correction(db, settings, run, loop, code, None):
                result.update(feedback=feedback, recoverable=True)
    row.result_json = result
    return result


def after_tool(
    db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, key: str, calls: list[dict]
) -> dict | None:
    # Pi executes a turn's calls sequentially. A partial batch cannot certify a plan.
    if not calls or key != "loop-" + digest([loop.seed_json["operation_key"], calls[-1]["id"]]):
        return None
    for part in calls[:-1]:
        prior_key = "loop-" + digest([loop.seed_json["operation_key"], part["id"]])
        prior = action(db, loop, prior_key)
        if not prior or (prior.kind != "EVENT" and prior.result_json is None):
            return None
    existing = action(db, loop, "complete:" + key)
    if existing:
        if (
            existing.kind != "SUBMIT"
            or not existing.result_json
            or not existing.result_json.get("accepted")
        ):
            raise conflict()
        return existing.result_json["result"]
    active = registered(loop.id)
    if active and active.complete:
        value = active.complete(db)
        if value is not None and active.validate:
            active.validate(db, value)
    elif loop.seed_json["agent_name"] == "producer":
        value = producer_planning._complete_short_drama_plan(db, run_id=run.id)
        if value is not None:
            producer_planning._validate(db, run.id, value, settings)
    else:
        from app.application.art_direction import _short_drama_completion

        complete = _short_drama_completion(db, run)
        value = complete(db) if complete else None
        if value is not None:
            validate_art_direction(db, settings, run.id, value)
    if value is None:
        return None
    row = plan(db, loop, "complete:" + key, "SUBMIT", {"tool": key})
    result = value.model_dump(mode="json")
    if not row.result_json:
        row.result_json = {"accepted": True, "result": result}
    elif row.result_json["result"] != result:
        raise denied()
    return result


def verify_delivery(db: Session, loop: AgentLoop, name: str, expected: BaseModel) -> None:
    """Link a completed result to the exact settled Pi tool call and accepted submission."""
    from app.application.gateway_accounting import latest_receipt

    seed = AgentModelRequest.model_validate(loop.seed_json)
    contract = action(db, loop, "contract")
    snapshot = loop.session_state_json or {}
    turn = snapshot.get("turn", 0)
    if (
        digest(loop.seed_json) != loop.request_sha256
        or not contract
        or contract.request_json["delivery"] != name
        or contract.request_sha256 != digest(contract.request_json)
        or type(turn) is not int
        or turn < 1
    ):
        raise ValueError("Invalid frozen delivery")
    row = action(db, loop, f"model:{turn - 1}")
    while row and row.gateway_call_id:
        receipt = latest_receipt(db, row.gateway_call_id)
        if not receipt or receipt.status != "NOT_ACCEPTED" or receipt.actual_cost != 0:
            break
        row = action(db, loop, "retry:" + str(row.gateway_call_id))
    if (
        not row
        or row.kind != "MODEL"
        or row.request_sha256 != digest(row.request_json)
        or row.request_json.get("stepKey") != seed.operation_key
        or not row.gateway_call_id
        or not row.result_json
        or row.result_json.get("status") != "SUCCEEDED"
    ):
        raise ValueError("Missing model receipt")
    receipt = latest_receipt(db, row.gateway_call_id)
    message = row.result_json["message"]
    if (
        not receipt
        or receipt.status != "SUCCEEDED"
        or row.result_json["settlement"]
        != digest({"message": message, "usage": message["usage"], "errorCode": None})
    ):
        raise ValueError("Missing settlement")
    for part in message["content"]:
        if part.get("type") != "toolCall" or part.get("name") != name:
            continue
        key = "loop-" + digest([seed.operation_key, part["id"]])
        submit_row = action(db, loop, key)
        if (
            submit_row
            and submit_row.kind == "SUBMIT"
            and submit_row.request_json == {"name": name, "argsSha256": digest(part["arguments"])}
            and submit_row.request_sha256 == digest(submit_row.request_json)
            and submit_row.result_json
            == {"accepted": True, "result": expected.model_dump(mode="json")}
        ):
            return
    raise ValueError("Missing accepted submission")
