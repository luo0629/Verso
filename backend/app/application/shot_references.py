"""Resolve a shot's authorized exact designs for text and image conditioning."""

from collections.abc import Sequence
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.contracts import ShotContent
from app.application.art_research_assets import (
    allowed_for_episode,
    directory_snapshot,
    usable_directory,
)
from app.application.dependencies import exact_version
from app.domain.art_generation import ArtDelivery, ArtDesignReuse
from app.domain.art_proposals import ArtProposal, ExistingAssetTarget
from app.domain.character_names import canonical_name
from app.domain.dependencies import DependencyInput
from app.domain.generation_prompts import fit_prompt_lines, format_asset_lines
from app.domain.short_drama_prompts import clean, opening_state
from app.domain.versions import digest
from app.persistence.art_proposals import ArtApprovedVersion, ArtProposalVersion
from app.persistence.models import Script, StoredFile, Storyboard, VisualAsset

ASSET_PROMPT_LABELS = {
    "CHARACTER": "角色设定",
    "COSTUME": "角色设定",
    "SCENE": "场景设定",
    "LOCATION": "场景设定",
    "PROP": "道具设定",
    "STYLE": "风格设定",
}


def drawing_lines(kind: str, snapshot: dict) -> list[str]:
    """Keep the baseline look. The director supplies the current state, not all future options."""
    profile = snapshot.get("character_profile") or {}
    if kind == "CHARACTER" and profile:
        outfits = profile.get("outfits", [])
        default = profile.get("default_outfit_id")
        chosen = [item for item in outfits if item["id"] == default] if default else outfits[:1]
        snapshot = {
            **snapshot,
            "character_profile": {
                **profile,
                "variable_features": [],
                "expressions": [],
                "outfits": chosen,
            },
        }
    return [
        line
        for line in format_asset_lines(kind, snapshot)
        if not line.startswith(("持有角色精确引用：", "剧情状态："))
    ]


def approved_designs(
    db: Session, delivery: ArtDelivery | ArtDesignReuse, script: Script
) -> list[dict]:
    """Capture the selected option, including approved inputs it reused without rewriting."""
    baselines: dict[UUID, UUID | None] = {}
    approved_ids: dict[UUID, UUID] = {}
    if isinstance(delivery, ArtDesignReuse):
        for baseline in delivery.asset_baselines:
            baselines[baseline.asset_id] = baseline.asset_version_id
            if baseline.approved_design_id:
                approved_ids[baseline.asset_id] = baseline.approved_design_id
    else:
        proposal = db.get(ArtProposalVersion, delivery.version_id)
        if proposal:
            option = next(
                item
                for item in ArtProposal.model_validate(proposal.proposal_json).options
                if item.option_id == delivery.option_id
            )
            for design in option.designs:
                target = getattr(design, "target", None)
                if isinstance(target, ExistingAssetTarget):
                    baselines[target.asset_id] = target.current_version_id
        for approved in db.scalars(
            select(ArtApprovedVersion).where(
                ArtApprovedVersion.proposal_version_id == delivery.version_id
            )
        ):
            if approved.asset_id:
                approved_ids[approved.asset_id] = approved.id
    bindings = script.content_json.get("character_assets", [])
    for row in bindings:
        ref = row["asset"]
        baselines[UUID(ref["asset_id"])] = UUID(ref["asset_version_id"])
    assets = db.scalars(
        select(VisualAsset)
        .where(
            VisualAsset.id.in_(set(baselines) | set(approved_ids)),
            VisualAsset.project_id == delivery.project_id,
        )
        .order_by(VisualAsset.asset_type, VisualAsset.name, VisualAsset.id)
    )
    designs = []
    for asset in assets:
        if not usable_directory(asset) or not allowed_for_episode(asset, script.episode_id):
            continue
        snapshot = directory_snapshot(db, asset, script.episode_id)
        latest = snapshot["approved_design"]
        candidates = []
        if (
            latest
            and latest["matches_directory"]
            and (not baselines.get(asset.id) or baselines[asset.id] == asset.current_version_id)
            and (
                asset.id not in approved_ids or str(approved_ids[asset.id]) == latest["version_id"]
            )
        ):
            record = db.get(ArtApprovedVersion, UUID(latest["version_id"]))
            if not record or record.content_sha256 != digest(record.content_json):
                continue
            content = record.content_json
            version_id = latest["version_id"]
            candidates = [
                row["source"]
                for row in snapshot["image_candidates"]
                if row.get("is_standard") or row["kind"] in {"SCENE_REFERENCE", "SELECTED_VERSION"}
            ]
        elif asset.id in approved_ids:
            # A changed baseline must not silently turn into the current directory contents.
            continue
        elif baseline_id := baselines.get(asset.id):
            version, parent = exact_version(db, delivery.project_id, baseline_id)
            if (
                parent.id != asset.id
                or version.stale
                or version.status not in {"APPROVED", "LOCKED"}
            ):
                continue
            content = version.metadata_json.get("asset_snapshot") or {"name": asset.name}
            version_id = str(version.id)
            profile = content.get("character_profile") or {}
            candidates = [
                img["source"]
                for img in profile.get("images", [])
                if img["id"] == profile.get("standard_image_id")
            ]
            if scene_image := (content.get("scene_profile") or {}).get("reference"):
                candidates.append(scene_image)
            candidates.append({"asset_id": str(asset.id), "asset_version_id": version_id})
        else:
            continue
        aliases = [
            row["character"] for row in bindings if row["asset"]["asset_id"] == str(asset.id)
        ]
        # Some role titles store a script name as an entire fixed feature. Avoid partial matches.
        features = (content.get("character_profile") or {}).get("fixed_features", [])
        aliases.extend(
            name for name in script.content_json.get("characters", []) if name in features
        )
        designs.append(
            {
                "kind": asset.asset_type,
                "name": asset.name,
                "asset_id": str(asset.id),
                "aliases": list(dict.fromkeys(aliases)),
                "image_candidates": candidates,
                "details": fit_prompt_lines(drawing_lines(asset.asset_type, content), 480)
                or asset.name,
                "changes": fit_prompt_lines(
                    (content.get("character_profile") or {}).get("variable_features", []), 240
                ),
                "version_id": version_id,
                "scene_numbers": [
                    scene["scene_no"]
                    for scene in script.content_json["scenes"]
                    if asset.asset_type == "SCENE" and scene["title"] == asset.name
                ],
            }
        )
    for name in script.content_json.get("characters", []):
        if any(
            item["kind"] == "CHARACTER"
            and any(
                canonical_name(alias) == canonical_name(name)
                for alias in [item["name"], *item["aliases"]]
            )
            for item in designs
        ):
            continue
        # Script-only roles have stable identities within the approved script.
        designs.append(
            {
                "kind": "CHARACTER",
                "name": name,
                "details": f"角色：{name}",
                "role_id": str(uuid5(script.id, "cast:" + name)),
                "aliases": [],
            }
        )
    return designs


def visible_designs(content: ShotContent, designs: list[dict]) -> list[dict]:
    """An exact cast binding wins. Never guess between similarly named characters."""
    cast = [item for item in designs if item["kind"] == "CHARACTER"]
    explicit = {
        detail.character: detail.asset for detail in content.character_details if detail.asset
    }
    visible = []
    for name in content.characters:
        if ref := explicit.get(name):
            matches = [item for item in cast if item.get("asset_id") == ref.asset_id]
            if not matches and designs:
                matches = [
                    {
                        "kind": "CHARACTER",
                        "name": name,
                        "details": name,
                        "asset_id": ref.asset_id,
                        "version_id": ref.asset_version_id,
                        "image_candidates": [ref.model_dump(mode="json")],
                    }
                ]
        else:
            matches = [
                item
                for item in cast
                if any(
                    canonical_name(alias) == canonical_name(name)
                    for alias in [item["name"], *item.get("aliases", [])]
                )
            ]
        if len(matches) == 1:
            visible.append({**matches[0], "character": name})
    opening = opening_state(content, {}, drawn=False)
    explicit_props = {ref.asset_id for ref in content.props}
    for item in designs:
        if item["kind"] == "SCENE":
            if (
                content.scene_asset
                or content.location_asset
                or content.scene_no not in item["scene_numbers"]
            ):
                continue
        elif item["kind"] == "PROP":
            if item.get("asset_id") in explicit_props or item["name"] not in opening:
                continue
        elif item["kind"] != "STYLE":
            continue
        visible.append(item)
    return visible


def approved_image(db: Session, project_id: UUID, board: Storyboard, version_id: UUID) -> bool:
    from app.application.art_concept_assets import approved_concept_reference

    version, asset = exact_version(db, project_id, version_id)
    file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == version.id))
    media = version.metadata_json.get("media", {})
    return bool(
        usable_directory(asset)
        and allowed_for_episode(asset, board.episode_id)
        and not version.stale
        and version.status in {"APPROVED", "LOCKED"}
        and file
        and file.project_id == project_id
        and file.checksum == version.checksum
        and file.object_key == version.object_key
        and file.media_type in {"image/png", "image/jpeg"}
        and min(media.get("width", 0), media.get("height", 0)) >= 300
        and 2 * media["height"] <= 5 * media["width"]
        and 2 * media["width"] <= 5 * media["height"]
        and (
            file.rights_confirmed
            and media.get("rights_confirmed") is True
            or approved_concept_reference(db, version)
        )
    )


def design_image(db: Session, project_id: UUID, board: Storyboard, design: dict) -> UUID | None:
    for ref in design.get("image_candidates", []):
        version, asset = exact_version(db, project_id, UUID(ref["asset_version_id"]))
        if (
            str(asset.id) == ref["asset_id"]
            and asset.asset_type in {design["kind"], "IMAGE", "SHOT_IMAGE"}
            and approved_image(db, project_id, board, version.id)
        ):
            return version.id
    return None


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
                fit_prompt_lines([clean(line, drawn=drawn)], 240)
                for line in lines
                if not line.startswith("持有角色精确引用：")
            )
        )

    for design in designs:
        label = ASSET_PROMPT_LABELS[design["kind"]]
        if design["kind"] == "STYLE" and label in descriptions:
            continue
        details = clean(design["details"], drawn=drawn)
        if design.get("character") and design["character"] != design["name"]:
            details = f"{design['character']}（{design['name']}）：{details}"
        descriptions.setdefault(label, []).append(details)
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
    design_images: Sequence[tuple[str, UUID]] = (),
) -> list[DependencyInput]:
    """Prefer exact approved designs to recursive copies of previous drawings."""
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
        if approved_image(db, project_id, board, version.id):
            by_type.setdefault(kind, []).append(item)
    for kind, image_id in design_images:
        by_type.setdefault(kind, []).append(
            DependencyInput(
                source_asset_version_id=image_id, dependency_type="REFERENCE_DEPENDENCY"
            )
        )
    order = ["CHARACTER", "SCENE", "LOCATION", "PROP", "COSTUME", "STYLE"]
    if correction in {"SCENE", "PROP", "COSTUME", "STORYBOARD_INTENT"}:
        priority = "STYLE" if correction == "STORYBOARD_INTENT" else correction
        order.remove(priority)
        order.insert(0, priority)
    elif not content.characters and content.props:
        order = ["PROP", "SCENE", "LOCATION", "STYLE"]
    chosen = [item for kind in order for item in by_type.get(kind, [])]
    if frame is not None:
        previous = DependencyInput(
            source_asset_version_id=frame,
            dependency_type="REFERENCE_DEPENDENCY",
            selectors=[f"motion-end:{tail_video}"] if tail_video else [],
        )
        if not correction or correction in {
            "FLAT",
            "BORDER",
            "ASPECT",
            "PANELS",
            "ADJACENT_CONTINUITY",
        }:
            # A style sample never takes precedence over the actual end pose.
            tail_first = tail_video and (limit == 1 or by_type.keys() <= {"STYLE"})
            chosen.insert(0 if tail_first else 1, previous)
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
