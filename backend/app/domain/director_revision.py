"""Bounded director work, local edits and source-bound check decisions."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.agents.contracts import CharacterAsset, Identifier, Scene, ScriptContent, ShotContent
from app.domain.agent_tools import CHECK_TOOL as CHECK_TOOL
from app.domain.agent_tools import AgentToolContract
from app.domain.director_planning import DirectorEvidence, DirectorPlan
from app.domain.director_submission import SCENE_INSTRUCTIONS
from app.domain.generation_requests import safe_metadata
from app.domain.screenwriter_creation import AutomaticRevisionRounds, ScreenwriterOptions

WORKING_VERSION: Literal["director-working/1"] = "director-working/1"
REVISION_VERSION: Literal["director-revision/1"] = "director-revision/1"
WORKING_PROMPT = (
    "仅细化当前场景，每镜 500 至 30000 毫秒，合计须等于已保存的场景估时。" + SCENE_INSTRUCTIONS
)
REVISION_PROMPT = (
    "先用 check_director_storyboard 检查 operation_key 与 source_sha256 对应的原稿。"
    "ACCEPT 和 ESCALATE 引用本轮无补丁回执，REVISE 引用本轮预检通过的单场补丁回执。"
    "保留场景身份及范围外字段，遵守 remaining_patches。"
)


class DirectorRevisionOptions(ScreenwriterOptions):
    director_revision_rounds: AutomaticRevisionRounds | None = None
    director_art_collaboration: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def professional_director_revision(self):
        if self.director_revision_rounds is not None and not self.professional:
            raise ValueError("Director revision requires professional creation")
        if self.director_art_collaboration and (
            not self.professional or self.director_revision_rounds is None
        ):
            raise ValueError(
                "Art collaboration requires the professional director revision workflow"
            )
        return self


class DirectorWorkingShot(ShotContent):
    """Keep shared shot fields, but defer reparable constraints to the actual check tool."""

    shot_no: int = Field(strict=True)
    scene_no: int = Field(strict=True)
    duration_ms: int = Field(strict=True, ge=-1800000, le=1800000)

    @model_validator(mode="after")
    def check_details(self) -> "DirectorWorkingShot":
        # Overrides only the inherited publication validator; final ShotContent stays strict.
        return self


class DirectorWorkingScene(AgentToolContract):
    scene_id: Identifier
    scene_no: int = Field(strict=True, ge=1)
    shots: list[DirectorWorkingShot] = Field(min_length=1)


class DirectorWorkingFragment(DirectorWorkingScene):
    schema_version: Literal["director-working/1"] = WORKING_VERSION
    plan_loop_id: UUID
    evidence: list[DirectorEvidence] = Field(min_length=3)

    @model_validator(mode="after")
    def validate_fragment(self):
        safe_metadata(self.model_dump(mode="json"))
        if len({item.model_dump_json() for item in self.evidence}) != len(self.evidence):
            raise ValueError("Working citations must be unique")
        return self


class DirectorWorkingSeed(AgentToolContract):
    phase: Literal["DIRECT_WORKING_SCENE"] = "DIRECT_WORKING_SCENE"
    plan_loop_id: UUID
    plan: DirectorPlan
    scene: Scene
    characters: list[str] = Field(max_length=50)
    character_assets: list[CharacterAsset] = Field(max_length=50)
    previous_shots: list[DirectorWorkingShot] = Field(max_length=2)


class DirectorWorkingStoryboard(AgentToolContract):
    scenes: list[DirectorWorkingScene] = Field(min_length=1)

    @model_validator(mode="after")
    def safe_work(self):
        safe_metadata(self.model_dump(mode="json"))
        return self


class DirectorRepairBasis(AgentToolContract):
    scene_id: Identifier
    slot: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    field: str


class DirectorRepair(AgentToolContract):
    actual: str | int | list[str]
    expected: str | int | list[str] | list[int]
    basis: DirectorRepairBasis
    allowed_fields: list[str]
    linked_fields: list[str] = Field(default_factory=list)
    linked_slots: list[int] = Field(default_factory=list)
    recheck_slots: list[int] = Field(default_factory=list)


class DirectorIssue(AgentToolContract):
    repair: DirectorRepair | None = Field(default=None, exclude_if=lambda value: value is None)
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    message: str = Field(min_length=1, max_length=500)
    scene_id: Identifier | None = None
    slot: int | None = Field(default=None, strict=True, ge=0)
    line_id: Identifier | None = None
    field: str | None = Field(default=None, max_length=160)


class DirectorSceneMetrics(AgentToolContract):
    scene_id: Identifier
    duration_ms: int
    expected_duration_ms: int
    shot_count: int


class DirectorMetrics(AgentToolContract):
    expected_lines: int
    covered_lines: int
    dialogue_occurrences: int
    shot_count: int
    duration_ms: int
    lower_duration_ms: int
    upper_duration_ms: int
    scenes: list[DirectorSceneMetrics]


class DirectorPatch(AgentToolContract):
    scene_id: Identifier
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)
    shots: list[DirectorWorkingShot]


class DirectorCheckParameters(AgentToolContract):
    operation_key: str = Field(min_length=1, max_length=128)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    patch: DirectorPatch | None = None


class DirectorCheckResult(AgentToolContract):
    accepted: bool
    valid: bool
    check_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    issue_count: int = Field(ge=0)
    issues_truncated: bool
    issues: list[DirectorIssue] = Field(max_length=48)
    metrics: DirectorMetrics | None = None


class DirectorRevisionSeed(AgentToolContract):
    phase: Literal["CHECK_DIRECTOR"] = "CHECK_DIRECTOR"
    operation_key: str
    round: int = Field(strict=True, ge=0, le=8)
    remaining_patches: int = Field(strict=True, ge=0, le=8)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source: DirectorWorkingStoryboard
    script: ScriptContent
    plan: DirectorPlan
    checks: DirectorCheckResult
    previous_reason: str = Field(default="", max_length=1000)


class DirectorRevisionDecision(AgentToolContract):
    schema_version: Literal["director-revision/1"] = REVISION_VERSION
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    check_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["ACCEPT", "REVISE", "ESCALATE"]
    reason: str = Field(min_length=1, max_length=1000)
