"""The director selects plan evidence and describes shots within one server-owned scene."""

from typing import Annotated, Literal

from pydantic import Field

from app.agents.contracts import ShotDescription, ShotPerformance
from app.domain.agent_tools import AgentToolContract

SCENE_SUBMISSION = "director-scene-submission/1"
PERFORMANCE_SUBMISSION = "director-performance-submission/1"
SCENE_INSTRUCTIONS = """
COMPLETE 的 result 只提交 shots 和 evidence_indices。每镜 shot_no 在本场从 1 连续递增。
场景由服务端固定为输入 scene，片段和每个镜头都省略 scene_id、scene_no、plan_loop_id 和 evidence。
evidence_indices 按 plan.evidence 的原顺序从 1 计数，选择至少 3 个不重复的有效整数序号，
包含本场剧本、视觉规范与生产能力依据。只使用本场原有台词、人物和资产。
收到 scene_correction 时依据指出的字段重新提交本场完整结果，保留正确内容和前场接续关系。
"""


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
