from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DocumentRecord:
    """The local source-of-truth entry for one document."""

    doc_id: str
    relative_path: str
    name: str
    content_hash: str
    size_bytes: int
    mtime_ns: int
    lifecycle: str
    version: int
    metadata: dict[str, Any]
    created_at: str
    updated_at: str
    last_seen_at: str | None
    deleted_at: str | None


@dataclass(frozen=True)
class ReconcileReport:
    """A deterministic summary of one filesystem reconciliation pass."""

    added: tuple[DocumentRecord, ...]
    modified: tuple[DocumentRecord, ...]
    unchanged: tuple[DocumentRecord, ...]
    missing: tuple[DocumentRecord, ...]

    @property
    def changed(self) -> tuple[DocumentRecord, ...]:
        return self.added + self.modified

    @property
    def total_seen(self) -> int:
        return len(self.added) + len(self.modified) + len(self.unchanged)
