"""Bounded, immutable object writes; credentials never leave this adapter."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings
from app.core.errors import DomainError


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    media_type: str
    version_id: str | None = None


class _ObjectTooLarge(ValueError):
    pass


class _ObjectChecksumMismatch(ValueError):
    pass


def safe_key(key: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9/_.-]{0,510}", key) or any(
        part in {"", ".", ".."} for part in key.split("/")
    ):
        raise DomainError("INVALID_OBJECT_KEY", "对象引用无效", 422)
    return key


class ObjectStorage:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        if settings.object_storage_backend == "s3":
            self.client = boto3.client(
                "s3",
                endpoint_url=settings.s3_endpoint_url,
                region_name=settings.s3_region,
                aws_access_key_id=settings.s3_access_key.get_secret_value(),
                aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    connect_timeout=3,
                    read_timeout=10,
                    retries={"total_max_attempts": 1},
                    proxies={},
                ),
            )

    def path(self, key: str) -> Path:
        root = self.settings.asset_storage_path
        if root is None:
            raise DomainError("STORAGE_UNAVAILABLE", "尚未配置对象存储", 503)
        base = root.resolve()
        path = base / safe_key(key)
        if not path.resolve().is_relative_to(base):
            raise DomainError("INVALID_OBJECT_KEY", "对象引用无效", 422)
        return path

    def check(self) -> None:
        try:
            if self.client is not None:
                self.client.head_bucket(Bucket=self.settings.s3_bucket)
            else:
                root = self.settings.asset_storage_path
                if root is None or not root.is_dir():
                    raise OSError("Missing storage directory")
        except (OSError, BotoCoreError, ClientError):
            raise DomainError("STORAGE_UNAVAILABLE", "对象存储不可用", 503) from None

    def put(self, key: str, data: bytes, media_type: str) -> None:
        safe_key(key)
        try:
            if self.client is not None:
                self.client.put_object(
                    Bucket=self.settings.s3_bucket,
                    Key=key,
                    Body=data,
                    ContentType=media_type,
                    Metadata={"sha256": hashlib.sha256(data).hexdigest()},
                    IfNoneMatch="*",
                )
            else:
                path = self.path(key)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(data)
        except FileExistsError:
            raise DomainError("OBJECT_EXISTS", "对象已存在，不能覆盖历史文件", 409) from None
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] in {409, 412}:
                raise DomainError("OBJECT_EXISTS", "对象已存在，不能覆盖历史文件", 409) from None
            raise DomainError("STORAGE_UNAVAILABLE", "对象保存失败，请重试", 503) from None
        except (OSError, BotoCoreError):
            raise DomainError("STORAGE_UNAVAILABLE", "对象保存失败，请重试", 503) from None

    def read(self, key: str, max_bytes: int | None, checksum: str | None = None) -> bytes:
        try:
            return self._read(key, max_bytes, checksum)
        except (OSError, ValueError, BotoCoreError, ClientError):
            raise DomainError("OBJECT_UNAVAILABLE", "文件缺失或完整性校验失败", 409) from None

    def read_generated_media(self, key: str, max_bytes: int | None, checksum: str) -> bytes:
        """Read an immutable staging handle and keep the cause of read failures."""
        try:
            return self._read(key, max_bytes, checksum)
        except _ObjectTooLarge:
            raise DomainError("MEDIA_OUTPUT_INVALID", "生成的媒体文件超出允许大小", 422) from None
        except _ObjectChecksumMismatch:
            raise DomainError("MEDIA_FILE_CORRUPTED", "生成的媒体文件完整性校验失败", 422) from None
        except FileNotFoundError:
            raise DomainError("MEDIA_STORAGE_UNAVAILABLE", "暂存的媒体文件缺失", 422) from None
        except PermissionError:
            raise DomainError("MEDIA_STORAGE_UNAVAILABLE", "无法读取暂存的媒体文件", 422) from None
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
            if status == 404:
                raise DomainError("MEDIA_STORAGE_UNAVAILABLE", "暂存的媒体文件缺失", 422) from None
            if 400 <= status < 500 and status not in {408, 429}:
                raise DomainError(
                    "MEDIA_STORAGE_UNAVAILABLE", "无法读取暂存的媒体文件", 422
                ) from None
            raise DomainError("MEDIA_STORAGE_UNAVAILABLE", "暂存文件读取失败", 503) from None
        except (OSError, ValueError, BotoCoreError):
            raise DomainError("MEDIA_STORAGE_UNAVAILABLE", "暂存文件读取失败", 503) from None

    def _read(self, key: str, max_bytes: int | None, checksum: str | None) -> bytes:
        safe_key(key)
        if self.client is not None:
            response = self.client.get_object(Bucket=self.settings.s3_bucket, Key=key)
            with response["Body"] as stream:
                if max_bytes is not None and response["ContentLength"] > max_bytes:
                    raise _ObjectTooLarge
                data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        else:
            with self.path(key).open("rb") as stream:
                data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise _ObjectTooLarge
        if checksum is not None and hashlib.sha256(data).hexdigest() != checksum:
            raise _ObjectChecksumMismatch
        return data

    def stat(self, key: str) -> ObjectInfo:
        safe_key(key)
        try:
            if self.client is not None:
                result = self.client.head_object(Bucket=self.settings.s3_bucket, Key=key)
                return ObjectInfo(
                    result["ContentLength"], result["ContentType"], result.get("VersionId")
                )
            return ObjectInfo(self.path(key).stat().st_size, "application/octet-stream")
        except (OSError, BotoCoreError, ClientError):
            raise DomainError("OBJECT_UNAVAILABLE", "文件不存在或暂不可读", 409) from None

    def read_range(self, key: str, start: int, stop: int, total: int) -> bytes:
        """Read an exact half-open interval from the registered local file or bucket."""
        safe_key(key)
        if not 0 <= start < stop <= total:
            raise ValueError("Invalid storage interval")
        try:
            if self.client is not None:
                result = self.client.get_object(
                    Bucket=self.settings.s3_bucket, Key=key, Range=f"bytes={start}-{stop - 1}"
                )
                with result["Body"] as stream:
                    if result["ContentRange"] != f"bytes {start}-{stop - 1}/{total}":
                        raise ValueError("Invalid object range")
                    data = stream.read(stop - start + 1)
            else:
                with self.path(key).open("rb") as stream:
                    if stream.seek(0, 2) != total:
                        raise ValueError("Object size changed")
                    stream.seek(start)
                    data = stream.read(stop - start)
            if len(data) != stop - start:
                raise ValueError("Incomplete object range")
            return data
        except (OSError, ValueError, KeyError, BotoCoreError, ClientError):
            raise DomainError("OBJECT_UNAVAILABLE", "成片片段无法读取", 409) from None

    def verify(self, key: str, byte_size: int, checksum: str, max_bytes: int | None) -> None:
        """Verify large private outputs in bounded chunks without retaining their bytes."""
        safe_key(key)
        if byte_size <= 0 or (max_bytes is not None and byte_size > max_bytes):
            raise DomainError("OBJECT_UNAVAILABLE", "文件大小超出允许范围", 409)
        try:
            if self.client is not None:
                response = self.client.get_object(Bucket=self.settings.s3_bucket, Key=key)
                stream = response["Body"]
            else:
                stream = self.path(key).open("rb")
            total, digest = 0, hashlib.sha256()
            with stream:
                while chunk := stream.read(min(1024 * 1024, byte_size + 1 - total)):
                    total += len(chunk)
                    digest.update(chunk)
                    if total > byte_size:
                        raise ValueError("Object too large")
            if total != byte_size or digest.hexdigest() != checksum:
                raise ValueError("Object integrity mismatch")
        except (OSError, ValueError, BotoCoreError, ClientError):
            raise DomainError("OBJECT_UNAVAILABLE", "文件缺失或完整性校验失败", 409) from None

    def purge(self, key: str) -> bool:
        """Remove the exact object, including historical versions and delete markers."""
        safe_key(key)
        try:
            if self.client is None:
                path = self.path(key)
                for part in (path, *list(path.parents)[: key.count("/")]):
                    if part.is_symlink() or part.is_junction():
                        raise DomainError("STORAGE_UNAVAILABLE", "对象路径无效", 409)
                if not path.exists():
                    return False
                path.unlink(missing_ok=True)
                return True

            bucket = self.settings.s3_bucket
            markers: dict[str, str] = {}
            versions: list[str | None] = []
            # Collect before deleting: the next page may depend on the last version ID.
            while True:
                page = self.client.list_object_versions(Bucket=bucket, Prefix=key, **markers)
                past_key = False
                for group in ("Versions", "DeleteMarkers"):
                    for entry in page.get(group, []):
                        if entry["Key"] == key:
                            versions.append(entry.get("VersionId"))
                        elif entry["Key"] > key:
                            past_key = True
                if past_key or not page.get("IsTruncated"):
                    break
                next_key = page.get("NextKeyMarker")
                if not next_key:
                    raise OSError("Missing object version cursor")
                if next_key > key:
                    break
                cursor = {"KeyMarker": next_key}
                if page.get("NextVersionIdMarker"):
                    cursor["VersionIdMarker"] = page["NextVersionIdMarker"]
                if cursor == markers:
                    raise OSError("Repeated object version cursor")
                markers = cursor
            for version in versions:
                if version is None:
                    self.client.delete_object(Bucket=bucket, Key=key)
                else:
                    # A literal "null" may predate bucket versioning; address it explicitly.
                    self.client.delete_object(Bucket=bucket, Key=key, VersionId=version)
            return bool(versions)
        except (OSError, BotoCoreError, ClientError):
            raise DomainError("STORAGE_UNAVAILABLE", "对象清理失败，请重试", 503) from None

    def delete(self, key: str) -> None:
        safe_key(key)
        try:
            if self.client is not None:
                self.client.delete_object(Bucket=self.settings.s3_bucket, Key=key)
            else:
                self.path(key).unlink(missing_ok=True)
        except (OSError, BotoCoreError, ClientError):
            raise DomainError("STORAGE_UNAVAILABLE", "对象清理失败，请重试", 503) from None


def initialize(settings: Settings) -> None:
    store = ObjectStorage(settings)
    if store.client is None:
        if settings.asset_storage_path is None:
            raise DomainError("STORAGE_UNAVAILABLE", "尚未配置对象存储", 503)
        settings.asset_storage_path.mkdir(parents=True, exist_ok=True)
    else:
        try:
            store.client.head_bucket(Bucket=settings.s3_bucket)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise DomainError("STORAGE_UNAVAILABLE", "对象存储初始化失败", 503) from None
            options = {}
            if settings.s3_region != "us-east-1":
                options["CreateBucketConfiguration"] = {"LocationConstraint": settings.s3_region}
            store.client.create_bucket(Bucket=settings.s3_bucket, **options)
        # Each physical cleanup target must have an immutable identity, including
        # when an administrator replaces the current object outside application locks.
        store.client.put_bucket_versioning(
            Bucket=settings.s3_bucket, VersioningConfiguration={"Status": "Enabled"}
        )
    store.check()


if __name__ == "__main__":
    from app.core.config import get_settings

    initialize(get_settings())
