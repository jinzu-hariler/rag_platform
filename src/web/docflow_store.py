from __future__ import annotations

import json
import hashlib
import calendar
import math
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


PLACEMENT_FIELDS = (
    "标题", "media_id", "media_name", "region", "platform_website", "placement_name",
    "placement_id", "page_position", "Media Resources Type", "hyperlink", "placement_type",
    "placement_format", "page_type", "page_url_example", "demo", "booking_type",
    "exclusivity", "third_party_tracking", "kpi_type（可多选）", "kpi_metrics", "kpi_value",
    "pricing_model", "rate_card", "min_spend", "Ad Duration", "inventory_note",
    "editorial_restriction", "mini_quantity", "max_quantity", "remark", "marketing_purpose",
    "ad_size", "unit_price(net_price)", "discount_rate", "currency", "shelf_status", "tax_rate",
)

DB_COLUMNS = {
    "标题": "title",
    "media_id": "media_id",
    "media_name": "media_name",
    "region": "region",
    "platform_website": "platform_website",
    "placement_name": "placement_name",
    "placement_id": "placement_id",
    "page_position": "page_position",
    "Media Resources Type": "media_resources_type",
    "hyperlink": "hyperlink",
    "placement_type": "placement_type",
    "placement_format": "placement_format",
    "page_type": "page_type",
    "page_url_example": "page_url_example",
    "demo": "demo",
    "booking_type": "booking_type",
    "exclusivity": "exclusivity",
    "third_party_tracking": "third_party_tracking",
    "kpi_type（可多选）": "kpi_type",
    "kpi_metrics": "kpi_metrics",
    "kpi_value": "kpi_value",
    "pricing_model": "pricing_model",
    "rate_card": "rate_card",
    "min_spend": "min_spend",
    "Ad Duration": "ad_duration",
    "inventory_note": "inventory_note",
    "editorial_restriction": "editorial_restriction",
    "mini_quantity": "mini_quantity",
    "max_quantity": "max_quantity",
    "remark": "remark",
    "marketing_purpose": "marketing_purpose",
    "ad_size": "ad_size",
    "unit_price(net_price)": "unit_price_net_price",
    "discount_rate": "discount_rate",
    "currency": "currency",
    "shelf_status": "shelf_status",
    "tax_rate": "tax_rate",
}

TEXT_FIELDS = set(PLACEMENT_FIELDS) - {
    "hyperlink", "exclusivity", "rate_card", "min_spend", "unit_price(net_price)",
    "discount_rate", "tax_rate",
}
NUMERIC_FIELDS = {"rate_card", "min_spend", "unit_price(net_price)", "discount_rate", "tax_rate"}
FLAG_FIELDS = {"hyperlink", "exclusivity"}
INTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
LIBRARY_DELETE_REASON = "用户从文件库删除整份文件"


class DocFlowStoreError(RuntimeError):
    pass


def _normalized(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(character for character in text if character.isalnum())


def _match_tokens(value: Any) -> list[str]:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    tokens = re.findall(r"[a-z0-9]+", text)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        tokens.extend(run[index:index + 2] for index in range(max(0, len(run) - 1)))
        tokens.extend(run[index:index + 3] for index in range(max(0, len(run) - 2)))
        if len(run) == 1:
            tokens.append(run)
    return tokens


def _similarity(left: Any, right: Any) -> float:
    a, b = _normalized(left), _normalized(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    left_grams = {a[index:index + 2] for index in range(max(1, len(a) - 1))}
    right_grams = {b[index:index + 2] for index in range(max(1, len(b) - 1))}
    union = left_grams | right_grams
    return len(left_grams & right_grams) / len(union) if union else 0.0


def _value_equal(field: str, left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    if field in NUMERIC_FIELDS:
        try:
            return Decimal(str(left).replace(",", "")) == Decimal(str(right).replace(",", ""))
        except InvalidOperation:
            pass
    return _normalized(left) == _normalized(right)


_DATE_ENDPOINT = r"(?:19|20)\d{2}(?:[-/.]\d{1,2}(?:[-/.]\d{1,2})?)?"
_DATE_RANGE_RE = re.compile(
    rf"(?P<start>{_DATE_ENDPOINT})\s*(?:to|through|until|[-–—])\s*(?P<end>{_DATE_ENDPOINT})",
    re.I,
)


def _period_bounds(value: Any) -> tuple[datetime, datetime] | None:
    if not value:
        return None
    match = _DATE_RANGE_RE.search(str(value))
    if not match:
        return None

    def parse_endpoint(raw: str, *, end: bool) -> datetime | None:
        parts = [int(part) for part in re.split(r"[-/.]", raw)]
        year = parts[0]
        month = parts[1] if len(parts) > 1 else (12 if end else 1)
        day = parts[2] if len(parts) > 2 else (calendar.monthrange(year, month)[1] if end else 1)
        try:
            return datetime(year, month, day)
        except ValueError:
            return None

    start = parse_endpoint(match.group("start"), end=False)
    end = parse_endpoint(match.group("end"), end=True)
    if not start or not end or end < start:
        return None
    return start, end


def _non_overlapping_periods(new: dict[str, Any], old: dict[str, Any]) -> bool:
    for field in ("inventory_note", "remark"):
        new_period = _period_bounds(new.get(DB_COLUMNS[field]))
        old_period = _period_bounds(old.get(DB_COLUMNS[field]))
        if new_period and old_period and (new_period[1] < old_period[0] or old_period[1] < new_period[0]):
            return True
    return False


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    return value


def _default_database_url() -> str:
    from rag_agent.runtime import default_database
    return (os.environ.get("DOCFLOW_DATABASE_URL") or os.environ.get("RAG_DATABASE_URL")
            or str(default_database()))



def _schema_sql() -> str:
    placement_columns = []
    for field in PLACEMENT_FIELDS:
        column = DB_COLUMNS[field]
        if field in FLAG_FIELDS:
            sql_type = "SMALLINT CHECK (" + column + " IN (0, 1))"
        elif field in NUMERIC_FIELDS:
            sql_type = "NUMERIC(18, 6)"
        else:
            sql_type = "TEXT"
        nullable = " NOT NULL" if field in {"media_id", "media_name"} else ""
        placement_columns.append(f'"{column}" {sql_type}{nullable}')
    columns = ",\n                    ".join(placement_columns)
    return f"""
        CREATE TABLE IF NOT EXISTS docflow_media (
            media_id TEXT PRIMARY KEY,
            media_name TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_media_name ON docflow_media (lower(media_name));
        CREATE TABLE IF NOT EXISTS docflow_schema_meta (
            schema_name TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS docflow_documents (
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            media_id TEXT REFERENCES docflow_media(media_id),
            route_targets TEXT NOT NULL,
            extraction_status TEXT NOT NULL,
            web_research_status TEXT NOT NULL,
            tos_upload_status TEXT NOT NULL,
            tos_uri TEXT,
            media_package_status TEXT NOT NULL DEFAULT 'not_applicable',
            media_package_uri TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_documents_hash ON docflow_documents(content_sha256);
        CREATE INDEX IF NOT EXISTS idx_docflow_documents_media ON docflow_documents(media_id);
        CREATE TABLE IF NOT EXISTS docflow_placements (
            placement_record_id TEXT PRIMARY KEY,
            source_document_id TEXT NOT NULL,
            source_version_id TEXT NOT NULL,
            field_sources TEXT NOT NULL,
            created_at TEXT NOT NULL,
            """ + columns + """
            , FOREIGN KEY(source_document_id, source_version_id)
                REFERENCES docflow_documents(document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_placements_media ON docflow_placements(media_id);
        CREATE TABLE IF NOT EXISTS docflow_jobs (
            job_id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            route_json TEXT NOT NULL,
            extraction_status TEXT NOT NULL,
            extraction_fields TEXT NOT NULL,
            web_research_status TEXT NOT NULL,
            web_supplement_fields TEXT NOT NULL,
            supplement_json TEXT NOT NULL,
            processed_markdown TEXT,
            archive_path TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_documents(document_id, version_id)
        );
        CREATE TABLE IF NOT EXISTS docflow_media_claims (
            claim_id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            field TEXT NOT NULL,
            value_text TEXT NOT NULL,
            evidence TEXT,
            placement_name TEXT,
            search_text TEXT NOT NULL,
            tokens_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_documents(document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_media_claims_version
            ON docflow_media_claims(document_id, version_id);
        CREATE INDEX IF NOT EXISTS idx_docflow_jobs_document
            ON docflow_jobs(document_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS docflow_versions (
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            parent_version_id TEXT,
            restored_from_version_id TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY(document_id, version_id),
            UNIQUE(document_id, version_number),
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_documents(document_id, version_id),
            FOREIGN KEY(document_id, parent_version_id)
                REFERENCES docflow_versions(document_id, version_id),
            FOREIGN KEY(document_id, restored_from_version_id)
                REFERENCES docflow_versions(document_id, version_id)
        );
        CREATE TABLE IF NOT EXISTS docflow_media_package_states (
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            deleted_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(document_id, version_id),
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_versions(document_id, version_id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS docflow_document_heads (
            document_id TEXT PRIMARY KEY,
            current_version_id TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(document_id, current_version_id)
                REFERENCES docflow_versions(document_id, version_id)
        );
        CREATE TABLE IF NOT EXISTS docflow_candidates (
            candidate_id TEXT PRIMARY KEY,
            new_document_id TEXT NOT NULL,
            new_version_id TEXT NOT NULL,
            matched_document_id TEXT NOT NULL,
            matched_version_id TEXT NOT NULL,
            candidate_type TEXT NOT NULL,
            score REAL NOT NULL,
            reason TEXT NOT NULL,
            details_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            decided_at TEXT,
            UNIQUE(new_document_id, new_version_id, matched_document_id, matched_version_id),
            FOREIGN KEY(new_document_id, new_version_id)
                REFERENCES docflow_versions(document_id, version_id),
            FOREIGN KEY(matched_document_id, matched_version_id)
                REFERENCES docflow_versions(document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_candidates_status
            ON docflow_candidates(status, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_docflow_candidates_new
            ON docflow_candidates(new_document_id, new_version_id);
        CREATE TABLE IF NOT EXISTS docflow_relations (
            relation_id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL REFERENCES docflow_candidates(candidate_id),
            identity_key TEXT NOT NULL,
            media_id TEXT,
            new_document_id TEXT NOT NULL,
            new_version_id TEXT NOT NULL,
            matched_document_id TEXT NOT NULL,
            matched_version_id TEXT NOT NULL,
            new_placement_record_id TEXT,
            matched_placement_record_id TEXT,
            relation_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(new_document_id, new_version_id)
                REFERENCES docflow_versions(document_id, version_id),
            FOREIGN KEY(matched_document_id, matched_version_id)
                REFERENCES docflow_versions(document_id, version_id),
            FOREIGN KEY(new_placement_record_id)
                REFERENCES docflow_placements(placement_record_id),
            FOREIGN KEY(matched_placement_record_id)
                REFERENCES docflow_placements(placement_record_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_relations_media
            ON docflow_relations(media_id, identity_key);
        CREATE INDEX IF NOT EXISTS idx_docflow_relations_new
            ON docflow_relations(new_document_id, new_version_id);
        CREATE TABLE IF NOT EXISTS docflow_record_states (
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            reason TEXT,
            updated_at TEXT NOT NULL,
            delete_after TEXT,
            purge_after TEXT,
            PRIMARY KEY(document_id, version_id),
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_documents(document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_record_states_cleanup
            ON docflow_record_states(status, delete_after, purge_after);
        CREATE TABLE IF NOT EXISTS docflow_health_tasks (
            candidate_id TEXT PRIMARY KEY REFERENCES docflow_candidates(candidate_id),
            status TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            decision_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_health_tasks_status
            ON docflow_health_tasks(status, updated_at);
        CREATE TABLE IF NOT EXISTS docflow_kb_sync_objects (
            document_id TEXT PRIMARY KEY,
            version_id TEXT NOT NULL,
            object_key TEXT NOT NULL UNIQUE,
            content_sha256 TEXT NOT NULL,
            remote_document_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            reason TEXT,
            last_synced_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS docflow_kb_sync_version_objects (
            document_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            object_key TEXT NOT NULL UNIQUE,
            content_sha256 TEXT NOT NULL,
            remote_document_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            reason TEXT,
            last_synced_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(document_id, version_id)
        );
        CREATE TABLE IF NOT EXISTS docflow_kb_sync_runs (
            run_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            summary_json TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT
        );
        CREATE TABLE IF NOT EXISTS docflow_media_publications (
            document_id TEXT PRIMARY KEY,
            version_id TEXT NOT NULL,
            published_at TEXT NOT NULL
        );
    """


class DocFlowStore:
    """Storage for DocFlow only. It never reads or migrates the legacy RAG tables."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.dialect = "postgresql" if database_url.startswith(("postgresql://", "postgres://")) else "sqlite"
        if self.dialect == "sqlite":
            self.sqlite_path = Path(database_url).expanduser().resolve()
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize_sqlite()
        else:
            self.sqlite_path = None
            self._initialize_postgres()
        from rag_agent.assets import AssetStore
        from rag_agent.database import Database
        self.assets = AssetStore(Database(database_url))
        self._migrate_sync_context()

    def _migrate_sync_context(self) -> None:
        with self._connect() as connection:
            if self.dialect == "sqlite":
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(docflow_kb_sync_version_objects)")}
                for column in ("target_json", "withdrawal_json"):
                    if column not in columns:
                        connection.execute(f"ALTER TABLE docflow_kb_sync_version_objects ADD COLUMN {column} TEXT")
            else:
                for column in ("target_json", "withdrawal_json"):
                    connection.execute(f"ALTER TABLE docflow_kb_sync_version_objects ADD COLUMN IF NOT EXISTS {column} TEXT")

    @property
    def database_name(self) -> str:
        if self.dialect == "sqlite":
            return str(self.sqlite_path)
        return urlsplit(self.database_url).path.lstrip("/").split("/", 1)[0] or "docflow"

    @classmethod
    def from_environment(cls) -> "DocFlowStore":
        return cls(_default_database_url())

    def _initialize_postgres(self) -> None:
        from psycopg import connect

        try:
            with connect(self.database_url, connect_timeout=8) as connection:
                for statement in _schema_sql().split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(
                    "INSERT INTO docflow_schema_meta(schema_name, schema_version, updated_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT(schema_name) DO UPDATE SET schema_version=EXCLUDED.schema_version, updated_at=EXCLUDED.updated_at",
                    ("docflow", 8, datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
        except Exception as exc:
            raise DocFlowStoreError(f"无法初始化 DocFlow PostgreSQL schema：{type(exc).__name__}") from exc
        self._backfill_legacy_versions()
        self._migrate_kb_sync_objects()
        self._migrate_media_package_columns()
        self._migrate_processed_markdown_column()

    def _initialize_sqlite(self) -> None:
        assert self.sqlite_path is not None
        schema = _schema_sql().replace("NUMERIC(18, 6)", "NUMERIC").replace("SMALLINT CHECK", "INTEGER CHECK")
        with sqlite3.connect(self.sqlite_path) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            connection.execute(
                "INSERT INTO docflow_schema_meta(schema_name, schema_version, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(schema_name) DO UPDATE SET schema_version=excluded.schema_version, updated_at=excluded.updated_at",
                ("docflow", 8, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        self._backfill_legacy_versions()
        self._migrate_kb_sync_objects()
        self._migrate_media_package_columns()
        self._migrate_processed_markdown_column()

    def _migrate_processed_markdown_column(self) -> None:
        """Add the processed source text to existing version snapshots."""
        with self._connect() as connection:
            if self.dialect == "sqlite":
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(docflow_jobs)").fetchall()}
                if "processed_markdown" not in columns:
                    connection.execute("ALTER TABLE docflow_jobs ADD COLUMN processed_markdown TEXT")
            else:
                connection.execute("ALTER TABLE docflow_jobs ADD COLUMN IF NOT EXISTS processed_markdown TEXT")

    def _migrate_media_package_columns(self) -> None:
        """Add per-version delivery archive tracking to existing installations."""
        with self._connect() as connection:
            if self.dialect == "sqlite":
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(docflow_documents)").fetchall()}
                if "media_package_status" not in columns:
                    connection.execute(
                        "ALTER TABLE docflow_documents ADD COLUMN media_package_status TEXT NOT NULL DEFAULT 'not_applicable'"
                    )
                if "media_package_uri" not in columns:
                    connection.execute("ALTER TABLE docflow_documents ADD COLUMN media_package_uri TEXT")
            else:
                connection.execute(
                    "ALTER TABLE docflow_documents ADD COLUMN IF NOT EXISTS media_package_status TEXT NOT NULL DEFAULT 'not_applicable'"
                )
                connection.execute(
                    "ALTER TABLE docflow_documents ADD COLUMN IF NOT EXISTS media_package_uri TEXT"
                )

    def _migrate_kb_sync_objects(self) -> None:
        """Copy the old per-document sync ledger into the versioned ledger."""
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM docflow_kb_sync_objects").fetchall()
            for row in rows:
                item = dict(row)
                connection.execute(
                    f"""INSERT INTO docflow_kb_sync_version_objects(
                        document_id, version_id, object_key, content_sha256,
                        remote_document_id, status, reason, last_synced_at, updated_at
                    ) VALUES ({', '.join([placeholder] * 9)})
                    ON CONFLICT(document_id, version_id) DO NOTHING""",
                    (
                        item["document_id"], item["version_id"], item["object_key"],
                        item["content_sha256"], item["remote_document_id"], item["status"],
                        item.get("reason"), item.get("last_synced_at"), item.get("updated_at") or now,
                    ),
                )

    def _backfill_legacy_versions(self) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT document_id, version_id, extraction_status, created_at
                   FROM docflow_documents
                   ORDER BY document_id, created_at, version_id"""
            ).fetchall()
            previous_by_document: dict[str, str] = {}
            latest_success_by_document: dict[str, tuple[str, str]] = {}
            for row in rows:
                item = dict(row)
                document_id = item["document_id"]
                version_id = item["version_id"]
                exists = connection.execute(
                    f"SELECT 1 FROM docflow_versions WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                ).fetchone()
                if not exists:
                    number_row = connection.execute(
                        f"SELECT COALESCE(MAX(version_number), 0) AS n FROM docflow_versions WHERE document_id={placeholder}",
                        (document_id,),
                    ).fetchone()
                    number = number_row[0] if self.dialect == "sqlite" else number_row["n"]
                    parent = previous_by_document.get(document_id)
                    connection.execute(
                        f"""INSERT INTO docflow_versions(
                            document_id, version_id, version_number, parent_version_id,
                            restored_from_version_id, created_at
                        ) VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, NULL, {placeholder})""",
                        (document_id, version_id, int(number or 0) + 1, parent, item["created_at"]),
                    )
                connection.execute(
                    f"""INSERT INTO docflow_record_states(
                        document_id, version_id, status, updated_at
                    ) VALUES ({placeholder}, {placeholder}, 'active', {placeholder})
                    ON CONFLICT(document_id, version_id) DO NOTHING""",
                    (document_id, version_id, item["created_at"]),
                )
                previous_by_document[document_id] = version_id
                if item["extraction_status"] == "succeeded":
                    latest_success_by_document[document_id] = (version_id, item["created_at"])
            for document_id, (version_id, created_at) in latest_success_by_document.items():
                connection.execute(
                    f"""INSERT INTO docflow_document_heads(document_id, current_version_id, updated_at)
                        VALUES ({placeholder}, {placeholder}, {placeholder})
                        ON CONFLICT(document_id) DO NOTHING""",
                    (document_id, version_id, created_at),
                )

    @contextmanager
    def _connect(self) -> Any:
        if self.dialect == "sqlite":
            assert self.sqlite_path is not None
            connection = sqlite3.connect(self.sqlite_path, timeout=20)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
        else:
            from psycopg import connect
            from psycopg.rows import dict_row
            connection = connect(self.database_url, connect_timeout=8, row_factory=dict_row)
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def find_media(self, media_id: str | None = None, media_name: str | None = None) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = None
            if media_id:
                row = connection.execute(
                    "SELECT media_id, media_name, status FROM docflow_media WHERE media_id = ?" if self.dialect == "sqlite" else
                    "SELECT media_id, media_name, status FROM docflow_media WHERE media_id = %s",
                    (media_id,),
                ).fetchone()
            elif media_name:
                row = connection.execute(
                    "SELECT media_id, media_name, status FROM docflow_media WHERE lower(media_name) = lower(?) ORDER BY created_at LIMIT 1" if self.dialect == "sqlite" else
                    "SELECT media_id, media_name, status FROM docflow_media WHERE lower(media_name) = lower(%s) ORDER BY created_at LIMIT 1",
                    (media_name,),
                ).fetchone()
        return dict(row) if row else None

    def find_successful_document_by_hash(self, content_sha256: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"""SELECT d.document_id, d.version_id, d.filename, d.created_at
                    FROM docflow_documents d
                    JOIN docflow_versions v
                      ON v.document_id=d.document_id AND v.version_id=d.version_id
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=d.document_id AND s.version_id=d.version_id
                    LEFT JOIN docflow_document_heads h ON h.document_id=d.document_id
                    LEFT JOIN docflow_record_states head_state
                      ON head_state.document_id=h.document_id AND head_state.version_id=h.current_version_id
                    WHERE d.content_sha256={placeholder}
                      AND d.extraction_status='succeeded'
                      AND COALESCE(s.status, 'active') NOT IN ('deleted', 'purged')
                      AND COALESCE(head_state.status, 'active') NOT IN ('deleted', 'purged')
                    ORDER BY d.created_at DESC
                    LIMIT 1""",
                (content_sha256,),
            ).fetchone()
        return dict(row) if row else None

    def upsert_media(self, media_id: str, media_name: str | None, status: str = "active") -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sql = (
            "INSERT INTO docflow_media(media_id, media_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(media_id) DO UPDATE SET media_name=COALESCE(docflow_media.media_name, excluded.media_name), "
            "status=excluded.status, updated_at=excluded.updated_at"
            if self.dialect == "sqlite" else
            "INSERT INTO docflow_media(media_id, media_name, status, created_at, updated_at) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT(media_id) DO UPDATE SET media_name=COALESCE(docflow_media.media_name, EXCLUDED.media_name), "
            "status=EXCLUDED.status, updated_at=EXCLUDED.updated_at"
        )
        with self._connect() as connection:
            connection.execute(sql, (media_id, media_name, status, now, now))
        return {"media_id": media_id, "media_name": media_name, "status": status}

    def save_document(self, record: dict[str, Any]) -> None:
        placeholders = ", ".join("?" if self.dialect == "sqlite" else "%s" for _ in range(13))
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_documents(
                    document_id, version_id, filename, content_sha256, media_id,
                    route_targets, extraction_status, web_research_status,
                    tos_upload_status, tos_uri, media_package_status, media_package_uri, created_at
                ) VALUES ({placeholders})
                ON CONFLICT(document_id, version_id) DO UPDATE SET
                    media_id=COALESCE(excluded.media_id, docflow_documents.media_id),
                    route_targets=excluded.route_targets,
                    extraction_status=CASE
                        WHEN excluded.extraction_status != 'succeeded' AND docflow_documents.extraction_status = 'succeeded'
                        THEN docflow_documents.extraction_status ELSE excluded.extraction_status END,
                    web_research_status=CASE
                        WHEN excluded.extraction_status != 'succeeded' AND docflow_documents.extraction_status = 'succeeded'
                        THEN docflow_documents.web_research_status ELSE excluded.web_research_status END,
                    tos_upload_status=CASE
                        WHEN excluded.tos_upload_status != 'uploaded' AND docflow_documents.tos_upload_status = 'uploaded'
                        THEN docflow_documents.tos_upload_status ELSE excluded.tos_upload_status END,
                    tos_uri=COALESCE(excluded.tos_uri, docflow_documents.tos_uri),
                    media_package_status=CASE
                        WHEN excluded.media_package_status != 'uploaded' AND docflow_documents.media_package_status = 'uploaded'
                        THEN docflow_documents.media_package_status ELSE excluded.media_package_status END,
                    media_package_uri=COALESCE(excluded.media_package_uri, docflow_documents.media_package_uri)""",
                (
                    record["document_id"], record["version_id"], record["filename"],
                    record["content_sha256"], record.get("media_id"),
                    json.dumps(record["route_targets"]), record["extraction_status"],
                    record["web_research_status"], record["tos_upload_status"],
                    record.get("tos_uri"), record.get("media_package_status", "not_applicable"),
                    record.get("media_package_uri"), record["created_at"],
                ),
            )

    def save_placement(
        self,
        placement_record_id: str,
        document_id: str,
        version_id: str,
        values: dict[str, Any],
        field_sources: dict[str, Any],
    ) -> None:
        fields = [field for field in PLACEMENT_FIELDS if field in DB_COLUMNS]
        columns = [DB_COLUMNS[field] for field in fields]
        names = ["placement_record_id", "source_document_id", "source_version_id", *columns, "field_sources", "created_at"]
        placeholders = ", ".join("?" if self.dialect == "sqlite" else "%s" for _ in names)
        quoted = ", ".join(f'"{name}"' for name in names)
        updates = ", ".join(f'"{name}" = excluded."{name}"' for name in [*columns, "field_sources"])
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        params = [placement_record_id, document_id, version_id]
        params.extend(values.get(field) for field in fields)
        params.extend((json.dumps(field_sources, ensure_ascii=False), now))
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO docflow_placements ({quoted}) VALUES ({placeholders}) "
                f"ON CONFLICT(placement_record_id) DO UPDATE SET {updates}",
                params,
            )

    def save_job(self, record: dict[str, Any]) -> None:
        names = (
            "job_id", "document_id", "version_id", "route_json", "extraction_status",
            "extraction_fields", "web_research_status", "web_supplement_fields",
            "supplement_json", "processed_markdown", "archive_path", "created_at",
        )
        placeholders = ", ".join("?" if self.dialect == "sqlite" else "%s" for _ in names)
        values = [
            record["job_id"], record["document_id"], record["version_id"],
            json.dumps(record["route"], ensure_ascii=False), record["extraction_status"],
            json.dumps(record["extraction_fields"], ensure_ascii=False), record["web_research_status"],
            json.dumps(record["web_supplement_fields"], ensure_ascii=False),
            json.dumps(record["supplement_json"], ensure_ascii=False), record.get("processed_markdown"),
            record.get("archive_path"), record["created_at"],
        ]
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_jobs ({', '.join(names)}) VALUES ({placeholders})
                ON CONFLICT(job_id) DO NOTHING""",
                values,
            )

    def upsert_media_claims(
        self,
        document_id: str,
        version_id: str,
        *,
        extracted_fields: list[dict[str, Any]],
        web_supplement_fields: list[dict[str, Any]],
        placements: list[dict[str, Any]],
    ) -> int:
        """Store media declarations separately from knowledge-base claims."""
        entries: list[dict[str, Any]] = []

        def add(field: Any, value: Any, evidence: Any, source_kind: str, placement_name: Any = None) -> None:
            if value is None or not str(value).strip():
                return
            field_name = str(field or "").strip()
            if not field_name:
                return
            value_text = str(value).strip()
            evidence_text = str(evidence).strip() if evidence is not None else None
            placement = str(placement_name).strip() if placement_name else None
            search_text = " ".join(part for part in (field_name, placement, value_text) if part)
            tokens = _match_tokens(search_text)
            if not tokens:
                return
            entries.append({
                "source_kind": source_kind,
                "field": field_name,
                "value_text": value_text,
                "evidence": evidence_text,
                "placement_name": placement,
                "search_text": search_text,
                "tokens_json": json.dumps(tokens, ensure_ascii=False),
            })

        for item in extracted_fields:
            add(item.get("field"), item.get("value"), item.get("evidence"), "extracted", item.get("placement_name"))
        for item in web_supplement_fields:
            add(
                item.get("field"), item.get("value"), item.get("evidence"),
                "web_supplement", item.get("placement_name"),
            )
        for placement in placements:
            sources = placement.get("field_sources") or {}
            for field, source in sources.items():
                if not isinstance(source, dict):
                    continue
                add(
                    field, placement.get(DB_COLUMNS.get(field, field)), source.get("evidence"),
                    str(source.get("kind") or "placement"), placement.get(DB_COLUMNS["placement_name"]),
                )

        unique: dict[tuple[str, str, str, str | None, str | None], dict[str, Any]] = {}
        for entry in entries:
            key = (
                entry["source_kind"], entry["field"], entry["value_text"],
                entry["evidence"], entry["placement_name"],
            )
            unique[key] = entry
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            connection.execute(
                f"DELETE FROM docflow_media_claims WHERE document_id={placeholder} AND version_id={placeholder}",
                (document_id, version_id),
            )
            for index, entry in enumerate(unique.values()):
                claim_id = "mclaim_" + hashlib.sha256(
                    f"{document_id}:{version_id}:{index}:{entry['field']}:{entry['value_text']}".encode("utf-8")
                ).hexdigest()[:32]
                connection.execute(
                    f"""INSERT INTO docflow_media_claims(
                        claim_id, document_id, version_id, source_kind, field, value_text,
                        evidence, placement_name, search_text, tokens_json, created_at
                    ) VALUES ({', '.join([placeholder] * 11)})""",
                    (
                        claim_id, document_id, version_id, entry["source_kind"], entry["field"],
                        entry["value_text"], entry["evidence"], entry["placement_name"],
                        entry["search_text"], entry["tokens_json"], now,
                    ),
                )
        return len(unique)

    def find_media_claim_candidates(
        self,
        fields: list[dict[str, Any]] | str,
        *,
        exclude_document_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Rank current media versions with a compact in-process BM25 index."""
        query_text = fields if isinstance(fields, str) else " ".join(
            str(value)
            for item in fields
            for value in (item.get("field"), item.get("value"))
            if value is not None
        )
        query_tokens = set(_match_tokens(query_text))
        if not query_tokens:
            return []
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        filters = [
            "h.current_version_id=c.version_id",
            "COALESCE(s.status, 'active') NOT IN ('pending_delete', 'deleted', 'purged')",
        ]
        params: list[Any] = []
        if exclude_document_id:
            filters.append("c.document_id<>" + placeholder)
            params.append(exclude_document_id)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT c.* FROM docflow_media_claims c
                    JOIN docflow_document_heads h ON h.document_id=c.document_id
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=c.document_id AND s.version_id=c.version_id
                    WHERE {' AND '.join(filters)}""",
                params,
            ).fetchall()
        if not rows:
            return []

        documents: list[dict[str, Any]] = []
        document_frequency: dict[str, int] = {}
        total_length = 0
        for row in rows:
            item = dict(row)
            try:
                tokens = json.loads(item.get("tokens_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                tokens = _match_tokens(item.get("search_text"))
            item["tokens"] = [str(token) for token in tokens]
            item["term_frequency"] = {}
            for token in item["tokens"]:
                item["term_frequency"][token] = item["term_frequency"].get(token, 0) + 1
            total_length += len(item["tokens"])
            for token in set(item["tokens"]):
                document_frequency[token] = document_frequency.get(token, 0) + 1
            documents.append(item)
        average_length = total_length / len(documents) or 1.0
        scores: dict[tuple[str, str], list[dict[str, Any]]] = {}
        k1, b = 1.5, 0.75
        for item in documents:
            frequency = item["term_frequency"]
            length = max(1, len(item["tokens"]))
            score = 0.0
            for token in query_tokens:
                tf = frequency.get(token, 0)
                if not tf:
                    continue
                df = document_frequency.get(token, 0)
                inverse = math.log(1 + (len(documents) - df + 0.5) / (df + 0.5))
                score += inverse * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * length / average_length))
            if score <= 0:
                continue
            key = (item["document_id"], item["version_id"])
            scores.setdefault(key, []).append({
                "claim_id": item["claim_id"], "source_kind": item["source_kind"],
                "field": item["field"], "value": item["value_text"],
                "evidence": item["evidence"], "placement_name": item["placement_name"],
                "score": score,
            })
        ranked = []
        for (document_id, version_id), matches in scores.items():
            ranked.append({
                "document_id": document_id,
                "version_id": version_id,
                "score": round(sum(item["score"] for item in matches), 6),
                "matched_fields": sorted(matches, key=lambda item: -item["score"]),
            })
        return sorted(ranked, key=lambda item: (-item["score"], item["document_id"]))[:max(1, limit)]

    def media_claims_for_version(self, document_id: str, version_id: str) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT claim_id, source_kind, field, value_text AS value, evidence,
                           placement_name, search_text, tokens_json
                    FROM docflow_media_claims
                    WHERE document_id={placeholder} AND version_id={placeholder}
                    ORDER BY created_at, claim_id""",
                (document_id, version_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_version(
        self,
        document_id: str,
        version_id: str,
        *,
        parent_version_id: str | None,
        restored_from_version_id: str | None,
        created_at: str,
        make_current: bool,
        expected_current_version_id: str | None,
        awaiting_checks: bool = False,
    ) -> dict[str, Any]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            if make_current:
                lock = " FOR UPDATE" if self.dialect == "postgresql" else ""
                head = connection.execute(
                    f"SELECT current_version_id FROM docflow_document_heads WHERE document_id={placeholder}{lock}",
                    (document_id,),
                ).fetchone()
                actual_current = (
                    head[0] if self.dialect == "sqlite" else head["current_version_id"]
                ) if head else None
                if actual_current != expected_current_version_id:
                    raise DocFlowStoreError("文档当前版本已变化，请刷新后重试")
            existing = connection.execute(
                f"""SELECT version_number FROM docflow_versions
                    WHERE document_id={placeholder} AND version_id={placeholder}""",
                (document_id, version_id),
            ).fetchone()
            if existing:
                number = existing[0] if self.dialect == "sqlite" else existing["version_number"]
                return {"version_number": int(number), "is_current": False}
            max_row = connection.execute(
                f"SELECT COALESCE(MAX(version_number), 0) AS n FROM docflow_versions WHERE document_id={placeholder}",
                (document_id,),
            ).fetchone()
            number = max_row[0] if self.dialect == "sqlite" else max_row["n"]
            version_number = int(number or 0) + 1
            connection.execute(
                f"""INSERT INTO docflow_versions(
                    document_id, version_id, version_number, parent_version_id,
                    restored_from_version_id, created_at
                ) VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})""",
                (
                    document_id, version_id, version_number, parent_version_id,
                    restored_from_version_id, created_at,
                ),
            )
            connection.execute(
                f"""INSERT INTO docflow_record_states(
                    document_id, version_id, status, updated_at
                ) VALUES ({placeholder}, {placeholder}, 'active', {placeholder})
                ON CONFLICT(document_id, version_id) DO NOTHING""",
                (document_id, version_id, created_at),
            )
            is_current = False
            if awaiting_checks:
                connection.execute(
                    f"UPDATE docflow_record_states SET status='pending_review', updated_at={placeholder} "
                    f"WHERE document_id={placeholder} AND version_id={placeholder}",
                    (created_at, document_id, version_id),
                )
            if make_current and expected_current_version_id is None:
                inserted = connection.execute(
                    f"""INSERT INTO docflow_document_heads(document_id, current_version_id, updated_at)
                        VALUES ({placeholder}, {placeholder}, {placeholder})
                        ON CONFLICT(document_id) DO NOTHING""",
                    (document_id, version_id, created_at),
                )
                is_current = inserted.rowcount == 1
            elif make_current:
                updated = connection.execute(
                    f"""UPDATE docflow_document_heads
                        SET current_version_id={placeholder}, updated_at={placeholder}
                        WHERE document_id={placeholder} AND current_version_id={placeholder}""",
                    (version_id, created_at, document_id, expected_current_version_id),
                )
                is_current = updated.rowcount == 1
            if make_current and not is_current:
                raise DocFlowStoreError("更新文档当前版本失败，请刷新后重试")
        return {"version_number": version_number, "is_current": is_current}

    def current_version(self, document_id: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"""SELECT v.document_id, v.version_id, v.version_number,
                           v.parent_version_id, v.restored_from_version_id,
                           v.created_at, d.content_sha256, d.tos_uri,
                           d.media_package_status, d.media_package_uri
                    FROM docflow_document_heads h
                    JOIN docflow_versions v
                      ON v.document_id=h.document_id AND v.version_id=h.current_version_id
                    JOIN docflow_documents d
                      ON d.document_id=v.document_id AND d.version_id=v.version_id
                    WHERE h.document_id={placeholder}""",
                (document_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_documents(self, *, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT d.document_id, d.filename, d.media_id,
                           d.media_package_status, d.media_package_uri,
                           h.current_version_id, v.version_number,
                           d.content_sha256, h.updated_at,
                           (SELECT COUNT(*) FROM docflow_versions all_versions
                            WHERE all_versions.document_id=d.document_id) AS version_count
                    FROM docflow_document_heads h
                    JOIN docflow_versions v
                      ON v.document_id=h.document_id AND v.version_id=h.current_version_id
                    JOIN docflow_documents d
                      ON d.document_id=v.document_id AND d.version_id=v.version_id
                    JOIN docflow_record_states s
                      ON s.document_id=d.document_id AND s.version_id=d.version_id AND s.status IN ('active','processed')
                    ORDER BY h.updated_at DESC
                    LIMIT {placeholder}""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_versions(self, document_id: str) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT v.document_id, v.version_id, v.version_number,
                           v.parent_version_id, v.restored_from_version_id,
                           v.created_at, d.filename, d.content_sha256, d.media_id,
                           d.tos_uri, d.extraction_status, d.web_research_status,
                           d.tos_upload_status, d.media_package_status, d.media_package_uri, h.current_version_id,
                           COALESCE(s.status, 'active') AS record_state,
                           (SELECT j.job_id FROM docflow_jobs j
                            WHERE j.document_id=v.document_id AND j.version_id=v.version_id
                            ORDER BY j.created_at DESC LIMIT 1) AS job_id,
                           (SELECT j.archive_path FROM docflow_jobs j
                            WHERE j.document_id=v.document_id AND j.version_id=v.version_id
                            ORDER BY j.created_at DESC LIMIT 1) AS archive_path
                    FROM docflow_versions v
                    JOIN docflow_documents d
                      ON d.document_id=v.document_id AND d.version_id=v.version_id
                    LEFT JOIN docflow_document_heads h ON h.document_id=v.document_id
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=v.document_id AND s.version_id=v.version_id
                    WHERE v.document_id={placeholder}
                    ORDER BY v.version_number DESC""",
                (document_id,),
            ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["is_current"] = item.pop("current_version_id") == item["version_id"]
            item["archive_url"] = (
                f"/api/docflow/jobs/{item['job_id']}/archive"
                if (item.get("archive_path") or item.get("media_package_uri")) and item.get("record_state") != "purged" else None
            )
        return items

    def get_version(self, document_id: str, version_id: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                    f"""SELECT d.*, v.version_number, v.parent_version_id,
                           v.restored_from_version_id,
                           h.current_version_id,
                           COALESCE(s.status, 'active') AS record_state,
                           j.job_id, j.route_json, j.extraction_fields,
                           j.web_research_status AS job_web_research_status,
                           j.web_supplement_fields, j.supplement_json,
                           j.processed_markdown,
                           j.archive_path, j.created_at AS job_created_at
                    FROM docflow_documents d
                    JOIN docflow_versions v
                      ON v.document_id=d.document_id AND v.version_id=d.version_id
                    LEFT JOIN docflow_document_heads h ON h.document_id=d.document_id
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=d.document_id AND s.version_id=d.version_id
                    LEFT JOIN docflow_jobs j ON j.job_id=(
                        SELECT latest.job_id FROM docflow_jobs latest
                        WHERE latest.document_id=d.document_id AND latest.version_id=d.version_id
                        ORDER BY latest.created_at DESC LIMIT 1
                    )
                    WHERE d.document_id={placeholder} AND d.version_id={placeholder}""",
                (document_id, version_id),
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            result["is_current"] = result.pop("current_version_id") == version_id
            result["processed_markdown"] = result.get("processed_markdown") or ""
            for field, default in (
                ("route_json", {}),
                ("extraction_fields", []),
                ("web_supplement_fields", []),
                ("supplement_json", {}),
            ):
                raw = result.pop(field, None)
                try:
                    result[field.removesuffix("_json") if field == "route_json" else field] = json.loads(raw or json.dumps(default))
                except (TypeError, json.JSONDecodeError):
                    result[field.removesuffix("_json") if field == "route_json" else field] = default
            placements = connection.execute(
                f"""SELECT * FROM docflow_placements
                    WHERE source_document_id={placeholder} AND source_version_id={placeholder}
                    ORDER BY created_at, placement_record_id""",
                (document_id, version_id),
            ).fetchall()
            result["placements"] = []
            for placement in placements:
                item = dict(placement)
                try:
                    item["field_sources"] = json.loads(item.get("field_sources") or "{}")
                except (TypeError, json.JSONDecodeError):
                    item["field_sources"] = {}
                result["placements"].append(item)
        return result

    def create_restored_version(
        self,
        snapshot: dict[str, Any],
        *,
        version_id: str,
        job_id: str,
        archive_path: str | None,
        created_at: str,
        expected_current_version_id: str,
    ) -> dict[str, Any]:
        document_id = str(snapshot["document_id"])
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        placement_ids: list[str] = []
        with self._connect() as connection:
            head = connection.execute(
                f"SELECT current_version_id FROM docflow_document_heads WHERE document_id={placeholder}",
                (document_id,),
            ).fetchone()
            current_id = (head[0] if self.dialect == "sqlite" else head["current_version_id"]) if head else None
            if current_id != expected_current_version_id:
                raise DocFlowStoreError("文档当前版本已变化，请刷新版本历史后重试回滚")

            version_row = connection.execute(
                f"SELECT COALESCE(MAX(version_number), 0) AS n FROM docflow_versions WHERE document_id={placeholder}",
                (document_id,),
            ).fetchone()
            maximum = version_row[0] if self.dialect == "sqlite" else version_row["n"]
            version_number = int(maximum or 0) + 1

            document_values = (
                document_id, version_id, snapshot["filename"], snapshot["content_sha256"],
                snapshot.get("media_id"), json.dumps(snapshot.get("route", {}).get("targets", [])),
                snapshot.get("extraction_status", "failed"),
                snapshot.get("web_research_status", "not_applicable"),
                snapshot.get("tos_upload_status", "skipped"), snapshot.get("tos_uri"),
                snapshot.get("media_package_status", "not_applicable"), snapshot.get("media_package_uri"), created_at,
            )
            connection.execute(
                f"""INSERT INTO docflow_documents(
                    document_id, version_id, filename, content_sha256, media_id,
                    route_targets, extraction_status, web_research_status,
                    tos_upload_status, tos_uri, media_package_status, media_package_uri, created_at
                ) VALUES ({', '.join([placeholder] * 13)})""",
                document_values,
            )

            columns = [DB_COLUMNS[field] for field in PLACEMENT_FIELDS]
            names = ["placement_record_id", "source_document_id", "source_version_id", *columns, "field_sources", "created_at"]
            quoted_names = ", ".join(f'"{name}"' for name in names)
            values_sql = ", ".join([placeholder] * len(names))
            for index, placement in enumerate(snapshot.get("placements", [])):
                old_id = str(placement.get("placement_record_id") or index)
                placement_id = "placement_" + hashlib.sha256(
                    f"restore:{document_id}:{version_id}:{old_id}".encode("utf-8")
                ).hexdigest()[:32]
                placement_ids.append(placement_id)
                values = [
                    placement_id, document_id, version_id,
                    *(placement.get(column) for column in columns),
                    json.dumps(placement.get("field_sources") or {}, ensure_ascii=False, default=str), created_at,
                ]
                connection.execute(
                    f"INSERT INTO docflow_placements ({quoted_names}) VALUES ({values_sql})",
                    values,
                )

            route = snapshot.get("route") or {"targets": json.loads(snapshot.get("route_targets") or "[]"), "reason": []}
            job_values = (
                job_id, document_id, version_id, json.dumps(route, ensure_ascii=False),
                snapshot.get("extraction_status", "failed"),
                json.dumps(snapshot.get("extraction_fields") or [], ensure_ascii=False, default=str),
                snapshot.get("job_web_research_status") or snapshot.get("web_research_status", "not_applicable"),
                json.dumps(snapshot.get("web_supplement_fields") or [], ensure_ascii=False, default=str),
                json.dumps(snapshot.get("supplement_json") or {"media_placement_info": []}, ensure_ascii=False, default=str),
                snapshot.get("processed_markdown") or None, archive_path, created_at,
            )
            connection.execute(
                f"""INSERT INTO docflow_jobs(
                    job_id, document_id, version_id, route_json, extraction_status,
                    extraction_fields, web_research_status, web_supplement_fields,
                    supplement_json, processed_markdown, archive_path, created_at
                ) VALUES ({', '.join([placeholder] * 12)})""",
                job_values,
            )
            media_claims = connection.execute(
                f"""SELECT claim_id, source_kind, field, value_text, evidence, placement_name,
                           search_text, tokens_json
                    FROM docflow_media_claims
                    WHERE document_id={placeholder} AND version_id={placeholder}""",
                (document_id, snapshot["version_id"]),
            ).fetchall()
            for claim in media_claims:
                item = dict(claim)
                copied_claim_id = "mclaim_" + hashlib.sha256(
                    f"{document_id}:{version_id}:{item['claim_id']}".encode("utf-8")
                ).hexdigest()[:32]
                connection.execute(
                    f"""INSERT INTO docflow_media_claims(
                        claim_id, document_id, version_id, source_kind, field, value_text,
                        evidence, placement_name, search_text, tokens_json, created_at
                    ) VALUES ({', '.join([placeholder] * 11)})""",
                    (
                        copied_claim_id, document_id, version_id, item["source_kind"], item["field"],
                        item["value_text"], item["evidence"], item["placement_name"],
                        item["search_text"], item["tokens_json"], created_at,
                    ),
                )
            connection.execute(
                f"""INSERT INTO docflow_versions(
                    document_id, version_id, version_number, parent_version_id,
                    restored_from_version_id, created_at
                ) VALUES ({', '.join([placeholder] * 6)})""",
                (
                    document_id, version_id, version_number, expected_current_version_id,
                    snapshot["version_id"], created_at,
                ),
            )
            connection.execute(
                f"""INSERT INTO docflow_record_states(
                    document_id, version_id, status, updated_at
                ) VALUES ({placeholder}, {placeholder}, 'pending_review', {placeholder})
                ON CONFLICT(document_id, version_id) DO NOTHING""",
                (document_id, version_id, created_at),
            )
            updated = connection.execute(
                f"""UPDATE docflow_document_heads
                    SET current_version_id={placeholder}, updated_at={placeholder}
                    WHERE document_id={placeholder} AND current_version_id={placeholder}""",
                (version_id, created_at, document_id, expected_current_version_id),
            )
            if updated.rowcount != 1:
                raise DocFlowStoreError("文档当前版本已变化，请刷新版本历史后重试回滚")
        return {"version_number": version_number, "version_id": version_id, "is_current": True, "placement_record_ids": placement_ids}

    def archive_for_version(self, document_id: str, version_id: str) -> bytes | None:
        snapshot = self.get_version(document_id, version_id)
        reference = snapshot.get("archive_path") if snapshot else None
        if not reference or not reference.startswith("db://assets/"):
            return None
        return self.assets.read(reference)


    def set_record_state(
        self,
        document_id: str,
        version_id: str,
        status: str,
        *,
        reason: str | None = None,
        delete_after: str | None = None,
        purge_after: str | None = None,
    ) -> None:
        if status not in {"active", "processed", "pending_delete", "deleted", "pending_review", "purged"}:
            raise DocFlowStoreError("无效的录入记录状态")
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_record_states(
                    document_id, version_id, status, reason, updated_at, delete_after, purge_after
                ) VALUES ({', '.join([placeholder] * 7)})
                ON CONFLICT(document_id, version_id) DO UPDATE SET
                    status=excluded.status, reason=excluded.reason, updated_at=excluded.updated_at,
                    delete_after=excluded.delete_after, purge_after=excluded.purge_after""",
                (document_id, version_id, status, reason, now, delete_after, purge_after),
            )

    def due_record_state_transitions(self, now: str) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT s.*, d.content_sha256, d.filename, d.tos_uri, d.media_id,
                           (SELECT j.archive_path FROM docflow_jobs j
                            WHERE j.document_id=d.document_id AND j.version_id=d.version_id
                            ORDER BY j.created_at DESC LIMIT 1) AS archive_path
                    FROM docflow_record_states s
                    JOIN docflow_documents d
                      ON d.document_id=s.document_id AND d.version_id=s.version_id
                    WHERE (s.status='pending_delete' AND s.delete_after<={placeholder})
                       OR (s.status='deleted' AND s.purge_after<={placeholder})
                    ORDER BY s.updated_at LIMIT 200""",
                (now, now),
            ).fetchall()
        return [dict(row) for row in rows]

    def change_library_deletion(self, document_id: str, expected_version_id: str, *, restore: bool = False) -> int:
        """Change the whole file atomically; immutable assets and heads are retained."""
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc)
        with self._connect() as connection:
            # Lock the head before reading versions, also rejecting stale confirmations.
            changed = connection.execute(
                f"""UPDATE docflow_document_heads SET updated_at=updated_at
                    WHERE document_id={placeholder} AND current_version_id={placeholder}""",
                (document_id, expected_version_id),
            )
            if not changed.rowcount:
                raise DocFlowStoreError("文件不存在或版本已变化，请刷新后重试")
            rows = connection.execute(
                f"""SELECT v.version_id, COALESCE(s.status, 'active') AS status, s.reason, s.purge_after
                    FROM docflow_versions v LEFT JOIN docflow_record_states s
                    ON s.document_id=v.document_id AND s.version_id=v.version_id
                    WHERE v.document_id={placeholder}""", (document_id,),
            ).fetchall()
            current = next(row for row in rows if row["version_id"] == expected_version_id)
            def deleted_here(row):
                return row["status"] in {"deleted", "pending_delete"} and str(row["reason"] or "").startswith(LIBRARY_DELETE_REASON)
            if restore and not deleted_here(current):
                raise DocFlowStoreError("文件不在文件库回收站中，或已超过保留期")
            if restore and current["purge_after"] and datetime.fromisoformat(current["purge_after"]) <= now:
                raise DocFlowStoreError("文件已超过回收站保留期，不能恢复")
            if not restore and current["status"] in {"deleted", "pending_delete", "purged"}:
                if deleted_here(current):
                    return 0  # Retried deletion must not extend the retention period.
                raise DocFlowStoreError("文件已进入其他清理流程，请刷新后核对状态")
            selected = [row for row in rows if deleted_here(row)] if restore else [
                row for row in rows if row["status"] not in {"deleted", "pending_delete", "purged"}]
            for row in selected:
                connection.execute(
                    f"""INSERT INTO docflow_record_states
                        (document_id, version_id, status, reason, updated_at, delete_after, purge_after)
                        VALUES ({', '.join([placeholder] * 7)})
                        ON CONFLICT(document_id, version_id) DO UPDATE SET status=excluded.status,
                        reason=excluded.reason, updated_at=excluded.updated_at,
                        delete_after=excluded.delete_after, purge_after=excluded.purge_after""",
                    (document_id, row["version_id"], "pending_review" if restore else "deleted",
                     "从文件库恢复；需重新审核，不自动恢复发布" if restore else f"{LIBRARY_DELETE_REASON}；本地原件和版本包保留 15 天，TOS 原件已移除，恢复时重新上传",
                     now.isoformat(timespec="seconds"), None,
                     None if restore else (now + timedelta(days=15)).isoformat(timespec="seconds")),
                )
            if not restore:
                connection.execute(f"DELETE FROM docflow_media_publications WHERE document_id={placeholder}", (document_id,))
        return len(selected)

    def deleted_media_packages(self) -> dict[tuple[str, str], str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT document_id, version_id, deleted_at FROM docflow_media_package_states WHERE deleted_at IS NOT NULL"
            ).fetchall()
        return {(row['document_id'], row['version_id']): row['deleted_at'] for row in rows}

    def change_media_package_deletion(self, document_id: str, version_id: str, *, restore: bool = False) -> None:
        """Recycle just one managed archive; do not change originals, health or publication."""
        snapshot = self.get_version(document_id, version_id)
        if not snapshot or 'media' not in snapshot.get('route', {}).get('targets', []):
            raise DocFlowStoreError('媒体版本不存在')
        if not (snapshot.get('archive_path') or snapshot.get('media_package_uri')):
            raise DocFlowStoreError('该版本尚未生成媒体包')
        head = self.current_version(document_id)
        current = self.get_version(document_id, head['version_id']) if head else None
        terminal = {'pending_delete', 'deleted', 'purged'}
        if not current or current['record_state'] in terminal or snapshot['record_state'] in terminal:
            raise DocFlowStoreError('原文件或该版本已移除，请先处理文件回收站或清理队列，不能单独恢复媒体包')
        placeholder = '?' if self.dialect == 'sqlite' else '%s'
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_media_package_states(document_id, version_id, deleted_at, updated_at)
                    VALUES ({', '.join([placeholder] * 4)})
                    ON CONFLICT(document_id, version_id) DO UPDATE SET
                    deleted_at={'NULL' if restore else 'COALESCE(docflow_media_package_states.deleted_at, excluded.deleted_at)'},
                    updated_at=excluded.updated_at""",
                (document_id, version_id, None if restore else now, now),
            )

    def media_package_shared(self, uri: str, document_id: str, version_id: str) -> bool:
        placeholder = '?' if self.dialect == 'sqlite' else '%s'
        with self._connect() as connection:
            return connection.execute(
                f"""SELECT 1 FROM docflow_documents WHERE media_package_uri={placeholder}
                    AND NOT (document_id={placeholder} AND version_id={placeholder}) LIMIT 1""",
                (uri, document_id, version_id),
            ).fetchone() is not None

    def purge_media_package(self, document_id: str, version_id: str) -> int:
        """Remove archive references and unshared blobs, preserving the source version."""
        placeholder = '?' if self.dialect == 'sqlite' else '%s'
        with self._connect() as connection:
            refs = connection.execute(
                f"SELECT archive_path FROM docflow_jobs WHERE document_id={placeholder} AND version_id={placeholder}",
                (document_id, version_id),
            ).fetchall()
            connection.execute(
                f"UPDATE docflow_jobs SET archive_path=NULL WHERE document_id={placeholder} AND version_id={placeholder}",
                (document_id, version_id),
            )
            connection.execute(
                f"""UPDATE docflow_documents SET media_package_uri=NULL, media_package_status='purged'
                    WHERE document_id={placeholder} AND version_id={placeholder}""", (document_id, version_id),
            )
            deleted = 0
            for reference in {row['archive_path'] for row in refs if row['archive_path']}:
                if not reference.startswith('db://assets/'):
                    continue  # Unmanaged legacy disk files need a separate ownership audit.
                digest = self.assets.digest(reference)
                shared = connection.execute(
                    f"""SELECT 1 FROM docflow_jobs WHERE archive_path={placeholder}
                        UNION ALL SELECT 1 FROM docflow_documents WHERE content_sha256={placeholder} LIMIT 1""",
                    (reference, digest),
                ).fetchone()
                # Catalog originals can share the same content-addressed asset store.
                if not shared:
                    for table in ('documents', 'document_versions', 'document_uploads'):
                        if self.dialect == 'sqlite':
                            exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                        else:
                            exists = connection.execute("SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name=%s", (table,)).fetchone()
                        if exists:
                            column = 'source_sha256' if table == 'document_uploads' else 'metadata_json'
                            if connection.execute(f"SELECT 1 FROM {table} WHERE {column} LIKE {placeholder} LIMIT 1",
                                                  (f'%{digest}%',)).fetchone():
                                shared = True
                                break
                if not shared:
                    result = connection.execute(f"DELETE FROM file_assets WHERE sha256={placeholder}", (digest,))
                    deleted += result.rowcount
        return deleted

    @staticmethod
    def _placement_match(new: dict[str, Any], old: dict[str, Any]) -> dict[str, Any] | None:
        media_id = str(new.get(DB_COLUMNS["media_id"]) or "")
        new_name = new.get(DB_COLUMNS["placement_name"])
        old_name = old.get(DB_COLUMNS["placement_name"])
        name_score = _similarity(new_name, old_name)
        new_region = new.get(DB_COLUMNS["region"])
        old_region = old.get(DB_COLUMNS["region"])
        region_compatible = not new_region or not old_region or _value_equal("region", new_region, old_region)
        new_id = _normalized(new.get(DB_COLUMNS["placement_id"]))
        old_id = _normalized(old.get(DB_COLUMNS["placement_id"]))
        same_id = bool(new_id and old_id and new_id == old_id)
        same_name = bool(_normalized(new_name) and _normalized(new_name) == _normalized(old_name))

        if same_id:
            score = 0.99
            identity_key = f"media:{_normalized(media_id)}|placement:{new_id}"
            identity_reason = "同媒体及点位 ID"
        elif same_name and region_compatible:
            score = 0.92
            identity_key = f"media:{_normalized(media_id)}|name:{_normalized(new_name)}|region:{_normalized(new_region or old_region)}"
            identity_reason = "同媒体、规范化点位名称及地区"
        elif name_score >= 0.55 and region_compatible:
            score = round(0.55 + name_score * 0.3, 4)
            identity_key = f"media:{_normalized(media_id)}|similar:{_normalized(new_name)}"
            identity_reason = "同媒体下的点位名称相似候选"
        else:
            return None

        differences = []
        new_only = []
        old_only = []
        for field in PLACEMENT_FIELDS:
            column = DB_COLUMNS[field]
            new_value, old_value = new.get(column), old.get(column)
            if new_value is None and old_value is not None:
                old_only.append(field)
            elif old_value is None and new_value is not None:
                new_only.append(field)
            elif new_value is not None and old_value is not None and not _value_equal(field, new_value, old_value):
                differences.append({
                    "field": field,
                    "new_value": _json_safe(new_value),
                    "matched_value": _json_safe(old_value),
                    "new_source": (new.get("_field_sources") or {}).get(field),
                    "matched_source": (old.get("_field_sources") or {}).get(field),
                })

        conflict_fields = {
            "region", "placement_type", "placement_format", "pricing_model", "currency",
            "rate_card", "min_spend", "unit_price(net_price)", "discount_rate",
            "inventory_note", "booking_type", "ad_size", "exclusivity", "tax_rate",
        }
        conflicting = [item["field"] for item in differences if item["field"] in conflict_fields]
        non_overlapping_periods = bool(conflicting and _non_overlapping_periods(new, old))
        if conflicting and non_overlapping_periods:
            candidate_type = "low_confidence"
            reason = "关键字段不同，但双方明确的有效期间不重叠；不直接判为同时冲突"
        elif conflicting:
            candidate_type = "conflict"
            reason = "同一媒体/点位的证实字段不一致：" + "、".join(conflicting)
        elif new_only or old_only:
            candidate_type = "supplement"
            reason = "同一媒体/点位存在可互补字段"
        elif score >= 0.82:
            candidate_type = "near_duplicate"
            reason = "同一媒体/点位的核心字段一致，属于近似重复候选"
        else:
            candidate_type = "low_confidence"
            reason = "点位名称相近，但缺少稳定点位标识"

        return {
            "candidate_type": candidate_type,
            "score": score,
            "reason": reason,
            "identity_key": identity_key,
            "media_id": media_id,
            "identity_reason": identity_reason,
            "non_overlapping_periods": non_overlapping_periods,
            "new_placement_record_id": new.get("placement_record_id"),
            "matched_placement_record_id": old.get("placement_record_id"),
            "new_placement_name": new_name,
            "matched_placement_name": old_name,
            "field_differences": differences,
            "new_only_fields": new_only,
            "matched_only_fields": old_only,
        }

    def detect_candidates_for_version(self, document_id: str, version_id: str) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            current = connection.execute(
                f"""SELECT d.content_sha256, d.media_id, v.parent_version_id FROM docflow_documents d
                    JOIN docflow_versions v ON v.document_id=d.document_id AND v.version_id=d.version_id
                    WHERE d.document_id={placeholder} AND d.version_id={placeholder}""",
                (document_id, version_id),
            ).fetchone()
            if not current:
                return []
            current = dict(current)
            exact_rows = connection.execute(
                f"""SELECT d.document_id, d.version_id, d.filename, d.content_sha256,
                           d.media_id, d.created_at
                    FROM docflow_documents d
                    JOIN docflow_versions v
                      ON v.document_id=d.document_id AND v.version_id=d.version_id
                    LEFT JOIN docflow_record_states rs
                      ON rs.document_id=d.document_id AND rs.version_id=d.version_id
                    WHERE d.content_sha256={placeholder}
                      AND d.document_id<>{placeholder}
                      AND COALESCE(rs.status, 'active') NOT IN ('deleted', 'purged', 'pending_delete')
                    ORDER BY d.created_at DESC""",
                (current["content_sha256"], document_id),
            ).fetchall()
            exact_keys = {(row["document_id"], row["version_id"]) for row in exact_rows}
            exact_candidates = [
                {
                    "matched_document_id": row["document_id"],
                    "matched_version_id": row["version_id"],
                    "candidate_type": "exact_duplicate",
                    "score": 1.0,
                    "reason": "原件 SHA-256 完全一致；本次来源仍保留为独立记录",
                    "details": {
                        "content_sha256": current["content_sha256"],
                        "placements": [],
                    },
                }
                for row in exact_rows
            ]
            new_placements = connection.execute(
                f"""SELECT * FROM docflow_placements
                    WHERE source_document_id={placeholder} AND source_version_id={placeholder}
                    ORDER BY placement_record_id""",
                (document_id, version_id),
            ).fetchall()
            grouped: dict[tuple[str, str], dict[str, Any]] = {}
            for new_row in new_placements:
                new_item = dict(new_row)
                try:
                    new_item["_field_sources"] = json.loads(new_item.get("field_sources") or "{}")
                except (TypeError, json.JSONDecodeError):
                    new_item["_field_sources"] = {}
                media_id = new_item.get(DB_COLUMNS["media_id"])
                if not media_id:
                    continue
                old_rows = connection.execute(
                    f"""SELECT p.*, d.filename AS matched_filename,
                               d.media_id AS matched_media_id
                        FROM docflow_placements p
                        JOIN docflow_documents d
                          ON d.document_id=p.source_document_id AND d.version_id=p.source_version_id
                        JOIN docflow_versions v
                          ON v.document_id=p.source_document_id AND v.version_id=p.source_version_id
                        JOIN docflow_record_states rs
                          ON rs.document_id=p.source_document_id AND rs.version_id=p.source_version_id
                        WHERE p.media_id={placeholder}
                          AND NOT (p.source_document_id={placeholder} AND p.source_version_id={placeholder})
                          AND (p.source_document_id<>{placeholder} OR p.source_version_id={placeholder})
                          AND rs.status IN ('active', 'processed', 'pending_review')
                        ORDER BY p.created_at DESC LIMIT 500""",
                    (media_id, document_id, version_id, document_id, current['parent_version_id']),
                ).fetchall()
                for old_row in old_rows:
                    old_item = dict(old_row)
                    key = (old_item["source_document_id"], old_item["source_version_id"])
                    if key in exact_keys:
                        continue
                    try:
                        old_item["_field_sources"] = json.loads(old_item.get("field_sources") or "{}")
                    except (TypeError, json.JSONDecodeError):
                        old_item["_field_sources"] = {}
                    match = self._placement_match(new_item, old_item)
                    if not match:
                        continue
                    entry = grouped.setdefault(key, {
                        "matched_document_id": key[0],
                        "matched_version_id": key[1],
                        "candidate_type": "low_confidence",
                        "score": 0.0,
                        "reason": "",
                        "details": {"placements": []},
                    })
                    entry["details"]["placements"].append(match)

            # Recall by body as well as fields; this signal always requires review.
            from rag_agent.document_match import compare_bodies
            current_snapshot = self.get_version(document_id, version_id) or {}
            body = current_snapshot.get("processed_markdown") or ""
            body_rows = connection.execute(
                f"""SELECT j.document_id, j.version_id, j.processed_markdown
                    FROM docflow_jobs j
                    JOIN docflow_document_heads h ON h.document_id=j.document_id
                    JOIN docflow_record_states s ON s.document_id=j.document_id AND s.version_id=j.version_id
                    WHERE ((j.document_id<>{placeholder} AND h.current_version_id=j.version_id)
                        OR (j.document_id={placeholder} AND j.version_id={placeholder}))
                      AND s.status IN ('active','processed','pending_review')""",
                (document_id, document_id, current['parent_version_id']),
            ).fetchall()
            for body_row in body_rows:
                key = (body_row["document_id"], body_row["version_id"])
                if key in exact_keys:
                    continue
                match = compare_bodies(body, body_row["processed_markdown"] or "")
                is_parent = key == (document_id, current['parent_version_id'])
                if match["score"] < .35 and not is_parent:
                    continue
                entry = grouped.setdefault(key, {
                    "matched_document_id": key[0], "matched_version_id": key[1],
                    "candidate_type": "low_confidence", "score": match["score"],
                    "reason": match["reason"], "details": {"placements": []},
                })
                entry["details"]["fulltext"] = match
                if is_parent:
                    entry['details']['parent_version'] = True
                    entry['reason'] = '同一文件的新旧版本，必须核对正文差异后人工确认'

            priority = {
                "conflict": 5,
                "supplement": 4,
                "near_duplicate": 3,
                "low_confidence": 2,
            }
            for entry in grouped.values():
                matches = entry["details"]["placements"]
                if matches:
                    highest = max(matches, key=lambda item: priority[item["candidate_type"]])
                    entry["candidate_type"] = highest["candidate_type"]
                    entry["score"] = max(item["score"] for item in matches)
                    entry["reason"] = highest["reason"]

            new_claims = self.media_claims_for_version(document_id, version_id)
            for match in self.find_media_claim_candidates(
                new_claims, exclude_document_id=document_id, limit=100,
            ):
                if match["score"] < 0.8:
                    continue
                new_placements = {item.get("placement_name") for item in new_claims if item.get("placement_name")}
                old_placements = {item.get("placement_name") for item in match["matched_fields"] if item.get("placement_name")}
                if (new_placements and old_placements
                        and max(_similarity(new, old) for new in new_placements for old in old_placements) < 0.25):
                    continue
                key = (match["document_id"], match["version_id"])
                if key in exact_keys:
                    continue
                existing_values: dict[str, list[str]] = {}
                for field in match["matched_fields"]:
                    existing_values.setdefault(field["field"], []).append(str(field["value"]))
                conflicts = []
                new_period = {
                    DB_COLUMNS.get(item["field"], item["field"]): item["value"]
                    for item in new_claims
                }
                old_period = {
                    DB_COLUMNS.get(field["field"], field["field"]): field["value"]
                    for field in match["matched_fields"]
                }
                if not _non_overlapping_periods(new_period, old_period):
                    for new_claim in new_claims:
                        for old_value in existing_values.get(new_claim["field"], []):
                            if _value_equal(new_claim["field"], new_claim["value"], old_value):
                                continue
                            similarity = _similarity(new_claim["value"], old_value)
                            if new_claim["field"] in NUMERIC_FIELDS or similarity >= 0.3:
                                conflicts.append({
                                    "field": new_claim["field"],
                                    "new_value": new_claim["value"],
                                    "old_value": old_value,
                                    "new_evidence": new_claim.get("evidence"),
                                })
                entry = grouped.setdefault(key, {
                    "matched_document_id": key[0],
                    "matched_version_id": key[1],
                    "candidate_type": "low_confidence",
                    "score": match["score"],
                    "reason": "媒体快速匹配字段命中，需核对完整处理后原文",
                    "details": {"placements": []},
                })
                entry["score"] = max(float(entry["score"]), float(match["score"]))
                entry["details"]["quick_match"] = {
                    "method": "BM25",
                    "score": match["score"],
                    "matched_fields": match["matched_fields"],
                    "conflicting_fields": conflicts,
                }
                if conflicts:
                    entry["candidate_type"] = "conflict"
                    entry["reason"] = "媒体快速匹配字段发现相同字段的不同取值，需人工核验原文"
                elif (entry["candidate_type"] == "low_confidence"
                      and not any(item.get("non_overlapping_periods") for item in entry["details"].get("placements", []))):
                    entry["candidate_type"] = "near_duplicate"
            candidates = exact_candidates + list(grouped.values())

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for candidate in candidates:
            matched_document_id = candidate["matched_document_id"]
            matched_version_id = candidate["matched_version_id"]
            candidate_id = "candidate_" + hashlib.sha256(
                f"{document_id}:{version_id}:{matched_document_id}:{matched_version_id}".encode("utf-8")
            ).hexdigest()[:32]
            with self._connect() as connection:
                connection.execute(
                    f"""INSERT INTO docflow_candidates(
                        candidate_id, new_document_id, new_version_id,
                        matched_document_id, matched_version_id, candidate_type,
                        score, reason, details_json, status, created_at
                    ) VALUES ({', '.join([placeholder] * 11)})
                    ON CONFLICT(new_document_id, new_version_id, matched_document_id, matched_version_id)
                    DO NOTHING""",
                    (
                        candidate_id, document_id, version_id,
                        matched_document_id, matched_version_id, candidate["candidate_type"],
                        candidate["score"], candidate["reason"],
                        json.dumps(candidate["details"], ensure_ascii=False, default=str),
                        "pending", now,
                    ),
                )
                if candidate["candidate_type"] in {"near_duplicate", "supplement", "conflict", "low_confidence"}:
                    connection.execute(
                        f"""INSERT INTO docflow_health_tasks(
                            candidate_id, status, created_at, updated_at
                        ) VALUES ({placeholder}, 'queued', {placeholder}, {placeholder})
                        ON CONFLICT(candidate_id) DO NOTHING""",
                        (candidate_id, now, now),
                    )
            if candidate["candidate_type"] == "exact_duplicate":
                self.decide_candidate(candidate_id, "confirmed")
        persisted = self.list_candidates(document_id=document_id, version_id=version_id)
        if any(c['candidate_type'] != 'exact_duplicate' and c['status'] == 'pending' for c in persisted):
            self.set_record_state(document_id, version_id, 'pending_review',
                                  reason='发现相似正文或字段差异，等待健康检查及人工审核；处理完成不代表审核通过')
        return persisted

    def claim_health_tasks(self, *, stale_before: str, limit: int = 10) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT t.candidate_id, c.new_document_id, c.new_version_id
                    FROM docflow_health_tasks t
                    JOIN docflow_candidates c ON c.candidate_id=t.candidate_id
                    WHERE t.status='queued' OR (t.status='processing' AND t.updated_at<={placeholder})
                    ORDER BY t.created_at LIMIT {placeholder}""",
                (stale_before, max(1, min(limit, 100))),
            ).fetchall()
            claimed = []
            for row in rows:
                item = dict(row)
                updated = connection.execute(
                    f"""UPDATE docflow_health_tasks
                        SET status='processing', attempts=attempts+1, updated_at={placeholder}, started_at={placeholder}
                        WHERE candidate_id={placeholder}
                          AND (status='queued' OR (status='processing' AND updated_at<={placeholder}))""",
                    (now, now, item["candidate_id"], stale_before),
                )
                if updated.rowcount == 1:
                    claimed.append(item)
        return claimed

    def finish_health_task(
        self,
        candidate_id: str,
        status: str,
        *,
        reason: str | None = None,
        decision: dict[str, Any] | None = None,
    ) -> None:
        if status not in {"completed", "pending_review", "failed"}:
            raise DocFlowStoreError("无效的健康检测任务状态")
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"""UPDATE docflow_health_tasks SET status={placeholder}, reason={placeholder},
                    decision_json={placeholder}, updated_at={placeholder}
                    WHERE candidate_id={placeholder}""",
                (
                    status,
                    reason,
                    json.dumps(decision, ensure_ascii=False, default=str) if decision else None,
                    now,
                    candidate_id,
                ),
            )

    def reserve_kb_sync_object(self, item: dict[str, Any]) -> bool:
        """Atomically claim a path without replacing another version's history."""
        if self.dialect == "sqlite":
            collision_error = sqlite3.IntegrityError
        else:
            from psycopg.errors import UniqueViolation
            collision_error = UniqueViolation
        try:
            self.upsert_kb_sync_object(item)
        except collision_error:
            owner = self.get_kb_sync_object_by_key(item["object_key"])
            if owner and (owner["document_id"], owner["version_id"]) != (item["document_id"], item["version_id"]):
                return False
            raise
        return True

    def upsert_kb_sync_object(self, item: dict[str, Any]) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_kb_sync_version_objects(
                    document_id, version_id, object_key, content_sha256,
                    remote_document_id, status, reason, last_synced_at, updated_at, target_json
                ) VALUES ({', '.join([placeholder] * 10)})
                ON CONFLICT(document_id, version_id) DO UPDATE SET
                    object_key=excluded.object_key,
                    content_sha256=excluded.content_sha256,
                    remote_document_id=excluded.remote_document_id,
                    status=excluded.status, reason=excluded.reason,
                    last_synced_at=excluded.last_synced_at, updated_at=excluded.updated_at,
                    target_json=COALESCE(excluded.target_json, docflow_kb_sync_version_objects.target_json)""",
                (
                    item["document_id"], item["version_id"], item["object_key"],
                    item["content_sha256"], item["remote_document_id"], item["status"],
                    item.get("reason"), item.get("last_synced_at"), now, item.get("target_json"),
                ),
            )

    def media_publication(self, document_id: str) -> str | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT version_id FROM docflow_media_publications WHERE document_id={placeholder}", (document_id,),
            ).fetchone()
        return row["version_id"] if row else None

    def publish_media(self, document_id: str, version_id: str) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_media_publications(document_id, version_id, published_at)
                    SELECT h.document_id, h.current_version_id, {placeholder}
                    FROM docflow_document_heads h
                    JOIN docflow_documents d ON d.document_id=h.document_id AND d.version_id=h.current_version_id
                    JOIN docflow_record_states s ON s.document_id=d.document_id AND s.version_id=d.version_id
                    WHERE h.document_id={placeholder} AND h.current_version_id={placeholder}
                      AND d.media_package_status='uploaded' AND d.extraction_status='succeeded' AND s.status IN ('active','processed')
                      AND NOT EXISTS (SELECT 1 FROM docflow_candidates c
                          WHERE ((c.new_document_id=d.document_id AND c.new_version_id=d.version_id)
                              OR (c.matched_document_id=d.document_id AND c.matched_version_id=d.version_id))
                            AND c.status='pending')
                    ON CONFLICT(document_id) DO UPDATE SET version_id=excluded.version_id, published_at=excluded.published_at""",
                (datetime.now(timezone.utc).isoformat(), document_id, version_id),
            )

    def published_media_for(self, media_id: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"""SELECT p.document_id, p.version_id FROM docflow_media_publications p
                    JOIN docflow_documents d ON d.document_id=p.document_id AND d.version_id=p.version_id
                    JOIN docflow_record_states s ON s.document_id=d.document_id AND s.version_id=d.version_id
                    WHERE d.media_id={placeholder} AND s.status NOT IN ('deleted','purged')
                    ORDER BY p.published_at DESC LIMIT 1""", (media_id,),
            ).fetchone()
        return self.get_version(row["document_id"], row["version_id"]) if row else None

    def withdraw_media(self, document_id: str) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            connection.execute(f"DELETE FROM docflow_media_publications WHERE document_id={placeholder}", (document_id,))

    def list_kb_sync_objects(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM docflow_kb_sync_version_objects ORDER BY updated_at DESC LIMIT {placeholder}",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_kb_sync_object_pending_delete(self, object_key: str, *, target_json: str | None = None) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT * FROM docflow_kb_sync_version_objects WHERE object_key={placeholder}",
                (object_key,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            if target_json is not None and item.get("target_json") != target_json:
                raise DocFlowStoreError("该对象尚未核准当前知识库归属，请先完成一次同步再删除")
            if item.get("withdrawal_json"):
                return item
            pending_reason = json.dumps({
                "action": "tos_delete_pending",
                "previous_status": item["status"],
                "previous_reason": item.get("reason"),
                "target_json": target_json or item.get("target_json"),
                "requested_at": now,
                "attempts": 0,
            }, ensure_ascii=False, sort_keys=True)
            connection.execute(
                f"""UPDATE docflow_kb_sync_version_objects
                    SET status='pending_delete', withdrawal_json={placeholder}, updated_at={placeholder}
                    WHERE object_key={placeholder}""",
                (pending_reason, now, object_key),
            )
            return {**item, "status": "pending_delete", "withdrawal_json": pending_reason}

    def get_kb_sync_object_by_key(self, object_key: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT * FROM docflow_kb_sync_version_objects WHERE object_key={placeholder}", (object_key,),
            ).fetchone()
        return dict(row) if row else None

    def record_kb_withdrawal_attempt(self, object_key: str, *, error: str | None = None, completed: bool = False) -> None:
        item = self.get_kb_sync_object_by_key(object_key)
        if not item or not item.get("withdrawal_json"):
            return
        withdrawal = json.loads(item["withdrawal_json"])
        withdrawal.update(attempts=withdrawal.get("attempts", 0) + 1,
                          last_attempt_at=datetime.now(timezone.utc).isoformat(), last_error=error)
        if completed:
            withdrawal["completed_at"] = withdrawal["last_attempt_at"]
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            connection.execute(
                f"UPDATE docflow_kb_sync_version_objects SET withdrawal_json={placeholder} WHERE object_key={placeholder}",
                (json.dumps(withdrawal, ensure_ascii=False, sort_keys=True), object_key),
            )

    def clear_completed_kb_withdrawal(self, object_key: str) -> bool:
        """Clear a completed tombstone before the same version is published to a new target."""
        item = self.get_kb_sync_object_by_key(object_key)
        if not item or item.get("status") != "deleted" or not item.get("withdrawal_json"):
            return False
        withdrawal = json.loads(item["withdrawal_json"])
        if not withdrawal.get("completed_at"):
            return False
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"UPDATE docflow_kb_sync_version_objects SET withdrawal_json=NULL, updated_at={placeholder} "
                f"WHERE object_key={placeholder} AND status='deleted'",
                (now, object_key),
            )
        return True

    def resolve_kb_sync_object_delete(self, object_key: str, *, deleted: bool) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT * FROM docflow_kb_sync_version_objects WHERE object_key={placeholder}",
                (object_key,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            if not item.get("withdrawal_json"):
                return item
            pending = json.loads(item["withdrawal_json"])
            if deleted:
                status = "pending_delete"
                reason = "TOS 对象已删除，等待撤回知识库索引"
                pending["tos_deleted_at"] = now
                withdrawal = json.dumps(pending, ensure_ascii=False, sort_keys=True)
            else:
                status = pending.get("previous_status") or "failed"
                reason = pending.get("previous_reason")
                withdrawal = None
            connection.execute(
                f"""UPDATE docflow_kb_sync_version_objects
                    SET status={placeholder}, reason={placeholder}, updated_at={placeholder}, withdrawal_json={placeholder}
                    WHERE object_key={placeholder}""",
                (status, reason, now, withdrawal, object_key),
            )
            return {**item, "status": status, "reason": reason, "withdrawal_json": withdrawal}

    def mark_kb_sync_versions_pending_delete(self, document_id: str, keep_version_id: str) -> int:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            cursor = connection.execute(
                f"""UPDATE docflow_kb_sync_version_objects
                    SET status='pending_delete', reason='人工冲突裁定后移出当前知识库；下一次同步时清理远端版本', updated_at={placeholder}
                    WHERE document_id={placeholder} AND version_id<>{placeholder} AND status<>'deleted'""",
                (now, document_id, keep_version_id),
            )
            return int(cursor.rowcount or 0)

    def start_kb_sync_run(self, run_id: str) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO docflow_kb_sync_runs(run_id, status, started_at) VALUES ({placeholder}, 'running', {placeholder})",
                (run_id, now),
            )

    def finish_kb_sync_run(self, run_id: str, *, status: str, summary: dict[str, Any], error: str | None = None) -> None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                f"""UPDATE docflow_kb_sync_runs SET status={placeholder}, summary_json={placeholder},
                    error={placeholder}, finished_at={placeholder} WHERE run_id={placeholder}""",
                (status, json.dumps(summary, ensure_ascii=False, default=str), error, now, run_id),
            )

    def latest_kb_sync_run(self) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM docflow_kb_sync_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["summary"] = json.loads(item.pop("summary_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            item["summary"] = {}
        return item

    def list_health_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT t.*, c.status AS candidate_status, c.candidate_type, c.score, c.reason AS candidate_reason, c.details_json,
                           c.new_document_id, c.new_version_id, c.matched_document_id, c.matched_version_id,
                           nd.filename AS new_filename, md.filename AS matched_filename,
                           nv.version_number AS new_version_number, mv.version_number AS matched_version_number,
                           (nh.current_version_id=c.new_version_id) AS new_is_current,
                           (mh.current_version_id=c.matched_version_id) AS matched_is_current
                    FROM docflow_health_tasks t
                    JOIN docflow_candidates c ON c.candidate_id=t.candidate_id
                    JOIN docflow_documents nd
                      ON nd.document_id=c.new_document_id AND nd.version_id=c.new_version_id
                    JOIN docflow_documents md
                      ON md.document_id=c.matched_document_id AND md.version_id=c.matched_version_id
                    LEFT JOIN docflow_versions nv
                      ON nv.document_id=c.new_document_id AND nv.version_id=c.new_version_id
                    LEFT JOIN docflow_versions mv
                      ON mv.document_id=c.matched_document_id AND mv.version_id=c.matched_version_id
                    LEFT JOIN docflow_document_heads nh ON nh.document_id=c.new_document_id
                    LEFT JOIN docflow_document_heads mh ON mh.document_id=c.matched_document_id
                    ORDER BY t.updated_at DESC LIMIT {placeholder}""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            try:
                item["decision"] = json.loads(item.pop("decision_json") or "null")
            except (TypeError, json.JSONDecodeError):
                item["decision"] = None
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                item["details"] = {}
        return items

    def object_reference_count(
        self,
        tos_uri: str,
        *,
        excluding: set[tuple[str, str]] | None = None,
        active_only: bool = False,
    ) -> int:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        excluding = excluding or set()
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT d.document_id, d.version_id, s.status, s.reason
                    FROM docflow_documents d
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=d.document_id AND s.version_id=d.version_id
                    WHERE d.tos_uri={placeholder}""",
                (tos_uri,),
            ).fetchall()
        active_statuses = {"active", "processed", "pending_review", "pending_delete"}
        return sum(
            1 for row in rows
            if (row["document_id"], row["version_id"]) not in excluding
            and (
                (row["status"] or "active") in active_statuses
                or (not active_only and (row["status"] or "active") == "deleted"
                    and not str(row["reason"] or "").startswith("用户从录入记录中删除"))
            )
        )

    def content_reference_count(
        self,
        content_sha256: str,
        *,
        excluding: set[tuple[str, str]] | None = None,
    ) -> int:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        excluding = excluding or set()
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT d.document_id, d.version_id, s.status, s.reason
                    FROM docflow_documents d
                    LEFT JOIN docflow_record_states s
                      ON s.document_id=d.document_id AND s.version_id=d.version_id
                    WHERE d.content_sha256={placeholder}""",
                (content_sha256,),
            ).fetchall()
        return sum(
            1 for row in rows
            if (row["document_id"], row["version_id"]) not in excluding
            and (
                (row["status"] or "active") in {"active", "processed", "pending_review", "pending_delete"}
                or ((row["status"] or "active") == "deleted" and row["reason"] != "用户从录入记录中删除")
            )
        )

    def mark_purged(self, document_id: str, version_id: str, *, reason: str | None = None) -> None:
        self.set_record_state(document_id, version_id, "purged", reason=reason)

    def record_state(self, document_id: str, version_id: str) -> dict[str, Any] | None:
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT * FROM docflow_record_states WHERE document_id={placeholder} AND version_id={placeholder}",
                (document_id, version_id),
            ).fetchone()
        return dict(row) if row else None

    def list_candidates(
        self,
        *,
        candidate_id: str | None = None,
        document_id: str | None = None,
        version_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        conditions: list[str] = []
        params: list[Any] = []
        if candidate_id:
            conditions.append(f"c.candidate_id={placeholder}")
            params.append(candidate_id)
        if document_id:
            conditions.append(f"(c.new_document_id={placeholder} OR c.matched_document_id={placeholder})")
            params.extend((document_id, document_id))
        if version_id:
            conditions.append(f"(c.new_version_id={placeholder} OR c.matched_version_id={placeholder})")
            params.extend((version_id, version_id))
        if status:
            conditions.append(f"c.status={placeholder}")
            params.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT c.*, ht.status AS health_status, ht.reason AS health_reason,
                           nd.filename AS new_filename, md.filename AS matched_filename,
                           nv.version_number AS new_version_number,
                           mv.version_number AS matched_version_number
                    FROM docflow_candidates c
                    JOIN docflow_documents nd
                      ON nd.document_id=c.new_document_id AND nd.version_id=c.new_version_id
                    JOIN docflow_documents md
                      ON md.document_id=c.matched_document_id AND md.version_id=c.matched_version_id
                    LEFT JOIN docflow_versions nv
                      ON nv.document_id=c.new_document_id AND nv.version_id=c.new_version_id
                    LEFT JOIN docflow_versions mv
                      ON mv.document_id=c.matched_document_id AND mv.version_id=c.matched_version_id
                    LEFT JOIN docflow_health_tasks ht ON ht.candidate_id=c.candidate_id
                    {where}
                    ORDER BY c.created_at DESC
                    LIMIT {placeholder}""",
                params,
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                item["details"] = {}
            items.append(item)
        return items

    def resolve_exact_duplicate_candidates(self, *, limit: int = 500) -> int:
        pending = self.list_candidates(status="pending", limit=limit)
        resolved = 0
        for candidate in pending:
            if candidate["candidate_type"] != "exact_duplicate":
                continue
            new_state = self.record_state(candidate["new_document_id"], candidate["new_version_id"])
            matched_state = self.record_state(candidate["matched_document_id"], candidate["matched_version_id"])
            if new_state and new_state.get("status") != "active":
                continue
            if matched_state and matched_state.get("status") != "active":
                continue
            self.decide_candidate(candidate["candidate_id"], "confirmed")
            resolved += 1
        return resolved

    def decide_candidate(self, candidate_id: str, decision: str) -> dict[str, Any]:
        if decision not in {"confirmed", "rejected"}:
            raise DocFlowStoreError("候选决定必须是 confirmed 或 rejected")
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT * FROM docflow_candidates WHERE candidate_id={placeholder}",
                (candidate_id,),
            ).fetchone()
            if not row:
                raise DocFlowStoreError("找不到该候选记录")
            candidate = dict(row)
            if candidate["status"] != "pending":
                if candidate["status"] == decision:
                    return next(item for item in self.list_candidates(limit=500) if item["candidate_id"] == candidate_id)
                raise DocFlowStoreError("该候选已处理，不能覆盖审核结果")
            updated = connection.execute(
                f"UPDATE docflow_candidates SET status={placeholder}, decided_at={placeholder} WHERE candidate_id={placeholder} AND status='pending'",
                (decision, now, candidate_id),
            )
            if updated.rowcount != 1:
                raise DocFlowStoreError("候选审核状态已变化，请刷新后重试")
            if decision == "confirmed":
                try:
                    details = json.loads(candidate["details_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    details = {}
                placements = details.get("placements") or []
                relation_rows = []
                if placements:
                    for index, item in enumerate(placements):
                        relation_rows.append({
                            "identity_key": item["identity_key"],
                            "media_id": item.get("media_id"),
                            "new_placement_record_id": item.get("new_placement_record_id"),
                            "matched_placement_record_id": item.get("matched_placement_record_id"),
                            "index": index,
                        })
                else:
                    doc_row = connection.execute(
                        f"""SELECT content_sha256, media_id FROM docflow_documents
                            WHERE document_id={placeholder} AND version_id={placeholder}""",
                        (candidate["new_document_id"], candidate["new_version_id"]),
                    ).fetchone()
                    doc = dict(doc_row) if doc_row else {}
                    relation_rows.append({
                        "identity_key": f"sha256:{doc.get('content_sha256') or candidate_id}",
                        "media_id": doc.get("media_id"),
                        "new_placement_record_id": None,
                        "matched_placement_record_id": None,
                        "index": 0,
                    })
                for item in relation_rows:
                    relation_id = "relation_" + hashlib.sha256(
                        f"{candidate_id}:{item['index']}".encode("utf-8")
                    ).hexdigest()[:32]
                    connection.execute(
                        f"""INSERT INTO docflow_relations(
                            relation_id, candidate_id, identity_key, media_id,
                            new_document_id, new_version_id,
                            matched_document_id, matched_version_id,
                            new_placement_record_id, matched_placement_record_id,
                            relation_type, created_at
                        ) VALUES ({', '.join([placeholder] * 12)})""",
                        (
                            relation_id, candidate_id, item["identity_key"], item.get("media_id"),
                            candidate["new_document_id"], candidate["new_version_id"],
                            candidate["matched_document_id"], candidate["matched_version_id"],
                            item.get("new_placement_record_id"), item.get("matched_placement_record_id"),
                            candidate["candidate_type"], now,
                        ),
                    )
        return next(item for item in self.list_candidates(limit=500) if item["candidate_id"] == candidate_id)

    def list_relationships(
        self,
        *,
        document_id: str | None = None,
        media_id: str | None = None,
        placement_record_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        conditions: list[str] = []
        params: list[Any] = []
        if document_id:
            conditions.append(f"(r.new_document_id={placeholder} OR r.matched_document_id={placeholder})")
            params.extend((document_id, document_id))
        if media_id:
            conditions.append(f"r.media_id={placeholder}")
            params.append(media_id)
        if placement_record_id:
            conditions.append(
                f"(r.new_placement_record_id={placeholder} OR r.matched_placement_record_id={placeholder})"
            )
            params.extend((placement_record_id, placement_record_id))
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        params.append(limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT r.*, nd.filename AS new_filename, md.filename AS matched_filename,
                           np.placement_name AS new_placement_name,
                           mp.placement_name AS matched_placement_name,
                           np.field_sources AS new_field_sources,
                           mp.field_sources AS matched_field_sources,
                           c.details_json
                    FROM docflow_relations r
                    JOIN docflow_candidates c ON c.candidate_id=r.candidate_id AND c.status='confirmed'
                    JOIN docflow_documents nd
                      ON nd.document_id=r.new_document_id AND nd.version_id=r.new_version_id
                    JOIN docflow_documents md
                      ON md.document_id=r.matched_document_id AND md.version_id=r.matched_version_id
                    LEFT JOIN docflow_placements np ON np.placement_record_id=r.new_placement_record_id
                    LEFT JOIN docflow_placements mp ON mp.placement_record_id=r.matched_placement_record_id
                    {where}
                    ORDER BY r.created_at DESC
                    LIMIT {placeholder}""",
                params,
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            for field in ("new_field_sources", "matched_field_sources", "details_json"):
                raw = item.pop(field, None)
                try:
                    item[field.removesuffix("_json")] = json.loads(raw or "{}")
                except (TypeError, json.JSONDecodeError):
                    item[field.removesuffix("_json")] = {}
            items.append(item)
        return items

    def list_jobs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        search: str | None = None,
        route_target: str | None = None,
        status: str | None = None,
        extraction_status: str | None = None,
        processing_status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        job_ids: list[str] | None = None,
        include_terminal: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        conditions: list[str] = []
        params: list[Any] = []
        if search:
            conditions.append(f"(d.filename LIKE {placeholder} OR j.document_id LIKE {placeholder} OR d.media_id LIKE {placeholder})")
            params.extend((f"%{search}%", f"%{search}%", f"%{search}%"))
        if route_target:
            conditions.append(f"j.route_json LIKE {placeholder}")
            params.append(f'%"{route_target}"%')
        if status:
            if status == "terminal":
                conditions.append("COALESCE(s.status, 'active') IN ('pending_delete', 'deleted', 'purged')")
            elif status == "pending_delete":
                conditions.append(f"COALESCE(s.status, 'active')={placeholder}")
                params.append(status)
            else:
                conditions.append(f"COALESCE(s.status, 'active')={placeholder}")
                params.append(status)
        elif not include_terminal:
            conditions.append("COALESCE(s.status, 'active') NOT IN ('pending_delete', 'deleted', 'purged')")
        if extraction_status:
            conditions.append(f"j.extraction_status={placeholder}")
            params.append(extraction_status)
        if processing_status:
            status_predicates = {
                "extraction_succeeded": f"j.extraction_status={placeholder}",
                "extraction_failed": f"j.extraction_status IN ({placeholder}, {placeholder})",
                "web_failed": f"j.web_research_status IN ({placeholder}, {placeholder}, {placeholder})",
                "tos_uploaded": f"d.tos_upload_status={placeholder}",
                "tos_failed": f"d.tos_upload_status={placeholder}",
            }
            predicate = status_predicates.get(processing_status)
            if not predicate:
                raise DocFlowStoreError("无效的处理状态筛选")
            conditions.append(f"({predicate})")
            params.extend({
                "extraction_succeeded": ("succeeded",),
                "extraction_failed": ("failed", "llm_failed"),
                "web_failed": ("failed", "llm_failed", "llm_unavailable"),
                "tos_uploaded": ("uploaded",),
                "tos_failed": ("failed",),
            }[processing_status])
        if created_from:
            conditions.append(f"substr(j.created_at, 1, 10)>={placeholder}")
            params.append(created_from)
        if created_to:
            conditions.append(f"substr(j.created_at, 1, 10)<={placeholder}")
            params.append(created_to)
        if job_ids is not None:
            if not job_ids:
                return [], 0
            conditions.append(f"j.job_id IN ({', '.join([placeholder] * len(job_ids))})")
            params.extend(job_ids)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._connect() as connection:
            total_row = connection.execute(
                f"""SELECT count(*) AS total
                    FROM docflow_jobs j
                    JOIN docflow_documents d ON d.document_id=j.document_id AND d.version_id=j.version_id
                    LEFT JOIN docflow_record_states s ON s.document_id=j.document_id AND s.version_id=j.version_id
                    {where}""",
                params,
            ).fetchone()
            total = total_row[0] if self.dialect == "sqlite" else total_row["total"]
            rows = connection.execute(
                f"""SELECT j.job_id, j.document_id, j.version_id, j.route_json,
                           j.extraction_status, j.extraction_fields, j.web_research_status, j.web_supplement_fields,
                           j.supplement_json, j.archive_path, j.created_at,
                           d.filename, d.media_id, d.content_sha256, d.tos_upload_status, d.tos_uri,
                           d.media_package_status, d.media_package_uri,
                           m.media_name, v.version_number, v.parent_version_id,
                           v.restored_from_version_id, h.current_version_id,
                           COALESCE(s.status, 'active') AS record_state, s.reason AS record_state_reason,
                           s.delete_after, s.purge_after
                    FROM docflow_jobs j
                    JOIN docflow_documents d
                      ON d.document_id = j.document_id AND d.version_id = j.version_id
                    LEFT JOIN docflow_media m ON m.media_id = d.media_id
                    LEFT JOIN docflow_versions v
                      ON v.document_id=j.document_id AND v.version_id=j.version_id
                    LEFT JOIN docflow_document_heads h ON h.document_id=j.document_id
                    LEFT JOIN docflow_record_states s ON s.document_id=j.document_id AND s.version_id=j.version_id
                    {where}
                    ORDER BY j.created_at DESC
                    LIMIT {placeholder} OFFSET {placeholder}""",
                (*params, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            for key in ("route_json", "extraction_fields", "web_supplement_fields", "supplement_json"):
                raw = item.pop(key, None)
                try:
                    item[key.removesuffix("_json") if key == "route_json" else key] = json.loads(raw or ("{}" if key == "route_json" else "[]"))
                except (TypeError, json.JSONDecodeError):
                    item[key.removesuffix("_json") if key == "route_json" else key] = {} if key == "route_json" else []
            route = item.pop("route", {})
            item["route_targets"] = route.get("targets", []) if isinstance(route, dict) else []
            current_version_id = item.pop("current_version_id", None)
            item["is_current"] = current_version_id == item["version_id"]
            item["archive_url"] = (
                f"/api/docflow/jobs/{item['job_id']}/archive"
                if (item.get("archive_path") or item.get("media_package_uri")) and item.get("record_state") != "purged" else None
            )
            item["candidates"] = self.list_candidates(
                document_id=item["document_id"],
                version_id=item["version_id"],
            )
            items.append(item)

        if items:
            pairs = [(item["document_id"], item["version_id"]) for item in items]
            pair_sql = ", ".join(f"({placeholder}, {placeholder})" for _ in pairs)
            pair_values = [value for pair in pairs for value in pair]
            with self._connect() as connection:
                placement_rows = connection.execute(
                    f"""SELECT * FROM docflow_placements
                        WHERE (source_document_id, source_version_id) IN ({pair_sql})
                        ORDER BY created_at, placement_record_id""",
                    pair_values,
                ).fetchall()
            fields_by_version: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for placement_row in placement_rows:
                placement = dict(placement_row)
                try:
                    sources = json.loads(placement.get("field_sources") or "{}")
                except (TypeError, json.JSONDecodeError):
                    sources = {}
                placement_name = placement.get(DB_COLUMNS["placement_name"])
                version_key = (placement["source_document_id"], placement["source_version_id"])
                for field in PLACEMENT_FIELDS:
                    source = sources.get(field)
                    if not isinstance(source, dict) or source.get("kind") != "uploaded_file":
                        continue
                    value = placement.get(DB_COLUMNS[field])
                    evidence = source.get("evidence")
                    if value is None or not evidence:
                        continue
                    fields_by_version.setdefault(version_key, []).append({
                        "field": field,
                        "value": value,
                        "evidence": evidence,
                        "placement_name": placement_name,
                    })
            for item in items:
                version_key = (item["document_id"], item["version_id"])
                known = {
                    (field.get("field"), str(field.get("value")), field.get("evidence"), field.get("placement_name"))
                    for field in item["extraction_fields"]
                }
                for field in fields_by_version.get(version_key, []):
                    key = (field["field"], str(field["value"]), field["evidence"], field["placement_name"])
                    if key not in known:
                        item["extraction_fields"].append(field)
                        known.add(key)
        return items, int(total or 0)

    def physically_delete_terminal_versions(
        self,
        versions: set[tuple[str, str]],
        *,
        validate_only: bool = False,
    ) -> dict[str, int]:
        if not versions:
            return {"versions": 0, "documents": 0}
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            target_versions = set(versions)
            for document_id, version_id in versions:
                state = connection.execute(
                    f"SELECT status FROM docflow_record_states WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                ).fetchone()
                state_value = (state[0] if self.dialect == "sqlite" else state["status"]) if state else None
                if state_value not in {"pending_delete", "deleted", "purged"}:
                    raise DocFlowStoreError("只有待删除或已删除的记录可以彻底删除")
                children = connection.execute(
                    f"""SELECT version_id FROM docflow_versions
                        WHERE document_id={placeholder}
                          AND (parent_version_id={placeholder} OR restored_from_version_id={placeholder})""",
                    (document_id, version_id, version_id),
                ).fetchall()
                if any(
                    (document_id, row[0] if self.dialect == "sqlite" else row["version_id"]) not in target_versions
                    for row in children
                ):
                    raise DocFlowStoreError(f"版本 {version_id} 仍被后续版本引用，不能彻底删除版本历史")
            if validate_only:
                return {"versions": len(versions), "documents": 0}

            def version_order(pair: tuple[str, str]) -> int:
                row = connection.execute(
                    f"SELECT version_number FROM docflow_versions WHERE document_id={placeholder} AND version_id={placeholder}",
                    pair,
                ).fetchone()
                return int(row[0]) if row else 0

            ordered_versions = sorted(versions, key=lambda pair: (pair[0], -version_order(pair)))
            for document_id, version_id in ordered_versions:
                candidate_rows = connection.execute(
                    f"""SELECT candidate_id FROM docflow_candidates
                        WHERE (new_document_id={placeholder} AND new_version_id={placeholder})
                           OR (matched_document_id={placeholder} AND matched_version_id={placeholder})""",
                    (document_id, version_id, document_id, version_id),
                ).fetchall()
                candidate_ids = [row[0] for row in candidate_rows]
                if candidate_ids:
                    marks = ", ".join([placeholder] * len(candidate_ids))
                    connection.execute(f"DELETE FROM docflow_relations WHERE candidate_id IN ({marks})", candidate_ids)
                    connection.execute(f"DELETE FROM docflow_health_tasks WHERE candidate_id IN ({marks})", candidate_ids)
                    connection.execute(f"DELETE FROM docflow_candidates WHERE candidate_id IN ({marks})", candidate_ids)
                connection.execute(
                    f"DELETE FROM docflow_placements WHERE source_document_id={placeholder} AND source_version_id={placeholder}",
                    (document_id, version_id),
                )
                connection.execute(
                    f"DELETE FROM docflow_record_states WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                )
                connection.execute(
                    f"DELETE FROM docflow_jobs WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                )
                connection.execute(
                    f"DELETE FROM docflow_media_claims WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                )
                head = connection.execute(
                    f"SELECT current_version_id FROM docflow_document_heads WHERE document_id={placeholder}",
                    (document_id,),
                ).fetchone()
                head_version_id = (head[0] if self.dialect == "sqlite" else head["current_version_id"]) if head else None
                if head_version_id == version_id:
                    replacement = connection.execute(
                        f"""SELECT v.version_id FROM docflow_versions v
                            LEFT JOIN docflow_record_states s
                              ON s.document_id=v.document_id AND s.version_id=v.version_id
                            WHERE v.document_id={placeholder} AND v.version_id<>{placeholder}
                              AND COALESCE(s.status, 'active') NOT IN ('deleted', 'purged', 'pending_delete', 'processed')
                            ORDER BY v.version_number DESC LIMIT 1""",
                        (document_id, version_id),
                    ).fetchone()
                    if replacement:
                        connection.execute(
                            f"UPDATE docflow_document_heads SET current_version_id={placeholder} WHERE document_id={placeholder}",
                            (replacement[0] if self.dialect == "sqlite" else replacement["version_id"], document_id),
                        )
                    else:
                        connection.execute(
                            f"DELETE FROM docflow_document_heads WHERE document_id={placeholder}",
                            (document_id,),
                        )
                connection.execute(
                    f"DELETE FROM docflow_versions WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                )
                connection.execute(
                    f"DELETE FROM docflow_documents WHERE document_id={placeholder} AND version_id={placeholder}",
                    (document_id, version_id),
                )
            document_ids = {document_id for document_id, _ in versions}
            removed_documents = 0
            for document_id in document_ids:
                remaining = connection.execute(
                    f"SELECT 1 FROM docflow_versions WHERE document_id={placeholder} LIMIT 1",
                    (document_id,),
                ).fetchone()
                if not remaining:
                    connection.execute(
                        f"DELETE FROM docflow_document_heads WHERE document_id={placeholder}",
                        (document_id,),
                    )
                    removed_documents += 1
        return {"versions": len(versions), "documents": removed_documents}


def media_id_is_valid(value: str) -> bool:
    return bool(INTERNAL_ID_RE.fullmatch(value.strip()))
