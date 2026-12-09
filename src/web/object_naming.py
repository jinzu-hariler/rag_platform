"""Readable immutable object names shared by knowledge and media publishers."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Callable


def segment(value: str, fallback: str = "文件") -> str:
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r'[\\/\x00-\x1f<>:"|?*]+', "_", value).strip(" .")
    return value[:80] or fallback


def publication_key(prefix: str, filename: str, document_id: str, version: str, *, collision: bool = False) -> str:
    original = Path(filename).name
    suffix = ".tar.gz" if original.casefold().endswith(".tar.gz") else Path(original).suffix
    name = segment(original[:-len(suffix)] if suffix else original) + suffix
    identity = hashlib.sha256(document_id.encode()).hexdigest()[:8]
    version_name = segment(version)
    title = segment(name[:-len(suffix)] if suffix else name)
    if collision:
        title += f"-{identity}"
    return f"{prefix.strip('/')}/{title}/{version_name}/{name}"


def allocate_key(client, bucket: str, prefix: str, filename: str, document_id: str,
                 version: str, version_id: str, digest: str, *,
                 reserve_key: Callable[[str], bool] | None = None) -> tuple[str, bool]:
    """Never overwrite an existing version or an externally owned object."""
    for collision in (False, True):
        key = publication_key(prefix, filename, document_id, version, collision=collision)
        try:
            head = client.head_object(bucket, key)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                if reserve_key is not None and not reserve_key(key):
                    continue
                return key, False
            raise
        meta = head.meta or {}
        if (meta.get("document_id") == document_id and meta.get("version_id") == version_id
                and meta.get("content_sha256") == digest):
            if reserve_key is not None and not reserve_key(key):
                continue
            return key, True
    raise ValueError("对象路径与另一份已登记资产冲突，已保留原对象")
