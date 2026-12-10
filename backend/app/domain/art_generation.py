"""A proposal delivery receipt over the existing art and durable runtime records."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.agent_runtime import AgentLoopResult
from app.domain.agent_tools import AgentToolContract
from app.domain.art_direction import (
    ArtDirectionResult,
    ArtDirectionSeed,
    ArtEvidence,
    ArtOptionAssessment,
)
from app.domain.art_proposals import Checksum
from app.domain.versions import digest

DELIVERY_KEY = "art-generation/1:delivery"
DELIVERY_KIND = "ART_DELIVERY"
REUSE_KIND = "ART_DESIGN_REUSE"


class ArtDeliveryInput(AgentToolContract):
    schema_version: Literal["art-generation/1"] = "art-generation/1"
    seed: ArtDirectionSeed
    input_sha256: Checksum
    agent_request_sha256: Checksum
    startup_manifest_id: UUID
    direction_sha256: Checksum
    evidence: list[ArtEvidence] = Field(min_length=2, max_length=64)
    assessments: list[ArtOptionAssessment] = Field(min_length=1, max_length=4)
    comparison_sha256: Checksum


class ArtDelivery(AgentToolContract):
    schema_version: Literal["art-generation/1"] = "art-generation/1"
    project_id: UUID
    episode_id: UUID
    run_id: UUID
    loop_id: UUID
    proposal_id: UUID
    version_id: UUID
    review_request_id: UUID
    option_id: UUID
    direction_sha256: Checksum


class ReusedArtAsset(AgentToolContract):
    asset_id: UUID
    asset_version_id: UUID | None
    asset_version_sha256: Checksum | None
    approved_design_id: UUID | None


class ArtDesignReuse(AgentToolContract):
    receipt_id: UUID
    project_id: UUID
    episode_id: UUID
    root_run_id: UUID
    run_id: UUID
    loop_id: UUID
    script_version_id: UUID
    option_id: UUID
    direction_sha256: Checksum
    comparison_sha256: Checksum
    visual_bible_version_id: UUID | None
    visual_bible_sha256: Checksum
    asset_baselines: list[ReusedArtAsset]


class ArtGenerationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    direction: AgentLoopResult[ArtDirectionResult]
    delivery: ArtDelivery | ArtDesignReuse | None = None

    @model_validator(mode="after")
    def matching_delivery(self):
        if (self.delivery is not None) != (self.direction.status == "COMPLETED"):
            raise ValueError("Only a completed direction has an art delivery")
        if self.delivery is not None and (
            self.delivery.loop_id != self.direction.loop_id
            or self.delivery.run_id != self.direction.run_id
            or self.delivery.project_id != self.direction.project_id
            or self.direction.result is None
            or self.delivery.direction_sha256
            != digest(self.direction.result.model_dump(mode="json"))
        ):
            raise ValueError("The delivery must identify the exact completed direction")
        return self
