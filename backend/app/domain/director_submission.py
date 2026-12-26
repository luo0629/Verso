"""The director selects plan evidence and describes shots within one server-owned scene."""

from typing import Annotated, Literal

from pydantic import Field

from app.agents.contracts import ShotDescription, ShotPerformance
from app.domain.agent_tools import AgentToolContract

SCENE_SUBMISSION = "director-scene-submission/1"
PERFORMANCE_SUBMISSION = "director-performance-submission/1"
SCENE_INSTRUCTIONS = (
    "提交 shots 和 evidence_indices。本场 shot_no 从 1 递增，"
    "evidence_indices 从 plan.evidence 中按一基序号选取剧本、规范和能力依据。"
)


class SceneShot(ShotDescription):
    shot_no: int = Field(strict=True)
    duration_ms: int = Field(strict=True, ge=-1800000, le=1800000)


class PerformanceSceneShot(SceneShot):
    schema_version: Literal["3.0"] = "3.0"
    performance: ShotPerformance


class SceneSubmission(AgentToolContract):
    shots: list[SceneShot] = Field(min_length=1)
    evidence_indices: list[Annotated[int, Field(strict=True)]]


class PerformanceSubmission(SceneSubmission):
    shots: list[PerformanceSceneShot] = Field(min_length=1)  # type: ignore[assignment]
