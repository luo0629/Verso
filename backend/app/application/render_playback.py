"""Authenticate individual MP4 blocks without buffering the whole movie in a web process."""

import re
from collections.abc import Iterator
from hashlib import sha256
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.production_versions import bind, find_binding
from app.core.errors import DomainError
from app.domain.versions import RENDER_PLAYBACK
from app.persistence.models import StoredFile
from app.storage.objects import ObjectStorage

BLOCK = 1024 * 1024


def playback_index(movie: bytes) -> list[str]:
    data = memoryview(movie)
    return [sha256(data[i : i + BLOCK]).hexdigest() for i in range(0, len(data), BLOCK)]


def save_index(
    db: Session, project_id: UUID, file_id: UUID, checksum: str, blocks: list[str]
) -> None:
    bind(db, project_id, RENDER_PLAYBACK, file_id, {"checksum": checksum, "blocks": blocks})


def load_index(db: Session, file: StoredFile, store: ObjectStorage) -> list[str]:
    record = find_binding(db, file.project_id, RENDER_PLAYBACK, file.id)
    if record is None:
        # Historical movies have only a whole-file checksum. Derive the index once,
        # without changing their receipts or trusting unverified storage metadata.
        digest = sha256()
        blocks = []
        batch_size = BLOCK * 8
        for start in range(0, file.byte_size, batch_size):
            data = store.read_range(
                file.object_key, start, min(start + batch_size, file.byte_size), file.byte_size
            )
            digest.update(data)
            blocks.extend(playback_index(data))
        if digest.hexdigest() != file.checksum:
            raise DomainError("OBJECT_UNAVAILABLE", "历史成片完整性校验失败", 409)
        try:
            with db.begin_nested():
                save_index(db, file.project_id, file.id, file.checksum, blocks)
            return blocks
        except IntegrityError:
            record = find_binding(db, file.project_id, RENDER_PLAYBACK, file.id)
            if record is None:
                raise
    index = record.snapshot_json
    if (
        index["checksum"] != file.checksum
        or len(index["blocks"]) != (file.byte_size + BLOCK - 1) // BLOCK
    ):
        raise DomainError("RENDER_HISTORY_INVALID", "成片索引与版本不一致", 409)
    return index["blocks"]


def interval(header: str | None, size: int) -> tuple[int, int] | None:
    if header is None:
        return 0, size
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip(), re.I)
    if not match or not any(match.groups()):
        return None
    left, right = match.groups()
    if not left:
        length = int(right)
        return (max(0, size - length), size) if length else None
    start = int(left)
    stop = min(size, int(right) + 1) if right else size
    return (start, stop) if start < stop else None


def verified_parts(
    store: ObjectStorage, key: str, size: int, blocks: list[str], start: int, stop: int
) -> Iterator[bytes]:
    for offset in range(start // BLOCK * BLOCK, stop, BLOCK):
        data = store.read_range(key, offset, min(size, offset + BLOCK), size)
        if sha256(data).hexdigest() != blocks[offset // BLOCK]:
            raise DomainError("OBJECT_UNAVAILABLE", "成片片段校验失败", 409)
        yield data[max(0, start - offset) : stop - offset]
