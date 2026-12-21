"""Remember downloaded files by source identity, not by folder name.

Each site keeps one JSON index. A later run can skip or copy a file when the
category, product, or machine name changed but the source identity is the same.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlparse

LOG = logging.getLogger("scrap.index")

INDEX_VERSION = 1


class IndexStore(Protocol):
    def get_bytes(self, key: str) -> bytes | None:
        """Return object bytes, or None when the object is missing."""

    def put_bytes(self, key: str, data: bytes) -> None:
        """Store a non-empty object."""


def machine_identity(product_id: int, machine_key: str, source_filename: str) -> str:
    return f"machine:{product_id}:{machine_key}:{source_filename}"


def preview_identity(product_id: int, photo_filename: str) -> str:
    return f"preview:{product_id}:{photo_filename}"


def pdf_identity(category_id: int) -> str:
    return f"pdf:{category_id}"


def raw_source_filename(machine_file: dict) -> str:
    """Return the source filename before sanitizing."""
    original = machine_file.get("original_name")
    if original:
        return str(original).strip()
    variant_path = machine_file.get("variantPath")
    if variant_path:
        return str(variant_path).strip()
    file_url = machine_file.get("fileUrl") or ""
    path_name = unquote(Path(urlparse(str(file_url)).path).name)
    if path_name:
        return path_name
    file_path = machine_file.get("file_path")
    if file_path:
        return Path(str(file_path)).name
    return "file.bin"


def machine_key_for(machine_file: dict, *, uat: bool) -> str:
    if uat:
        variant_path = (machine_file.get("variantPath") or machine_file.get("file_path") or "").strip()
        return variant_path or "variant"
    machine_id = machine_file.get("machineId", "unknown")
    return str(machine_id)


def photo_filename_from_url(photo_url: str) -> str:
    name = unquote(Path(urlparse(photo_url).path).name).strip()
    return name or "preview.jpg"


def minio_index_key(site: str) -> str:
    return f"{site.strip('/')}/index.json"


def local_index_key(out_dir: Path) -> str:
    return str((out_dir / "index.json").resolve())


class DownloadIndex:
    """In-memory map of source identity to the stored object."""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, object]] = {}
        self._lock = threading.Lock()

    def lookup(self, identity: str) -> dict[str, object] | None:
        if not identity:
            return None
        with self._lock:
            entry = self._entries.get(identity)
            return dict(entry) if entry is not None else None

    def record(self, identity: str, *, key: str, size: int, url: str) -> None:
        if not identity or not key or size <= 0:
            return
        with self._lock:
            self._entries[identity] = {"key": key, "size": size, "url": url}

    def dumps(self) -> bytes:
        with self._lock:
            payload = {"version": INDEX_VERSION, "entries": dict(self._entries)}
        return json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")

    def loads(self, raw: bytes) -> None:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            LOG.warning("Ignoring unreadable download index")
            return
        if not isinstance(payload, dict):
            LOG.warning("Ignoring download index with unexpected shape")
            return
        entries = payload.get("entries")
        if not isinstance(entries, dict):
            LOG.warning("Ignoring download index without entries")
            return
        loaded: dict[str, dict[str, object]] = {}
        for identity, entry in entries.items():
            if not isinstance(identity, str) or not isinstance(entry, dict):
                continue
            key = entry.get("key")
            size = entry.get("size")
            url = entry.get("url") or ""
            if not isinstance(key, str) or not key:
                continue
            if not isinstance(size, int) or size <= 0:
                continue
            loaded[identity] = {"key": key, "size": size, "url": str(url)}
        with self._lock:
            self._entries = loaded

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def load_index(store: IndexStore, key: str) -> DownloadIndex:
    index = DownloadIndex()
    raw = store.get_bytes(key)
    if raw:
        index.loads(raw)
    return index


def save_index(store: IndexStore, key: str, index: DownloadIndex) -> None:
    store.put_bytes(key, index.dumps())
