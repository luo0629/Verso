"""Resolve a shot's authorized exact designs for text and image conditioning."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from app.agents.contracts import ShotContent
from app.application.art_research_assets import (
    allowed_for_episode,
    directory_snapshot,
    usable_directory,
)
from app.application.dependencies import exact_version
from app.domain.art_generation import ArtDelivery, ArtDesignReuse
from app.domain.dependencies import DependencyInput
from app.domain.generation_prompts import fit_prompt_lines, format_asset_lines
from app.domain.short_drama_prompts import clean
from app.domain.versions import digest
from app.persistence.art_proposals import ArtApprovedVersion
from app.persistence.models import Script, StoredFile, Storyboard, VisualAsset

ASSET_PROMPT_LABELS = {
    "CHARACTER": "角色设定",
    "COSTUME": "角色设定",
    "SCENE": "场景设定",
    "LOCATION": "场景设定",
    "PROP": "道具设定",
    "STYLE": "风格设定",
}


def approved_designs(
    db: Session, delivery: ArtDelivery | ArtDesignReuse, script: Script
) -> list[dict]:
    """Freeze only approved textual designs from this production's selected option."""
    condition: ColumnElement[bool]
    if isinstance(delivery, ArtDesignReuse):
        ids = [
            item.approved_design_id for item in delivery.asset_baselines if item.approved_design_id
        ]
        condition = ArtApprovedVersion.id.in_(ids)
    else:
        condition = ArtApprovedVersion.proposal_version_id == delivery.version_id
    rows = db.execute(
        select(ArtApprovedVersion, VisualAsset)
        .join(VisualAsset, VisualAsset.id == ArtApprovedVersion.asset_id)
        .where(condition, VisualAsset.project_id == delivery.project_id)
        .order_by(VisualAsset.asset_type, VisualAsset.name, VisualAsset.id)
    )
    designs = []
    for version, asset in rows:
        if (
            version.content_sha256 != digest(version.content_json)
            or not usable_directory(asset)
            or not allowed_for_episode(asset, script.episode_id)
        ):
            continue
        approved = directory_snapshot(db, asset, script.episode_id)["approved_design"]
        if (
            not approved
            or not approved["matches_directory"]
            or approved["version_id"] != str(version.id)
        ):
            continue
        lines = format_asset_lines(asset.asset_type, version.content_json)
        details = fit_prompt_lines(
            [line for line in lines if not line.startswith("持有角色精确引用：")], 320
        )
        designs.append(
            {
                "kind": asset.asset_type,
                "name": asset.name,
                "details": details,
                "version_id": str(version.id),
                "scene_numbers": [
                    scene["scene_no"]
                    for scene in script.content_json["scenes"]
                    if asset.asset_type == "SCENE" and scene["title"] == asset.name
                ],
            }
        )
    return designs


def visible_designs(content: ShotContent, designs: list[dict]) -> list[dict]:
    """Explicit shot references win. Directory-only designs never imply an image ID."""
    characters = set(content.characters) - {
        detail.character for detail in content.character_details if detail.asset
    }
    return [
        design
        for design in designs
        if (design["kind"] == "CHARACTER" and design["name"] in characters)
        or (
            design["kind"] == "SCENE"
            and not content.scene_asset
            and not content.location_asset
            and content.scene_no in design["scene_numbers"]
        )
        or (
            design["kind"] == "PROP"
            and not content.props
            and design["name"] in content.visual_description
        )
        or design["kind"] == "STYLE"
    ]


def style_source(
    db: Session, project_id: UUID, board: Storyboard, visual: dict
) -> DependencyInput | None:
    style_id = visual.get("style_reference")
    if not style_id:
        return None
    version, asset = exact_version(db, project_id, UUID(style_id))
    if (
        asset.asset_type == "STYLE"
        and usable_directory(asset)
        and allowed_for_episode(asset, board.episode_id)
        and version.status in {"APPROVED", "LOCKED"}
        and not version.stale
    ):
        return DependencyInput(
            source_asset_version_id=version.id, dependency_type="STYLE_DEPENDENCY"
        )
    return None


def reference_prompt_blocks(
    db: Session,
    project_id: UUID,
    references: Sequence[DependencyInput],
    *,
    drawn: bool,
    designs: Sequence[dict] = (),
) -> list[str]:
    descriptions: dict[str, list[str]] = {}
    for source in references:
        version, asset = exact_version(db, project_id, source.source_asset_version_id)
        label = ASSET_PROMPT_LABELS.get(asset.asset_type)
        if label is None:
            continue
        snapshot = version.metadata_json.get("asset_snapshot")
        lines = format_asset_lines(asset.asset_type, snapshot) if isinstance(snapshot, dict) else []
        if not lines or not lines[0].startswith("名称："):
            lines.insert(0, f"名称：{asset.name}")
        descriptions.setdefault(label, []).append(
            "\n".join(
                clean(line, drawn=drawn)[:240]
                for line in lines
                if not line.startswith("持有角色精确引用：")
            )
        )

    for design in designs:
        label = ASSET_PROMPT_LABELS[design["kind"]]
        if design["kind"] == "STYLE" and label in descriptions:
            continue
        descriptions.setdefault(label, []).append(clean(design["details"], drawn=drawn))
    blocks = []
    for label in dict.fromkeys(ASSET_PROMPT_LABELS.values()):
        if items := descriptions.get(label):
            budget = (1200 - len(items) + 1) // len(items)
            blocks.append(
                f"【{label}】\n"
                + "\n".join(fit_prompt_lines(item.splitlines(), budget) for item in items)
            )
    return blocks


def choose_references(
    db: Session,
    project_id: UUID,
    board: Storyboard,
    content: ShotContent,
    sources: Sequence[DependencyInput],
    limit: int,
    frame: UUID | None = None,
    tail_video: UUID | None = None,
    correction: str | None = None,
    style_sample: UUID | None = None,
) -> list[DependencyInput]:
    """Prefer exact approved designs to recursive copies of previous drawings."""
    from app.application.art_concept_assets import approved_concept_reference

    if not limit:
        return []
    by_type: dict[str, list[DependencyInput]] = {}
    for item in sources:
        if item.dependency_type not in {"REFERENCE_DEPENDENCY", "STYLE_DEPENDENCY"}:
            continue
        version, asset = exact_version(db, project_id, item.source_asset_version_id)
        if not allowed_for_episode(asset, board.episode_id) or not usable_directory(asset):
            continue
        if version.stale or version.status not in {"APPROVED", "LOCKED"}:
            continue
        kind = asset.asset_type
        if item.dependency_type == "STYLE_DEPENDENCY":
            if kind != "STYLE":
                continue
            item = DependencyInput(
                source_asset_version_id=version.id, dependency_type="REFERENCE_DEPENDENCY"
            )
        snapshot = version.metadata_json.get("asset_snapshot") or {}
        profile = snapshot.get("character_profile") or {}
        standard = next(
            (
                row["source"]
                for row in profile.get("images", [])
                if row["id"] == profile.get("standard_image_id")
            ),
            None,
        )
        if kind == "SCENE":
            standard = (snapshot.get("scene_profile") or {}).get("reference")
        if standard:
            version, asset = exact_version(db, project_id, UUID(standard["asset_version_id"]))
            if (
                str(asset.id) != standard["asset_id"]
                or asset.asset_type not in {kind, "IMAGE", "SHOT_IMAGE"}
                or version.status not in {"APPROVED", "LOCKED"}
                or version.stale
                or not usable_directory(asset)
                or not allowed_for_episode(asset, board.episode_id)
            ):
                continue
            item = DependencyInput(
                source_asset_version_id=version.id, dependency_type="REFERENCE_DEPENDENCY"
            )
        file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == version.id))
        media = version.metadata_json.get("media", {})
        if (
            not file
            or file.project_id != project_id
            or file.checksum != version.checksum
            or file.object_key != version.object_key
            or file.media_type not in {"image/png", "image/jpeg"}
            or min(media.get("width", 0), media.get("height", 0)) < 300
        ):
            continue
        if not (
            file.rights_confirmed
            and version.metadata_json.get("media", {}).get("rights_confirmed")
            or approved_concept_reference(db, version)
        ):
            continue
        by_type.setdefault(kind, []).append(item)
    order = ["CHARACTER", "SCENE", "PROP", "COSTUME", "LOCATION"]
    if correction in {"SCENE", "PROP", "COSTUME"}:
        order.remove(correction)
        order.insert(0, correction)
    elif content.shot_size == "wide":
        order = ["SCENE", "LOCATION", "CHARACTER", "PROP", "COSTUME"]
    elif not content.characters and content.props:
        order = ["PROP", "SCENE", "LOCATION"]
    order.insert(0 if correction == "STORYBOARD_INTENT" else 1, "STYLE")
    chosen = [item for kind in order for item in by_type.get(kind, [])]
    if frame is not None:
        previous = DependencyInput(
            source_asset_version_id=frame,
            dependency_type="REFERENCE_DEPENDENCY",
            selectors=[f"motion-end:{tail_video}"] if tail_video else [],
        )
        if tail_video and not correction:
            chosen.insert(0, previous)
        elif not correction or correction in {"FLAT", "BORDER", "ASPECT", "PANELS"}:
            chosen.append(previous)
    if not by_type.get("STYLE") and style_sample and style_sample != frame:
        chosen.append(
            DependencyInput(
                source_asset_version_id=style_sample, dependency_type="REFERENCE_DEPENDENCY"
            )
        )
    unique: dict[UUID, DependencyInput] = {}
    for item in chosen:
        unique.setdefault(item.source_asset_version_id, item)
    return list(unique.values())[:limit]
