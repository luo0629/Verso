"""Exact file receipts share the asset transaction and never store binary content."""

from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import DomainError
from app.persistence.models import AssetVersion, StoredFile


def require_file_content(file: StoredFile) -> None:
    if file.purged_at is not None:
        raise DomainError("MEDIA_PURGED", "该媒体文件已清理，仅保留历史记录", 410)


def require_version_content(db: Session, version_id: UUID) -> None:
    file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == version_id))
    if file is not None:
        require_file_content(file)


def record_asset_file(db: Session, settings: Settings, project_id: UUID, row: AssetVersion) -> None:
    media = row.metadata_json["media"]
    db.add(
        StoredFile(
            id=uuid4(),
            project_id=project_id,
            asset_version_id=row.id,
            storage_backend=row.metadata_json["storage_backend"],
            bucket=settings.s3_bucket if row.metadata_json["storage_backend"] == "S3" else None,
            object_key=row.object_key,
            checksum=row.checksum,
            byte_size=media["byte_size"],
            media_type=media["media_type"],
            original_name=media["original_name"],
            source_note=media["source_note"],
            rights_note=media["rights_note"],
            rights_confirmed=media["rights_confirmed"],
            created_by=row.created_by,
        )
    )
    db.flush()
