"""Give the shared Director the constraints of automatic short-drama production."""

from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.orm import Session

from app.application.gateway_text import execution_actor
from app.application.media_services import account_selection
from app.application.production_versions import find_binding
from app.application.short_drama_budget import root_for_workflow
from app.domain.agent_model import AgentMessage, AgentUserMessage
from app.domain.character_names import canonical_name
from app.domain.director_revision import DirectorIssue, DirectorWorkingStoryboard
from app.domain.generation_prompts import fit_prompt_lines
from app.domain.versions import SHORT_DRAMA_ART
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.models import WorkflowRun

PLAN_INSTRUCTIONS = (
    '短剧规划调用 investigate_production（path="capabilities"）时'
    "仅从 media_services 选取 provider 和 model。"
    "staging、rhythm 使用字符串数组，场景估时采用整数毫秒。"
)
DIRECTOR_INSTRUCTIONS = (
    "依据冻结 art_direction 衔接原场景、角色与道具。"
    "sound_effects 仅引用本次清单原名，台词保留原序并逐条分配到唯一镜头。"
)


def _director_media_services(db: Session, run: WorkflowRun) -> list[dict[str, str]]:
    actor = execution_actor(db, run)
    services = []
    for task_type in ("IMAGE", "VIDEO", "AUDIO"):
        selection = account_selection(db, actor, task_type)
        if selection is not None:
            services.append(
                {
                    "task_type": task_type,
                    "provider": selection.configuration["provider"],
                    "model": selection.configuration["model"],
                }
            )
    return services or [{"task_type": "IMAGE", "provider": "mock", "model": "mock"}]


def director_model_input(
    db: Session, run: WorkflowRun, prompt: str, data: dict
) -> tuple[str, list[AgentMessage]]:
    messages: list[AgentMessage] = [AgentUserMessage(data=data)]
    root = root_for_workflow(db, run.id)
    if root is None:
        return prompt, messages

    from app.application.short_drama_audio import available_sound_effects

    control = db.get(AgentRunLimit, run.id)
    assert control is not None
    binding = find_binding(db, control.project_id, SHORT_DRAMA_ART, root.id)
    direction = binding.snapshot_json if binding else {}
    lines = [f"{key}：{value}" for key, value in direction.get("fields", {}).items() if value]
    lines.extend(direction.get("art_guidance", {}).get("suggested_fields", {}).values())
    for item in direction.get("designs", []):
        names = "、".join(dict.fromkeys([item["name"], *item.get("aliases", [])]))
        lines.append(f"{item['kind']} {names}：{item['details']}")
        if item.get("changes"):
            lines.append(f"{names} 仅剧情明确发生后可变：{item['changes']}")
    effects = available_sound_effects(db, control.project_id, limit=50)
    messages.append(
        AgentUserMessage(
            data={
                "production": "SHORT_DRAMA",
                "media_services": cast(JsonValue, _director_media_services(db, run)),
                "art_direction": fit_prompt_lines(lines, 4000),
                "sound_effects": [asset.name for asset, _ in effects.values()],
            }
        )
    )
    instructions = (
        PLAN_INSTRUCTIONS if data.get("phase") == "PLANNING_ONLY" else DIRECTOR_INSTRUCTIONS
    )
    return prompt + instructions, messages


def short_drama_media_issues(
    db: Session, run: WorkflowRun, project_id: UUID, work: DirectorWorkingStoryboard
) -> list[DirectorIssue]:
    if root_for_workflow(db, run.id) is None:
        return []

    from app.application.short_drama_audio import available_sound_effects

    issues = []
    names = {
        canonical_name(cue)
        for scene in work.scenes
        for shot in scene.shots
        for cue in shot.sound_effects
    }
    if names:
        effects = available_sound_effects(db, project_id, names=names)
        for scene in work.scenes:
            for slot, shot in enumerate(scene.shots):
                if any(canonical_name(cue) not in effects for cue in shot.sound_effects):
                    issues.append(
                        DirectorIssue(
                            code="SHORT_DRAMA_SFX_REQUIRED",
                            scene_id=scene.scene_id,
                            slot=slot,
                            field="sound_effects",
                            message="须使用唯一的已授权项目音效名称，该镜头也可省略音效",
                        )
                    )
    return issues
