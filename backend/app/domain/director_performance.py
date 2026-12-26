"""Explicit performance-director contracts; archived director schemas stay frozen."""

from typing import Literal

from pydantic import Field, model_validator

from app.agents.contracts import (
    PerformanceRoute,
    SceneV3,
    ScriptContentV3,
    ShotContentV3,
)
from app.domain.director_planning import (
    PLANNING_PROMPT,
    DirectorPlan,
    DirectorSeed,
)
from app.domain.director_revision import (
    REVISION_PROMPT,
    WORKING_PROMPT,
    DirectorCheckParameters,
    DirectorPatch,
    DirectorRevisionDecision,
    DirectorRevisionOptions,
    DirectorRevisionSeed,
    DirectorWorkingFragment,
    DirectorWorkingScene,
    DirectorWorkingSeed,
    DirectorWorkingStoryboard,
)

PERFORMANCE_DIRECTOR_VERSION = "director/4.0"
PERFORMANCE_PLAN_VERSION = "director-performance-plan/1"
PERFORMANCE_WORKING_VERSION = "director-performance-working/1"
PERFORMANCE_REVISION_VERSION = "director-performance-revision/1"

PERFORMANCE_PLAN_PROMPT = PLANNING_PROMPT + (
    "使用完整 3.0 剧本。generation_routes 仅选本轮实查的 provider/model。"
)
PERFORMANCE_WORKING_PROMPT = WORKING_PROMPT + (
    "每镜填写 schema_version=3.0 与完整 performance，接续引用使用本场镜号。"
)
PERFORMANCE_REVISION_PROMPT = REVISION_PROMPT + (
    "复核原始台词、表演接续、口型和动态能力证据，保留每镜 performance。"
)


class PerformanceDirectorOptions(DirectorRevisionOptions):
    performance: Literal[True] = True

    @model_validator(mode="after")
    def require_performance_revision(self):
        if not self.professional or self.director_revision_rounds is None:
            raise ValueError("Performance direction requires professional bounded revision")
        if self.director_art_collaboration:
            raise ValueError("Performance direction currently requires a separate art review")
        return self


class PerformanceDirectorSeed(DirectorSeed):
    script: ScriptContentV3


class PerformanceDirectorPlan(DirectorPlan):
    schema_version: Literal["director-performance-plan/1"] = PERFORMANCE_PLAN_VERSION  # type: ignore[assignment]
    generation_routes: list[PerformanceRoute] = Field(default_factory=list, max_length=10)


class PerformanceWorkingShot(ShotContentV3):
    """Repairable numbering is checked by the source-bound publication tool."""

    shot_no: int = Field(strict=True)
    scene_no: int = Field(strict=True)
    duration_ms: int = Field(strict=True, ge=-1800000, le=1800000)

    @model_validator(mode="after")
    def check_details(self):
        return self

    @model_validator(mode="after")
    def check_performance(self):
        return self


class PerformanceWorkingScene(DirectorWorkingScene):
    shots: list[PerformanceWorkingShot] = Field(min_length=1)  # type: ignore[assignment]


class PerformanceWorkingFragment(DirectorWorkingFragment):
    schema_version: Literal["director-performance-working/1"] = PERFORMANCE_WORKING_VERSION  # type: ignore[assignment]
    shots: list[PerformanceWorkingShot] = Field(min_length=1)  # type: ignore[assignment]


class PerformanceWorkingSeed(DirectorWorkingSeed):
    plan: PerformanceDirectorPlan
    scene: SceneV3
    previous_shots: list[PerformanceWorkingShot] = Field(max_length=2)  # type: ignore[assignment]


class PerformanceWorkingStoryboard(DirectorWorkingStoryboard):
    scenes: list[PerformanceWorkingScene] = Field(min_length=1)  # type: ignore[assignment]


class PerformancePatch(DirectorPatch):
    shots: list[PerformanceWorkingShot]  # type: ignore[assignment]


class PerformanceCheckParameters(DirectorCheckParameters):
    patch: PerformancePatch | None = None


class PerformanceRevisionSeed(DirectorRevisionSeed):
    source: PerformanceWorkingStoryboard
    script: ScriptContentV3
    plan: PerformanceDirectorPlan


class PerformanceRevisionDecision(DirectorRevisionDecision):
    schema_version: Literal["director-performance-revision/1"] = PERFORMANCE_REVISION_VERSION  # type: ignore[assignment]


def is_performance_director(workflow_version: str) -> bool:
    return workflow_version == PERFORMANCE_DIRECTOR_VERSION
