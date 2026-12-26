"""Versioned working shots; publication remains in the original artifact service."""

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.agents.contracts import (
    CharacterAsset,
    Identifier,
    Scene,
    ShotContent,
    StoryboardContent,
)
from app.domain.agent_tools import AgentToolContract
from app.domain.director_performance import PERFORMANCE_DIRECTOR_VERSION
from app.domain.director_planning import DirectorEvidence, DirectorPlan
from app.domain.director_submission import SCENE_INSTRUCTIONS
from app.domain.generation_requests import safe_metadata

DIRECTOR_VERSION = "director/1.0"
PRODUCTION_VERSION = "production/1.0"
REVISED_PRODUCTION_VERSION = "production/2.0"
ITERATIVE_DIRECTOR_VERSION = "director/2.0"
ITERATIVE_PRODUCTION_VERSION = "production/3.0"
REVISED_ITERATIVE_PRODUCTION_VERSION = "production/4.0"
COLLABORATIVE_DIRECTOR_VERSION = "director/3.0"
COLLABORATIVE_PRODUCTION_VERSION = "production/5.0"
REVISED_COLLABORATIVE_PRODUCTION_VERSION = "production/6.0"
COLLABORATIVE_DIRECTOR_VERSIONS = {
    COLLABORATIVE_DIRECTOR_VERSION,
    COLLABORATIVE_PRODUCTION_VERSION,
    REVISED_COLLABORATIVE_PRODUCTION_VERSION,
}
ITERATIVE_DIRECTOR_VERSIONS = {
    PERFORMANCE_DIRECTOR_VERSION,
    ITERATIVE_DIRECTOR_VERSION,
    ITERATIVE_PRODUCTION_VERSION,
    REVISED_ITERATIVE_PRODUCTION_VERSION,
} | COLLABORATIVE_DIRECTOR_VERSIONS
PRODUCTION_VERSIONS = {
    COLLABORATIVE_PRODUCTION_VERSION,
    REVISED_COLLABORATIVE_PRODUCTION_VERSION,
    PRODUCTION_VERSION,
    REVISED_PRODUCTION_VERSION,
    ITERATIVE_PRODUCTION_VERSION,
    REVISED_ITERATIVE_PRODUCTION_VERSION,
}
DIRECTOR_VERSIONS = {DIRECTOR_VERSION} | PRODUCTION_VERSIONS | ITERATIVE_DIRECTOR_VERSIONS
FRAGMENT_VERSION: Literal["director-fragment/1"] = "director-fragment/1"
FRAGMENT_PROMPT = (
    "按冻结计划拆解指定场景。每镜 500 至 30000 毫秒，本场总时长等于计划估时。" + SCENE_INSTRUCTIONS
)


class DirectorFragment(AgentToolContract):
    schema_version: Literal["director-fragment/1"] = FRAGMENT_VERSION
    plan_loop_id: UUID
    scene_id: Identifier
    scene_no: int = Field(strict=True, ge=1)
    shots: list[ShotContent] = Field(min_length=1)
    evidence: list[DirectorEvidence] = Field(min_length=3)

    @model_validator(mode="after")
    def complete_scene(self):
        StoryboardContent(shots=self.shots).check_generated_motion()
        if any(
            shot.scene_id != self.scene_id or shot.scene_no != self.scene_no for shot in self.shots
        ):
            raise ValueError("Working shots must belong to the requested scene")
        if len({item.model_dump_json() for item in self.evidence}) != len(self.evidence):
            raise ValueError("Working shot citations must be unique")
        safe_metadata(self.model_dump(mode="json"))
        return self


class DirectorFragmentSeed(AgentToolContract):
    phase: Literal["DIRECT_SCENE_ONLY"] = "DIRECT_SCENE_ONLY"
    plan_loop_id: UUID
    plan: DirectorPlan
    scene: Scene
    characters: list[str] = Field(max_length=50)
    character_assets: list[CharacterAsset] = Field(max_length=50)
    previous_shots: list[ShotContent] = Field(max_length=2)
