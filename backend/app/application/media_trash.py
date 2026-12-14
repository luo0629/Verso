"""Only filter discovery surfaces. Existing receipts keep their exact asset references."""

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.errors import DomainError
from app.persistence.models import AssetVersion, MediaTrash


def visible_asset(column):
    return column.not_in(select(MediaTrash.asset_id).where(MediaTrash.asset_id.is_not(None)))


def visible_version(column):
    hidden = (
        select(AssetVersion.id)
        .where(
            or_(
                ~visible_asset(AssetVersion.asset_id),
                AssetVersion.id.in_(
                    select(MediaTrash.version_id).where(MediaTrash.version_id.is_not(None))
                ),
            )
        )
        .correlate(None)
    )
    return or_(column.is_(None), column.not_in(hidden))


def require_in_catalogue(db: Session, asset_id: UUID, version_id: UUID | None = None) -> None:
    query = MediaTrash.asset_id == asset_id
    if version_id is not None:
        query = or_(query, MediaTrash.version_id == version_id)
    if db.scalar(select(MediaTrash.id).where(query)):
        raise DomainError("MEDIA_IN_TRASH", "请先从回收站恢复这项素材", 409)
