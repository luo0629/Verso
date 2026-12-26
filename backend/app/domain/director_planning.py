"""Director working plans and bounded investigation; neither can publish assets."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.agents.contracts import Identifier
from app.domain.agent_tools import RESEARCH_TOOL as RESEARCH_TOOL
from app.domain.agent_tools import AgentToolContract, EvidenceReceipt
from app.domain.generation_requests import safe_metadata
from app.domain.screenwriter_planning import OpenQuestion, Text

PLAN_VERSION: Literal["director-plan/1"] = "director-plan/1"
PLANNING_PROMPT = (
    "用 investigate_production 核对已批准剧本、视觉规范与能力声明。"
    "按 constraints 的场次顺序提交计划，evidence 引用本轮实际材料的身份与哈希。"
)


class ScriptQuery(AgentToolContract):
    path: Literal["script"]
    scene_ids: list[Identifier] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def unique_scenes(self):
        if self.scene_ids is not None and len(set(self.scene_ids)) != len(self.scene_ids):
            raise ValueError("Scene selection must be unique")
        return self


class VisualQuery(AgentToolContract):
    path: Literal["visual"]


class AssetQuery(AgentToolContract):
    path: Literal["assets"]
    version_ids: list[UUID] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_versions(self):
        if len(set(self.version_ids)) != len(self.version_ids):
            raise ValueError("Asset versions must be unique")
        return self


class CatalogQuery(AgentToolContract):
    path: Literal["catalog"]
    asset_type: Literal["CHARACTER", "SCENE", "PROP", "STYLE"]
    name: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=4, strict=True, ge=1, le=8)


class CapabilityQuery(AgentToolContract):
    path: Literal["capabilities"]
    provider: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)


class InvestigateProductionParameters(AgentToolContract):
    query: Annotated[
        ScriptQuery | VisualQuery | AssetQuery | CatalogQuery | CapabilityQuery,
        Field(discriminator="path"),
    ]
    refresh: bool = Field(default=False, strict=True)


class DirectorEvidence(AgentToolContract):
    manifest_id: UUID
    source_kind: Literal["SCRIPT", "VISUAL", "ASSET", "CAPABILITY"]
    source_id: UUID
    bound_manifest_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProductionMaterial(DirectorEvidence):
    content: dict


class ProductionMissing(AgentToolContract):
    selector: dict
    reason: Literal["NOT_FOUND", "INPUT_NOT_USABLE", "PROVIDER_NOT_INSTALLED"]


class InvestigateProductionResult(EvidenceReceipt):
    materials: list[ProductionMaterial] = Field(max_length=8)
    missing: list[ProductionMissing] = Field(max_length=8)
    has_more: bool
    reused_binding: bool


class DirectorConstraints(AgentToolContract):
    script_version_id: UUID
    script_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    scene_ids: list[Identifier] = Field(min_length=1)
    target_duration_ms: int = Field(strict=True, ge=2500, le=1800000)
    duration_tolerance_percent: int = Field(strict=True, ge=0, le=100)


class DirectorSeed(AgentToolContract):
    constraints: DirectorConstraints
    phase: Literal["PLANNING_ONLY"] = "PLANNING_ONLY"


class DirectedScene(AgentToolContract):
    scene_id: Identifier
    dramatic_goal: Text
    emotion: Text
    staging: list[Text] = Field(min_length=1, max_length=12)
    rhythm: list[Text] = Field(min_length=1, max_length=12)
    estimated_duration_ms: int = Field(strict=True, gt=0, le=1800000)


class DirectorPlan(AgentToolContract):
    schema_version: Literal["director-plan/1"] = PLAN_VERSION
    objective: Text
    script_version_id: UUID
    script_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    target_duration_ms: int = Field(strict=True, ge=2500, le=1800000)
    estimated_duration_ms: int = Field(strict=True, gt=0, le=1800000)
    scenes: list[DirectedScene] = Field(min_length=1)
    evidence: list[DirectorEvidence] = Field(min_length=3)
    open_questions: list[OpenQuestion] = Field(max_length=16)

    @model_validator(mode="after")
    def complete_plan(self):
        if sum(scene.estimated_duration_ms for scene in self.scenes) != self.estimated_duration_ms:
            raise ValueError("Scene estimates must add up to the plan duration")
        if len({scene.scene_id for scene in self.scenes}) != len(self.scenes):
            raise ValueError("Scene identities must be unique")
        if len({item.model_dump_json() for item in self.evidence}) != len(self.evidence):
            raise ValueError("Plan citations must be unique")
        safe_metadata(self.model_dump(mode="json"))
        return self
