"""Keep actionable diagnostics separate from supplier payloads and credentials."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.gateway_accounting import latest_receipt
from app.core.errors import DomainError
from app.domain.director_performance import PERFORMANCE_PLAN_VERSION
from app.domain.director_planning import PLAN_VERSION
from app.domain.short_drama import ShortDramaIssue, ShortDramaTask
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.model_gateway import GatewayCall
from app.persistence.models import WorkflowRun

PROGRESS_EVENT = "short_drama.progress"
DETAIL = "issue_detail"
ART_BLOCKER_CODES = frozenset(
    {
        "ART_CLARIFICATION_REQUIRED",
        "ART_COMPARISON_REQUIRED",
        "ART_DELIVERY_INVALID",
        "ART_EVIDENCE_INVALID",
        "ART_EVIDENCE_REQUIRED",
        "ART_PROPOSAL_BASE_STALE",
        "ART_REUSE_INCOMPLETE",
        "ART_REUSE_STALE",
        "ART_REVIEW_NOT_READY",
        "ART_RETRY_CONSTRAINT_CONFLICT",
        "ART_RETRY_LOW_CONFIDENCE",
        "ART_RETRY_MISSING_EVIDENCE",
        "ART_RETRY_USER_DECISION",
        "SHORT_DRAMA_ART_CHANGED",
        "SHORT_DRAMA_ART_PROTECTED",
    }
)
_PUBLIC_CODES = frozenset(
    {
        "ACCOUNT_BALANCE_INSUFFICIENT",
        "AUDIO_FILE_INVALID",
        "AUDIO_PERFORMANCE_UNSUPPORTED",
        "AUDIO_RESULT_NOT_READY",
        "AUDIO_VOICE_CATALOG_QUERY_FAILED",
        "AUDIO_VOICE_CATALOG_UNAVAILABLE",
        "AUDIO_VOICE_LEDGER_NOT_APPROVED",
        "AUDIO_VOICE_PROFILE_CONFLICT",
        "AUDIO_VOICE_SCENE_UNMAPPED",
        "DIRECTOR_PLAN_DURATION",
        "DIRECTOR_PLAN_EVIDENCE",
        "DIRECTOR_PLAN_SCOPE",
        "DIRECTOR_EVIDENCE_RANGE",
        "DIRECTOR_EVIDENCE_DUPLICATE",
        "DIRECTOR_EVIDENCE_MISSING",
        "DIRECTOR_SCENE_DIALOGUE",
        "DIRECTOR_SCENE_CONTENT",
        "DIRECTOR_ASSEMBLY_INVALID",
        "DIRECTOR_REVISION_INVALID",
        "DIRECTOR_PUBLICATION_INVALID",
        "DIRECTOR_REVISION_EXHAUSTED",
        "DIRECTOR_ISSUES_UNRESOLVED",
        "DIRECTOR_CHECK_FAILED",
        "DIRECTOR_FRAGMENT_SCOPE",
        "DIRECTOR_FRAGMENT_PLAN",
        "DIRECTOR_FRAGMENT_SCENE_ID",
        "DIRECTOR_FRAGMENT_SCENE_NO",
        "DIRECTOR_FRAGMENT_EVIDENCE",
        "DIRECTOR_FRAGMENT_DURATION",
        "DIRECTOR_FRAGMENT_REFERENCE",
        "GATEWAY_CAPABILITY_REJECTED",
        "GATEWAY_INVALID_RESPONSE",
        "GATEWAY_PROVIDER_ACCESS_DENIED",
        "GATEWAY_PROVIDER_AUTHENTICATION_FAILED",
        "GATEWAY_PROVIDER_FAILED",
        "GATEWAY_PROVIDER_RATE_LIMITED",
        "GATEWAY_QUOTA_EXHAUSTED",
        "GATEWAY_RECONCILIATION_REQUIRED",
        "INVALID_IMAGE",
        "INVALID_MEDIA_OUTPUT",
        "INVALID_PROTOCOL",
        "INVALID_VIDEO",
        "MEDIA_CHECK_REQUIRED",
        "MEDIA_DOWNLOAD_FAILED",
        "MEDIA_FILE_CORRUPTED",
        "MEDIA_FORMAT_UNSUPPORTED",
        "MEDIA_IMPORT_INTERRUPTED",
        "MEDIA_MEMORY_LIMIT",
        "MEDIA_OUTPUT_INVALID",
        "MEDIA_OUTPUT_UNAVAILABLE",
        "MEDIA_RESOURCE_LIMIT",
        "MEDIA_SERVICE_CONFIG_CHANGED",
        "MEDIA_STORAGE_FAILED",
        "MEDIA_STORAGE_UNAVAILABLE",
        "MEDIA_VALIDATION_BUSY",
        "MEDIA_VALIDATION_TIMEOUT",
        "MEDIA_VALIDATION_UNAVAILABLE",
        "PROVIDER_ACCESS_DENIED",
        "PROVIDER_AUTHENTICATION_FAILED",
        "PROVIDER_ASPECT_UNSUPPORTED",
        "PROVIDER_DURATION_UNSUPPORTED",
        "PROVIDER_PARAMETERS_UNSUPPORTED",
        "PROVIDER_QUOTA_EXHAUSTED",
        "PROVIDER_RATE_LIMITED",
        "PROVIDER_REFERENCES_UNSUPPORTED",
        "PROVIDER_REJECTED",
        "PROVIDER_SIZE_UNSUPPORTED",
        "PROVIDER_TASK_UNSUPPORTED",
        "PROVIDER_VOICE_REQUIRED",
        "SERVICE_INCOMPLETE",
        "SERVICE_KEY_UNAVAILABLE",
        "SHORT_DRAMA_AUDIO_COVERAGE",
        "SHORT_DRAMA_AUDIO_DURATION",
        "SHORT_DRAMA_AUDIO_REQUIRED",
        "SHORT_DRAMA_DELIVERY_QA",
        "SHORT_DRAMA_EXPORT_WARNINGS",
        "SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED",
        "SHORT_DRAMA_FRAME_INVALID",
        "SHORT_DRAMA_INPUT_CHANGED",
        "SHORT_DRAMA_PERFORMANCE_REVIEW_REQUIRED",
        "SHORT_DRAMA_PLAN_BLOCKED",
        "SHORT_DRAMA_PLAN_SCOPE",
        "SHORT_DRAMA_REVIEW_CAPABILITY_REQUIRED",
        "SHORT_DRAMA_REVIEW_SCOPE",
        "SHORT_DRAMA_SFX_REQUIRED",
        "SHORT_DRAMA_SHOT_LIMIT",
        "SHORT_DRAMA_SPECIALIST_BLOCKED",
        "SHORT_DRAMA_SPEECH_SERVICE_REQUIRED",
        "SHORT_DRAMA_TEXT_CAPABILITY_REQUIRED",
        "SHORT_DRAMA_TEXT_SERVICE_REQUIRED",
        "SHORT_DRAMA_TTS_FAILED",
        "SHORT_DRAMA_TTS_UNCERTAIN",
        "SHORT_DRAMA_VIDEO_FORMAT_UNSUPPORTED",
        "SHORT_DRAMA_VISUAL_HUMAN_REQUIRED",
        "SHORT_DRAMA_VISUAL_RESULT_UNKNOWN",
        "SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED",
        "SHORT_DRAMA_VISUAL_REVIEW_FAILED",
        "SHORT_DRAMA_VISUAL_SCOPE",
        "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED",
        "SHORT_DRAMA_VOICE_REQUIRED",
        "SHORT_DRAMA_VOICE_SELECTION_INVALID",
        "VIDEO_OUTPUT_MISMATCH",
    }
)


def public_short_drama_error(code: str | None) -> str | None:
    from app.application.producer_diagnostics import public_diagnostic

    return code if code in _PUBLIC_CODES or code in ART_BLOCKER_CODES else public_diagnostic(code)


_MEDIA_RECEIPT_CODES = {
    "PROVIDER_INSUFFICIENT_BALANCE": "ACCOUNT_BALANCE_INSUFFICIENT",
    "PROVIDER_QUOTA_EXHAUSTED": "GATEWAY_QUOTA_EXHAUSTED",
    "PROVIDER_RATE_LIMITED": "GATEWAY_PROVIDER_RATE_LIMITED",
    "PROVIDER_AUTHENTICATION_FAILED": "GATEWAY_PROVIDER_AUTHENTICATION_FAILED",
    "PROVIDER_ACCESS_DENIED": "GATEWAY_PROVIDER_ACCESS_DENIED",
    "INPUT_INVALID": "INPUT_INVALID",
    "MEDIA_DOWNLOAD_FAILED": "MEDIA_DOWNLOAD_FAILED",
}


def media_failure_code(receipt_code: str | None, operation_code: str | None) -> str | None:
    if receipt_code is not None and receipt_code in _MEDIA_RECEIPT_CODES:
        return _MEDIA_RECEIPT_CODES[receipt_code]
    return operation_code


class ShortDramaFailure(DomainError):
    def __init__(
        self,
        error: DomainError,
        *,
        service_kind: str | None,
        service: dict | None = None,
        service_owner: str | None = None,
        task: ShortDramaTask | None = None,
        detail: str | None = None,
    ):
        super().__init__(error.code, error.message, error.status_code)
        self.phase: str | None = None
        self.service_kind = service_kind
        self.service_owner = service_owner
        self.task = task
        # Callers supply domain evidence, independent of the underlying error message.
        self.detail = (detail or "").strip()[:240].rstrip() or None
        service = service or {}
        self.supplier = service.get("supplier_name") or service.get("supplier")
        self.model = service.get("model")

    def record(self, phase: str) -> dict:
        return {
            "phase": self.phase or phase,
            "code": public_short_drama_error(self.code),
            "service_kind": self.service_kind,
            "supplier": self.supplier,
            "model": self.model,
            "service_owner": self.service_owner,
            **({"task": self.task.model_dump(mode="json")} if self.task else {}),
            **({"detail": self.detail} if self.detail else {}),
        }


def text_failure(
    error: DomainError,
    owner: str,
    service: dict | None,
    *,
    task: ShortDramaTask | None = None,
    detail: str | None = None,
) -> ShortDramaFailure:
    return ShortDramaFailure(
        error,
        service_kind="TEXT",
        service=service,
        service_owner=owner,
        task=task,
        detail=detail,
    )


def public_issue(record: dict, actor: str) -> ShortDramaIssue:
    owns_service = record.get("service_owner") == actor
    return ShortDramaIssue(
        phase=record["phase"],
        code=record["code"],
        service_kind=record.get("service_kind"),
        supplier=record.get("supplier") if owns_service else None,
        model=record.get("model") if owns_service else None,
        task=record.get("task") if owns_service else None,
        detail=record.get("detail"),
    )


def _director_response_reason(evidence: str) -> str:
    if evidence == "FINAL_JSON":
        return "模型没有返回可解析的完整计划。"
    if evidence == "TOOL_CALLS":
        return "模型查询制作资料时，返回的工具调用格式有误。"
    if evidence == "CHAT_ENVELOPE":
        return "模型服务的响应格式异常。"
    if not evidence.startswith("FINAL_SCHEMA"):
        return "模型响应未通过校验，服务未提供具体字段。"
    if "$.result:value_error" in evidence:
        return "计划整体校验失败，各场时长合计、场景或资料引用可能不一致。"
    if "$:value_error" in evidence:
        return "模型的完成状态与提交的计划或待确认问题不一致。"
    fields = {
        ".content_sha256:": "制作资料校验值",
        ".script_sha256:": "剧本校验值",
        ".script_version_id:": "剧本版本编号",
        ".schema_version:": "计划格式版本",
        ".target_duration_ms:": "目标时长",
        ".estimated_duration_ms:": "预计时长",
        ".staging": "场景调度",
        ".rhythm": "场景节奏",
        ".objective:": "规划目标",
        ".open_questions": "待确认问题列表",
        ".evidence": "制作资料引用",
        ".scenes": "场景安排",
        ".generation_routes": "生成方式",
        ".decision:": "完成状态",
        ".human_request": "人工确认信息",
        ".result": "计划内容",
    }
    first = evidence.partition(" ")[2].partition(" ")[0]
    field = next((label for key, label in fields.items() if key in first), "计划")
    if first.endswith(":missing"):
        return f"模型返回的计划缺少{field}。"
    if first.endswith(":extra_forbidden"):
        return f"模型返回的{field}含有多余字段。"
    if first.endswith(":literal_error"):
        return f"模型返回的{field}与要求不符。"
    return f"模型返回的{field}格式有误。"


def director_response_issue(
    db: Session, run: WorkflowRun, project_id: UUID, actor: str, issue: ShortDramaIssue
) -> ShortDramaIssue:
    # Use the last model action of this production's failed director, never an earlier
    # rejected draft or another production's most recent call in the same episode.
    query = (
        select(GatewayCall.id, WorkflowRun.id, GatewayCall.parameters_json)
        .select_from(WorkflowRun)
        .join(AgentRunLimit, AgentRunLimit.run_id == WorkflowRun.id)
        .join(AgentLoop, AgentLoop.run_id == WorkflowRun.id)
        .join(AgentLoopAction, AgentLoopAction.loop_id == AgentLoop.id)
        .join(GatewayCall, GatewayCall.id == AgentLoopAction.gateway_call_id)
        .where(
            AgentRunLimit.root_run_id == run.id,
            AgentRunLimit.parent_run_id == run.id,
            AgentRunLimit.project_id == project_id,
            AgentRunLimit.actor_id == actor,
            WorkflowRun.episode_id == run.episode_id,
            WorkflowRun.workflow_type == "storyboard",
            WorkflowRun.status == "FAILED",
            WorkflowRun.error_code == "GATEWAY_INVALID_RESPONSE",
            AgentLoop.project_id == project_id,
            AgentLoop.actor_id == actor,
            AgentLoop.status == "STOPPED",
            AgentLoop.outcome_json["stop_code"].as_string() == WorkflowRun.error_code,
            AgentLoopAction.kind == "MODEL",
            GatewayCall.workflow_id == WorkflowRun.id,
            GatewayCall.project_id == project_id,
            GatewayCall.episode_id == run.episode_id,
            GatewayCall.actor == actor,
            GatewayCall.task == "storyboard",
        )
        .order_by(GatewayCall.created_at.desc(), GatewayCall.id.desc())
        .limit(1)
    )
    if issue.task and issue.task.id != run.id:
        query = query.where(WorkflowRun.id == issue.task.id)
    row = db.execute(query).first()
    if not row:
        return issue
    call_id, child_id, parameters = row
    receipt = latest_receipt(db, call_id)
    if (
        not receipt
        or receipt.kind != "INITIAL"
        or receipt.status != "FAILED"
        or receipt.error_code != "INVALID_RESPONSE"
    ):
        return issue
    detail = issue.detail
    if parameters.get("result_schema_version") in {PLAN_VERSION, PERFORMANCE_PLAN_VERSION}:
        detail = "分镜规划：" + _director_response_reason(receipt.evidence or "")
    return issue.model_copy(
        update={"task": ShortDramaTask(id=child_id, family="WORKFLOW"), "detail": detail}
    )


@contextmanager
def at_phase(phase: str) -> Iterator[None]:
    try:
        yield
    except DomainError as error:
        if isinstance(error, ShortDramaFailure):
            error.phase = error.phase or phase
            raise
        failure = ShortDramaFailure(error, service_kind=None)
        failure.phase = phase
        raise failure from error
