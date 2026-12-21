"""Where downloaded files are stored.

A file is already stored only when its object exists and its size is greater than 0.
Missing and zero-byte objects are fetched again. Empty uploads are refused so a
failed or truncated save cannot be skipped on the next run.
"""

from __future__ import annotations

import os
import shutil
from io import BytesIO
from pathlib import Path
from typing import Protocol


_CONTENT_TYPES = {
    ".zip": "application/zip",
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
}


def content_type_for(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def remember_size(present: set[str], key: str, size: int | None) -> None:
    """Track keys that should be skipped. Zero and missing sizes are not stored."""
    if size is not None and size > 0:
        present.add(key)
    else:
        present.discard(key)


def place_file(source: Path, dest: Path) -> None:
    """Put a local copy of source at dest, preferring a hard link."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    try:
        os.link(source, dest)
    except OSError:
        shutil.copy2(source, dest)


class ArtifactStore(Protocol):
    def exists(self, dest: Path) -> bool:
        """True when dest is stored and its size is greater than 0."""

    def size(self, dest: Path) -> int:
        """Stored size of dest, or 0 when missing."""

    def put(self, dest: Path, src: Path) -> None:
        """Store a complete non-empty file at dest."""

    def copy(self, source: Path, dest: Path) -> None:
        """Copy an already stored file to another destination."""

    def exists_key(self, key: str) -> bool:
        """True when key is stored and its size is greater than 0."""

    def copy_key(self, src_key: str, dest: Path) -> None:
        """Copy a stored object key to dest."""

    def get_bytes(self, key: str) -> bytes | None:
        """Return object bytes, or None when the object is missing."""

    def put_bytes(self, key: str, data: bytes) -> None:
        """Store a non-empty object."""

    def location(self, dest: Path) -> str:
        """Human-readable place where dest is stored."""


class LocalStore:
    """Store files on the local filesystem. This is the manual CLI backend."""

    def exists(self, dest: Path) -> bool:
        try:
            return dest.is_file() and dest.stat().st_size > 0
        except OSError:
            return False

    def size(self, dest: Path) -> int:
        try:
            return dest.stat().st_size if dest.is_file() else 0
        except OSError:
            return 0

    def put(self, dest: Path, src: Path) -> None:
        size = src.stat().st_size
        if size <= 0:
            raise ValueError(f"refusing empty upload for {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dest)
        except OSError:
            shutil.copy2(src, dest)

    def copy(self, source: Path, dest: Path) -> None:
        if not self.exists(source):
            raise FileNotFoundError(source)
        place_file(source, dest)

    def exists_key(self, key: str) -> bool:
        return self.exists(Path(key))

    def copy_key(self, src_key: str, dest: Path) -> None:
        self.copy(Path(src_key), dest)

    def get_bytes(self, key: str) -> bytes | None:
        path = Path(key)
        try:
            if not path.is_file():
                return None
            return path.read_bytes()
        except OSError:
            return None

    def put_bytes(self, key: str, data: bytes) -> None:
        if not data:
            raise ValueError(f"refusing empty upload for {key}")
        path = Path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def location(self, dest: Path) -> str:
        return str(dest)


class MinioStore:
    """Store files in one bucket under a site prefix such as srivarsha/."""

    def __init__(self, client: object, bucket: str, prefix: str, root: Path) -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._root = root.resolve()
        self._sizes: dict[str, int] = {}

    def key_for(self, dest: Path) -> str:
        relative = dest.resolve().relative_to(self._root).as_posix()
        return f"{self._prefix}/{relative}"

    def _ignored_object(self, name: str) -> bool:
        if name == f"{self._prefix}/index.json":
            return True
        return name.startswith(f"{self._prefix}/logs/")

    def load(self) -> int:
        """Remember every object under the site prefix whose size is greater than 0."""
        count = 0
        for obj in self._client.list_objects(  # type: ignore[attr-defined]
            self._bucket,
            prefix=f"{self._prefix}/",
            recursive=True,
        ):
            name = getattr(obj, "object_name", None)
            if not name or getattr(obj, "is_dir", False) or self._ignored_object(name):
                continue
            size = getattr(obj, "size", None)
            before = name in self._sizes
            if size is not None and size > 0:
                self._sizes[name] = size
            else:
                self._sizes.pop(name, None)
            if name in self._sizes and not before:
                count += 1
        return count

    def exists(self, dest: Path) -> bool:
        return self.exists_key(self.key_for(dest))

    def size(self, dest: Path) -> int:
        return self._sizes.get(self.key_for(dest), 0)

    def exists_key(self, key: str) -> bool:
        return self._sizes.get(key, 0) > 0

    def put(self, dest: Path, src: Path) -> None:
        size = src.stat().st_size
        key = self.key_for(dest)
        if size <= 0:
            raise ValueError(f"refusing empty upload for {key}")
        self._client.fput_object(  # type: ignore[attr-defined]
            self._bucket,
            key,
            str(src),
            content_type=content_type_for(dest),
        )
        self._sizes[key] = size

    def copy(self, source: Path, dest: Path) -> None:
        self.copy_key(self.key_for(source), dest)

    def copy_key(self, src_key: str, dest: Path) -> None:
        dst_key = self.key_for(dest)
        src_size = self._sizes.get(src_key, 0)
        if src_size <= 0:
            raise FileNotFoundError(src_key)
        from minio.commonconfig import CopySource

        self._client.copy_object(  # type: ignore[attr-defined]
            self._bucket,
            dst_key,
            CopySource(self._bucket, src_key),
        )
        self._sizes[dst_key] = src_size

    def get_bytes(self, key: str) -> bytes | None:
        try:
            response = self._client.get_object(self._bucket, key)  # type: ignore[attr-defined]
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
                return None
            raise
        try:
            return response.read()
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
            release = getattr(response, "release_conn", None)
            if callable(release):
                release()

    def put_bytes(self, key: str, data: bytes) -> None:
        if not data:
            raise ValueError(f"refusing empty upload for {key}")
        self._client.put_object(  # type: ignore[attr-defined]
            self._bucket,
            key,
            BytesIO(data),
            len(data),
            content_type=content_type_for(Path(key)),
        )

    def location(self, dest: Path) -> str:
        return self.key_for(dest)
