from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .database import Database, DatabaseConnection
from .assets import AssetStore
from .runtime import default_database
from .models import DocumentRecord, ReconcileReport


SUPPORTED_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})
_WRITE_LOCK = threading.RLock()


class DocumentNotFoundError(KeyError):
    pass


class InvalidDocumentPath(ValueError):
    pass


class ConcurrentModificationError(RuntimeError):
    """The stored document and version disagree."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stable_doc_id(relative_path: str) -> str:
    """Return an Ark-compatible id that remains stable for the same path."""

    normalized = relative_path.replace("\\", "/").strip("/")
    if not normalized:
        raise InvalidDocumentPath("document path cannot be empty")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return "doc_" + digest[:32]


class LocalDocumentCatalog:
    """Database-backed documents. ``root`` only scopes explicit file imports."""

    def __init__(
        self,
        root: str | Path,
        db_path: str | Path | None = None,
        *,
        extensions: Iterable[str] = SUPPORTED_EXTENSIONS,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.extensions = frozenset(
            "." + str(ext).lstrip(".").lower() for ext in extensions
        )
        if not self.extensions:
            raise ValueError("at least one document extension is required")
        location = db_path or os.environ.get("RAG_DATABASE_URL") or default_database()
        self.database = Database(location)
        self.db_path = self.database.location
        self._initialize()
        self.assets = AssetStore(self.database)

    def _connect(self) -> DatabaseConnection:
        return self.database.connect()

    def _initialize(self) -> None:
        with _WRITE_LOCK, self._connect() as connection:
            if connection.dialect == "sqlite":
                connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    relative_path TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size_bytes BIGINT NOT NULL,
                    mtime_ns BIGINT NOT NULL,
                    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('active', 'missing', 'deleted')),
                    version INTEGER NOT NULL CHECK (version >= 1),
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    deleted_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_documents_lifecycle
                    ON documents(lifecycle);
                CREATE INDEX IF NOT EXISTS idx_documents_updated_at
                    ON documents(updated_at);
                CREATE TABLE IF NOT EXISTS document_versions (
                    version_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id),
                    version INTEGER NOT NULL CHECK (version >= 1),
                    content_hash TEXT NOT NULL,
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(doc_id, version)
                );
                CREATE INDEX IF NOT EXISTS idx_document_versions_doc
                    ON document_versions(doc_id, version DESC);
                CREATE TABLE IF NOT EXISTS document_uploads (
                    upload_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id),
                    version_id TEXT NOT NULL REFERENCES document_versions(version_id),
                    filename TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    disposition TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id),
                    version_id TEXT NOT NULL REFERENCES document_versions(version_id),
                    source_chunk_id TEXT NOT NULL,
                    source_section TEXT NOT NULL DEFAULT '其他',
                    claim_type TEXT NOT NULL DEFAULT 'fact'
                        CHECK (claim_type IN ('fact', 'opinion')),
                    quote TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    object TEXT NOT NULL,
                    scope_json TEXT NOT NULL DEFAULT '{}',
                    market TEXT,
                    platform TEXT,
                    objective TEXT,
                    comparison_key TEXT NOT NULL DEFAULT '',
                    valid_from TEXT,
                    valid_to TEXT,
                    published_at TEXT,
                    observed_at TEXT,
                    decay_anchor TEXT,
                    decay_anchor_source TEXT NOT NULL DEFAULT 'unknown',
                    authority_level TEXT NOT NULL DEFAULT 'unknown',
                    extraction_confidence REAL NOT NULL CHECK (extraction_confidence >= 0 AND extraction_confidence <= 1),
                    lifecycle_status TEXT NOT NULL DEFAULT 'active'
                        CHECK (lifecycle_status IN ('active', 'historical', 'superseded', 'retracted')),
                    verification_status TEXT NOT NULL DEFAULT 'unverified'
                        CHECK (verification_status IN ('verified', 'unverified', 'contested')),
                    review_at TEXT,
                    notes TEXT NOT NULL DEFAULT '',
                    extracted_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_claims_status_time
                    ON claims(lifecycle_status, verification_status, valid_from, valid_to);
                CREATE INDEX IF NOT EXISTS idx_claims_source
                    ON claims(doc_id, version_id, source_chunk_id);
                CREATE TABLE IF NOT EXISTS claim_extractions (
                    version_id TEXT PRIMARY KEY REFERENCES document_versions(version_id),
                    claim_count INTEGER NOT NULL CHECK (claim_count >= 0),
                    extracted_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS claim_relations (
                    relation_id TEXT PRIMARY KEY,
                    source_claim_id TEXT NOT NULL REFERENCES claims(claim_id),
                    target_claim_id TEXT NOT NULL REFERENCES claims(claim_id),
                    relation_type TEXT NOT NULL CHECK (relation_type IN
                        ('supports', 'contradicts', 'supersedes', 'qualifies', 'duplicate')),
                    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(source_claim_id, target_claim_id, relation_type)
                );
                CREATE TABLE IF NOT EXISTS review_tasks (
                    task_id TEXT PRIMARY KEY,
                    task_type TEXT NOT NULL CHECK (task_type IN ('claim', 'relation')),
                    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
                    other_claim_id TEXT REFERENCES claims(claim_id),
                    proposed_relation TEXT,
                    effective_at TEXT,
                    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'confirmed', 'dismissed')),
                    resolution TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_review_tasks_status
                    ON review_tasks(status, created_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_review_tasks_pending_relation
                    ON review_tasks(claim_id, other_claim_id, proposed_relation)
                    WHERE status = 'pending' AND task_type = 'relation';
                CREATE UNIQUE INDEX IF NOT EXISTS idx_review_tasks_pending_claim
                    ON review_tasks(claim_id)
                    WHERE status = 'pending' AND task_type = 'claim';
                """
            )
            if connection.dialect == "sqlite":
                claim_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(claims)")
                }
                review_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(review_tasks)")
                }
            else:
                claim_columns = {
                    row["column_name"] for row in connection.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'claims'"
                    )
                }
                review_columns = {
                    row["column_name"] for row in connection.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'review_tasks'"
                    )
                }
            if "decay_anchor" not in claim_columns:
                connection.execute("ALTER TABLE claims ADD COLUMN decay_anchor TEXT")
            if "decay_anchor_source" not in claim_columns:
                connection.execute(
                    "ALTER TABLE claims ADD COLUMN decay_anchor_source TEXT NOT NULL DEFAULT 'unknown'"
                )
            if "comparison_key" not in claim_columns:
                connection.execute(
                    "ALTER TABLE claims ADD COLUMN comparison_key TEXT NOT NULL DEFAULT ''"
                )
            if "source_section" not in claim_columns:
                connection.execute(
                    "ALTER TABLE claims ADD COLUMN source_section TEXT NOT NULL DEFAULT '其他'"
                )
            if "claim_type" not in claim_columns:
                connection.execute(
                    "ALTER TABLE claims ADD COLUMN claim_type TEXT NOT NULL DEFAULT 'fact'"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_claims_comparison_key "
                "ON claims(comparison_key, lifecycle_status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_claims_relation_scope "
                "ON claims(predicate, market, platform, objective, lifecycle_status)"
            )
            if "effective_at" not in review_columns:
                connection.execute("ALTER TABLE review_tasks ADD COLUMN effective_at TEXT")

    def _relative_path(self, path: str | Path) -> str:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            relative = candidate.resolve().relative_to(self.root)
        except ValueError as exc:
            raise InvalidDocumentPath(f"path is outside root: {path}") from exc
        if not relative.parts or any(part == ".." for part in relative.parts):
            raise InvalidDocumentPath(f"invalid document path: {path}")
        if relative.suffix.lower() not in self.extensions:
            raise InvalidDocumentPath(
                f"unsupported extension {relative.suffix!r}; expected one of {sorted(self.extensions)}"
            )
        return relative.as_posix()

    @staticmethod
    def _record(row: Any) -> DocumentRecord:
        try:
            metadata = json.loads(row["metadata_json"])
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        return DocumentRecord(
            doc_id=row["doc_id"],
            relative_path=row["relative_path"],
            name=row["name"],
            content_hash=row["content_hash"],
            size_bytes=row["size_bytes"],
            mtime_ns=row["mtime_ns"],
            lifecycle=row["lifecycle"],
            version=row["version"],
            metadata=metadata,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_seen_at=row["last_seen_at"],
            deleted_at=row["deleted_at"],
        )

    def _find_row(self, doc_id: str) -> Any | None:
        with self._connect() as connection:
            return connection.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()

    def get(self, doc_id: str) -> DocumentRecord:
        row = self._find_row(doc_id)
        if row is None:
            raise DocumentNotFoundError(doc_id)
        return self._record(row)

    def list(self, *, lifecycle: str | None = None, label: str | None = None) -> list[DocumentRecord]:
        query = "SELECT * FROM documents"
        params: tuple[str, ...] = ()
        if lifecycle is not None:
            if lifecycle not in {"active", "missing", "deleted"}:
                raise ValueError("invalid lifecycle")
            query += " WHERE lifecycle = ?"
            params = (lifecycle,)
        query += " ORDER BY relative_path"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        records = [self._record(row) for row in rows]
        if label is not None:
            records = [
                record for record in records
                if label in record.metadata.get("maintenance_labels", [])
            ]
        return records

    def read(self, doc_id: str) -> str:
        record = self.get(doc_id)
        return self.read_version(f"{doc_id}:v{record.version}")

    def _save_content(
        self,
        relative_path: str,
        content: str,
        *,
        metadata: Mapping[str, Any] | None = None,
        force_version: bool = False,
        now: str | None = None,
        doc_id: str | None = None,
        expected_version: int | None = None,
    ) -> tuple[DocumentRecord, bool]:
        path = Path(relative_path)
        content_bytes = content.encode("utf-8")
        digest = hashlib.sha256(content_bytes).hexdigest()
        doc_id = doc_id or stable_doc_id(relative_path)
        timestamp = now or utc_now()
        metadata_dict = dict(metadata or {})
        metadata_json = json.dumps(metadata_dict, ensure_ascii=False, sort_keys=True)
        with _WRITE_LOCK, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if expected_version is not None and (row is None or row["version"] != expected_version or row["lifecycle"] != "active"):
                raise ConcurrentModificationError("文档版本或状态已变化，请刷新后重新确认")
            if row is None:
                metadata_dict["maintenance_needs_scan"] = True
                metadata_json = json.dumps(metadata_dict, ensure_ascii=False, sort_keys=True)
                connection.execute(
                    """INSERT INTO documents
                    (doc_id, relative_path, name, content_hash, size_bytes, mtime_ns,
                     lifecycle, version, metadata_json, created_at, updated_at,
                     last_seen_at, deleted_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, NULL)""",
                    (doc_id, relative_path, path.name, digest, len(content_bytes), 0,
                     metadata_json, timestamp, timestamp, timestamp),
                )
                created = True
            else:
                created = row["content_hash"] != digest or row["lifecycle"] != "active" or force_version
                version = row["version"] + (1 if created else 0)
                # Preserve catalog metadata when a caller does not supply a new value.
                if metadata is None:
                    metadata_json = row["metadata_json"]
                if created:
                    changed_metadata = json.loads(metadata_json or "{}")
                    changed_metadata["maintenance_needs_scan"] = True
                    changed_metadata["parent_version_id"] = f"{doc_id}:v{row['version']}"
                    metadata_json = json.dumps(changed_metadata, ensure_ascii=False, sort_keys=True)
                connection.execute(
                    """UPDATE documents SET name = ?, content_hash = ?, size_bytes = ?,
                    mtime_ns = ?, lifecycle = 'active', version = ?, metadata_json = ?,
                    updated_at = ?, last_seen_at = ?, deleted_at = NULL
                    WHERE doc_id = ?""",
                    (path.name, digest, len(content_bytes), 0, version,
                     metadata_json, timestamp, timestamp, doc_id),
                )
            current = connection.execute(
                "SELECT version, content_hash, metadata_json FROM documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            assert current is not None
            version_id = f"{doc_id}:v{current['version']}"
            existing_version = connection.execute(
                "SELECT 1 FROM document_versions WHERE version_id = ?", (version_id,)
            ).fetchone()
            if existing_version is None:
                connection.execute(
                    """INSERT INTO document_versions
                    (version_id, doc_id, version, content_hash, content, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (version_id, doc_id, current["version"], current["content_hash"],
                     content_bytes.decode("utf-8"), current["metadata_json"], timestamp),
                )
            current = connection.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        assert current is not None
        return self._record(current), created

    def read_version(self, version_id: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT content FROM document_versions WHERE version_id = ?", (version_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"document version not found: {version_id}")
        return row["content"]

    def resolve_version(self, doc_id: str, version_id: str) -> tuple[str, str]:
        """Preserve old download links after an explicitly audited chain repair."""
        record = self.get(doc_id)
        moved = record.metadata.get("version_relocations", {}).get(version_id)
        return (moved["document_id"], moved["version_id"]) if moved else (doc_id, version_id)

    def current_version_id(self, doc_id: str) -> str:
        record = self.get(doc_id)
        return f"{record.doc_id}:v{record.version}"

    def create(self, relative_path: str | Path, content: str, *, metadata: Mapping[str, Any] | None = None,
               independent: bool = False) -> DocumentRecord:
        normalized = self._relative_path(relative_path)
        initial_metadata = dict(metadata or {})
        initial_metadata.setdefault("maintenance_needs_scan", True)
        with _WRITE_LOCK:
            doc_id = "doc_" + uuid.uuid4().hex if independent else stable_doc_id(normalized)
            with self._connect() as connection:
                exists = connection.execute("SELECT 1 FROM documents WHERE relative_path = ?", (normalized,)).fetchone()
            if exists:
                if not independent:
                    raise FileExistsError(normalized)
                path = Path(normalized)
                normalized = str(path.with_name(f"{path.stem} [{doc_id[4:12]}]{path.suffix}")).replace("\\", "/")
            record, _ = self._save_content(normalized, content, metadata=initial_metadata, doc_id=doc_id)
        return record

    def record_upload(self, doc_id: str, version_id: str, filename: str, source_sha256: str, disposition: str) -> None:
        """Keep repeated upload provenance without manufacturing a content version."""
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO document_uploads(upload_id, doc_id, version_id, filename,
                   source_sha256, disposition, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (uuid.uuid4().hex, doc_id, version_id, filename, source_sha256, disposition, utc_now()),
            )

    def update(
        self,
        doc_id: str,
        content: str,
        *,
        metadata: Mapping[str, Any] | None = None,
        force_version: bool = False,
        preserve_source: bool = False,
        expected_version: int | None = None,
    ) -> DocumentRecord:
        record = self.get(doc_id)
        updated, _ = self._save_content(
            record.relative_path, content, metadata=metadata, force_version=force_version,
            doc_id=doc_id, expected_version=expected_version,
        )
        if updated.version != record.version:
            # 保存动作已经写入目录台账，但维护 Agent 还没有重新处理新版本。
            # 用明确的未扫描状态让下一次增量扫描继续处理它。
            pending_metadata = dict(updated.metadata)
            if not preserve_source:
                pending_metadata.pop("restored_from_version_id", None)
            if pending_metadata.get("ingest_source") == "docflow_knowledge_base":
                for key in (
                    "knowledge_raw_tos_uri",
                    "knowledge_raw_tos_sha256",
                    "knowledge_raw_tos_version_id",
                ):
                    pending_metadata.pop(key, None)
                if not preserve_source:
                    pending_metadata.pop("knowledge_source_filename", None)
                    pending_metadata.pop("knowledge_source_sha256", None)
                pending_metadata["knowledge_raw_tos_status"] = "pending_extraction"
            pending_metadata.update({
                "maintenance_labels": ["unscanned"],
                "maintenance_status": "unscanned",
                "maintenance_gate": "blocked",
                "maintenance_needs_scan": True,
                "pending_review_count": 0,
            })
            for key in ("maintenance_error", "maintenance_version", "maintenance_scanned_at",
                        "maintenance_manual_label", "maintenance_manual_label_version",
                        "maintenance_run_id", "article_duplicate_version", "resolution_status"):
                pending_metadata.pop(key, None)
            updated = self.update_metadata(doc_id, pending_metadata)
        return updated

    def update_metadata(
        self, doc_id: str, metadata: Mapping[str, Any], *, expected_version: int | None = None,
        merge: bool = False, remove: tuple[str, ...] = (),
    ) -> DocumentRecord:
        self.get(doc_id)
        if not isinstance(metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        timestamp = utc_now()
        with _WRITE_LOCK, self._connect() as connection:
            if merge:
                if connection.dialect == "sqlite":
                    connection.execute("BEGIN IMMEDIATE")
                current_metadata = connection.execute(
                    "SELECT metadata_json FROM documents WHERE doc_id = ?" +
                    (" FOR UPDATE" if connection.dialect == "postgresql" else ""), (doc_id,),
                ).fetchone()
                metadata = {**json.loads(current_metadata["metadata_json"]), **metadata}
            metadata = {key: value for key, value in metadata.items() if key not in remove}
            encoded = json.dumps(dict(metadata), ensure_ascii=False, sort_keys=True)
            if expected_version is not None:
                current = connection.execute(
                    "SELECT version, lifecycle FROM documents WHERE doc_id = ?", (doc_id,),
                ).fetchone()
                if current is None or current["version"] != expected_version or current["lifecycle"] != "active":
                    raise ValueError("扫描期间文章版本或状态已变化，请扫描当前版本")
            connection.execute(
                "UPDATE documents SET metadata_json = ?, updated_at = ? WHERE doc_id = ?",
                (encoded, timestamp, doc_id),
            )
            row = connection.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            connection.execute(
                "UPDATE document_versions SET metadata_json = ? WHERE version_id = ?",
                (encoded, f"{doc_id}:v{row['version']}"),
            )
        assert row is not None
        return self._record(row)

    def delete(self, doc_id: str, *, remove_file: bool = True, expected_version_id: str | None = None) -> DocumentRecord:
        timestamp = utc_now()
        with _WRITE_LOCK, self._connect() as connection:
            record = self.get(doc_id)
            if expected_version_id and expected_version_id != f"{doc_id}:v{record.version}":
                raise ConcurrentModificationError("文件版本已变化，请刷新后重新确认删除")
            if record.lifecycle == "deleted":
                return record
            connection.execute(
                """UPDATE documents SET lifecycle = 'deleted', updated_at = ?,
                deleted_at = ?, last_seen_at = NULL WHERE doc_id = ?""",
                (timestamp, timestamp, doc_id),
            )
            # Keep claim lifecycle independent from file visibility. A deleted
            # source is filtered from normal claim views; retaining this state
            # lets restore recover the exact claim ledger.
            row = connection.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        assert row is not None
        return self._record(row)

    def soft_delete(self, doc_id: str, *, expected_version_id: str | None = None) -> DocumentRecord:
        """Mark a document deleted while retaining its source and versions."""

        return self.delete(doc_id, remove_file=False, expected_version_id=expected_version_id)

    def restore(self, doc_id: str, *, expected_version_id: str | None = None, recheck: bool = False) -> DocumentRecord:
        """Restore a soft-deleted document without creating a new version."""
        timestamp = utc_now()
        with _WRITE_LOCK, self._connect() as connection:
            record = self.get(doc_id)
            if expected_version_id and (expected_version_id != f"{doc_id}:v{record.version}" or record.lifecycle != "deleted"):
                raise ConcurrentModificationError("文件不在回收站或版本已变化，请刷新后重试")
            if record.lifecycle != "deleted":
                return record
            self.read(doc_id)
            metadata = dict(record.metadata)
            if recheck:
                metadata.update(maintenance_needs_scan=True, maintenance_gate="blocked", maintenance_status="unscanned")
            encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
            connection.execute(
                """UPDATE documents SET lifecycle = 'active', updated_at = ?,
                   last_seen_at = ?, deleted_at = NULL, metadata_json = ? WHERE doc_id = ?""",
                (timestamp, timestamp, encoded, doc_id),
            )
            if recheck:
                connection.execute("UPDATE document_versions SET metadata_json = ? WHERE version_id = ?",
                                   (encoded, f"{doc_id}:v{record.version}"))
            # Claims become visible through the restored source document; their
            # verification and lifecycle state remain unchanged.
            row = connection.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        assert row is not None
        return self._record(row)

    def list_versions(self, doc_id: str) -> list[dict[str, Any]]:
        self.get(doc_id)
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT version_id, doc_id, version, content_hash, length(content) AS size_bytes,
                          metadata_json, created_at
                   FROM document_versions WHERE doc_id = ? ORDER BY version DESC""",
                (doc_id,),
            ).fetchall()
        versions: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            except (TypeError, ValueError):
                item["metadata"] = {}
                item.pop("metadata_json", None)
            versions.append(item)
        return versions

    def rollback(self, doc_id: str, version: int) -> DocumentRecord:
        record = self.get(doc_id)
        if record.lifecycle == "deleted":
            record = self.restore(doc_id)
        version_id = f"{doc_id}:v{version}"
        with self._connect() as connection:
            row = connection.execute(
                "SELECT content, metadata_json FROM document_versions WHERE version_id = ? AND doc_id = ?",
                (version_id, doc_id),
            ).fetchone()
        if row is None:
            raise KeyError(f"document version not found: {version_id}")
        metadata = {**record.metadata, "restored_from_version_id": version_id,
                    "parent_version_id": f"{record.doc_id}:v{record.version}"}
        source_metadata = json.loads(row["metadata_json"] or "{}")
        for key in ("knowledge_source_filename", "knowledge_source_sha256", "knowledge_filename"):
            metadata.pop(key, None)
            if key in source_metadata:
                metadata[key] = source_metadata[key]
        if metadata.get("ingest_source") == "docflow_knowledge_base":
            metadata.update(maintenance_needs_scan=True, maintenance_gate="blocked",
                            maintenance_status="unscanned", maintenance_labels=["unscanned"])
        return self.update(doc_id, row["content"], metadata=metadata, force_version=True, preserve_source=True)

    def purge_deleted(self, ttl_days: int = 30, *, now: datetime | None = None) -> int:
        """Physically remove soft-deleted records older than the configured TTL."""

        if ttl_days < 1:
            raise ValueError("ttl_days must be positive")
        current = now or datetime.now(timezone.utc)
        threshold = (current - timedelta(days=ttl_days)).isoformat(timespec="seconds")
        with _WRITE_LOCK, self._connect() as connection:
            rows = connection.execute(
                "SELECT doc_id, relative_path FROM documents WHERE lifecycle = 'deleted' AND deleted_at < ?",
                (threshold,),
            ).fetchall()
            for row in rows:
                doc_id = row["doc_id"]
                connection.execute(
                    "DELETE FROM review_tasks WHERE claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?) "
                    "OR other_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?)",
                    (doc_id, doc_id),
                )
                connection.execute(
                    "DELETE FROM claim_relations WHERE source_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?) "
                    "OR target_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?)",
                    (doc_id, doc_id),
                )
                connection.execute(
                    "DELETE FROM claim_extractions WHERE version_id IN (SELECT version_id FROM document_versions WHERE doc_id = ?)",
                    (doc_id,),
                )
                connection.execute("DELETE FROM claims WHERE doc_id = ?", (doc_id,))
                connection.execute("DELETE FROM document_uploads WHERE doc_id = ?", (doc_id,))
                connection.execute("DELETE FROM document_versions WHERE doc_id = ?", (doc_id,))
                connection.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            return len(rows)

    def purge_document(self, doc_id: str, *, expected_version_id: str) -> int:
        """Permanently remove one explicitly selected document from the recycle bin."""
        source_digests: set[str] = set()
        with _WRITE_LOCK, self._connect() as connection:
            record = self.get(doc_id)
            if record.lifecycle != "deleted":
                raise ConcurrentModificationError("文件不在回收站中，请刷新后重试")
            if expected_version_id != f"{doc_id}:v{record.version}":
                raise ConcurrentModificationError("文件版本已变化，请刷新后重新确认永久删除")
            if record.metadata.get("knowledge_source_sha256"):
                source_digests.add(str(record.metadata["knowledge_source_sha256"]))
            version_rows = connection.execute(
                "SELECT metadata_json FROM document_versions WHERE doc_id = ?", (doc_id,),
            ).fetchall()
            for version_row in version_rows:
                try:
                    digest = json.loads(version_row["metadata_json"] or "{}").get("knowledge_source_sha256")
                except (TypeError, ValueError):
                    digest = None
                if digest:
                    source_digests.add(str(digest))
            rows = connection.execute(
                "SELECT claim_id FROM claims WHERE doc_id = ?", (doc_id,),
            ).fetchall()
            claim_ids = [row["claim_id"] for row in rows]
            if claim_ids:
                marks = ", ".join("?" for _ in claim_ids)
                connection.execute(
                    f"DELETE FROM review_tasks WHERE claim_id IN ({marks}) OR other_claim_id IN ({marks})",
                    (*claim_ids, *claim_ids),
                )
                connection.execute(
                    f"DELETE FROM claim_relations WHERE source_claim_id IN ({marks}) OR target_claim_id IN ({marks})",
                    (*claim_ids, *claim_ids),
                )
            connection.execute(
                "DELETE FROM claim_extractions WHERE version_id IN (SELECT version_id FROM document_versions WHERE doc_id = ?)",
                (doc_id,),
            )
            connection.execute("DELETE FROM claims WHERE doc_id = ?", (doc_id,))
            connection.execute("DELETE FROM document_uploads WHERE doc_id = ?", (doc_id,))
            connection.execute("DELETE FROM document_versions WHERE doc_id = ?", (doc_id,))
            connection.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            # Originals are content-addressed and may be shared by another
            # file or DocFlow package. Keep them until every local owner is gone.
            for digest in source_digests:
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    continue
                referenced = False
                for table in ("documents", "document_versions"):
                    rows = connection.execute(f"SELECT metadata_json FROM {table}").fetchall()
                    for metadata_row in rows:
                        try:
                            if json.loads(metadata_row["metadata_json"] or "{}").get("knowledge_source_sha256") == digest:
                                referenced = True
                                break
                        except (TypeError, ValueError):
                            continue
                    if referenced:
                        break
                if not referenced:
                    if connection.dialect == "sqlite":
                        tables = {row[0] for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('docflow_documents','docflow_jobs')"
                        ).fetchall()}
                    else:
                        tables = {row[0] for row in connection.execute(
                            "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_name IN ('docflow_documents','docflow_jobs')"
                        ).fetchall()}
                    if "docflow_documents" in tables:
                        referenced = connection.execute(
                            "SELECT 1 FROM docflow_documents WHERE content_sha256 = ? LIMIT 1", (digest,),
                        ).fetchone()
                    if not referenced and "docflow_jobs" in tables:
                        referenced = connection.execute(
                            "SELECT 1 FROM docflow_jobs WHERE archive_path = ? OR archive_path = ? LIMIT 1",
                            (f"db://assets/{digest}", f"db://assets/{digest}"),
                        ).fetchone()
                if not referenced:
                    connection.execute("DELETE FROM file_assets WHERE sha256 = ?", (digest,))
        return record.version

    def reconcile(self, document_ids: set[str] | None = None) -> ReconcileReport:
        """Check managed database records without importing files from the checkout."""
        with _WRITE_LOCK:
            records = self.list(lifecycle="active")
            if document_ids is not None:
                records = [record for record in records if record.doc_id in document_ids]
            for record in records:
                content = self.read_version(f"{record.doc_id}:v{record.version}").encode("utf-8")
                if hashlib.sha256(content).hexdigest() != record.content_hash:
                    raise ConcurrentModificationError(f"Database document checksum mismatch: {record.doc_id}")
        return ReconcileReport((), (), tuple(records), ())

    def import_directory(self) -> ReconcileReport:
        """Explicit one-way import; scans never treat missing source files as deletion."""
        added, modified, unchanged = [], [], []
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or path.is_symlink() or path.suffix.lower() not in self.extensions:
                continue
            relative = self._relative_path(path)
            old = self._find_row(stable_doc_id(relative))
            if old is not None and old["lifecycle"] == "deleted":
                continue
            record, changed = self._save_content(relative, path.read_text(encoding="utf-8"))
            (added if old is None else modified if changed else unchanged).append(record)
        return ReconcileReport(tuple(added), tuple(modified), tuple(unchanged), ())
