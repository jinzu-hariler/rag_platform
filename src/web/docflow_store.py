from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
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


class DocFlowStoreError(RuntimeError):
    pass


def _default_database_url() -> tuple[str, str] | None:
    target = os.environ.get("DOCFLOW_DATABASE_URL", "").strip()
    admin = os.environ.get("RAG_DATABASE_URL", "").strip()
    if target:
        if not target.startswith(("postgresql://", "postgres://")):
            return target, admin
        return target, admin or target
    if not admin.startswith(("postgresql://", "postgres://")):
        return None
    database_name = os.environ.get("DOCFLOW_DATABASE_NAME", "docflow").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", database_name):
        raise DocFlowStoreError("DOCFLOW_DATABASE_NAME 只能包含字母、数字、下划线和连字符")
    parsed = urlsplit(admin)
    target = urlunsplit((parsed.scheme, parsed.netloc, f"/{database_name}", parsed.query, parsed.fragment))
    return target, admin


def _ensure_database(target_url: str, admin_url: str) -> None:
    if not target_url.startswith(("postgresql://", "postgres://")):
        return
    from psycopg import connect, sql

    target_name = urlsplit(target_url).path.lstrip("/").split("/", 1)[0]
    admin_name = urlsplit(admin_url).path.lstrip("/").split("/", 1)[0]
    if not target_name or target_name == admin_name:
        raise DocFlowStoreError("DOCFLOW_DATABASE_URL 必须指向独立的 docflow 数据库")
    try:
        with connect(admin_url, connect_timeout=8, autocommit=True) as connection:
            exists = connection.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (target_name,)
            ).fetchone()
            if not exists:
                connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_name)))
    except Exception as exc:
        raise DocFlowStoreError(f"无法创建 DocFlow PostgreSQL 数据库：{type(exc).__name__}") from exc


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
            created_at TEXT NOT NULL,
            PRIMARY KEY (document_id, version_id)
        );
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
            archive_path TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(document_id, version_id)
                REFERENCES docflow_documents(document_id, version_id)
        );
        CREATE INDEX IF NOT EXISTS idx_docflow_jobs_document
            ON docflow_jobs(document_id, created_at DESC);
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

    @property
    def database_name(self) -> str:
        if self.dialect == "sqlite":
            return str(self.sqlite_path)
        return urlsplit(self.database_url).path.lstrip("/").split("/", 1)[0] or "docflow"

    @classmethod
    def from_environment(cls) -> "DocFlowStore | None":
        configured = _default_database_url()
        if not configured:
            return None
        target_url, admin_url = configured
        _ensure_database(target_url, admin_url)
        return cls(target_url)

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
                    ("docflow", 1, datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
        except Exception as exc:
            raise DocFlowStoreError(f"无法初始化 DocFlow PostgreSQL schema：{type(exc).__name__}") from exc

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
                ("docflow", 1, datetime.now(timezone.utc).isoformat(timespec="seconds")),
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
        placeholders = ", ".join("?" if self.dialect == "sqlite" else "%s" for _ in range(11))
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_documents(
                    document_id, version_id, filename, content_sha256, media_id,
                    route_targets, extraction_status, web_research_status,
                    tos_upload_status, tos_uri, created_at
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
                    tos_uri=COALESCE(excluded.tos_uri, docflow_documents.tos_uri)""",
                (
                    record["document_id"], record["version_id"], record["filename"],
                    record["content_sha256"], record.get("media_id"),
                    json.dumps(record["route_targets"]), record["extraction_status"],
                    record["web_research_status"], record["tos_upload_status"],
                    record.get("tos_uri"), record["created_at"],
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
            "supplement_json", "archive_path", "created_at",
        )
        placeholders = ", ".join("?" if self.dialect == "sqlite" else "%s" for _ in names)
        values = [
            record["job_id"], record["document_id"], record["version_id"],
            json.dumps(record["route"], ensure_ascii=False), record["extraction_status"],
            json.dumps(record["extraction_fields"], ensure_ascii=False), record["web_research_status"],
            json.dumps(record["web_supplement_fields"], ensure_ascii=False),
            json.dumps(record["supplement_json"], ensure_ascii=False), record.get("archive_path"), record["created_at"],
        ]
        with self._connect() as connection:
            connection.execute(
                f"""INSERT INTO docflow_jobs ({', '.join(names)}) VALUES ({placeholders})
                ON CONFLICT(job_id) DO NOTHING""",
                values,
            )

    def list_jobs(self, *, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        placeholder = "?" if self.dialect == "sqlite" else "%s"
        with self._connect() as connection:
            total_row = connection.execute("SELECT count(*) AS total FROM docflow_jobs").fetchone()
            total = total_row[0] if self.dialect == "sqlite" else total_row["total"]
            rows = connection.execute(
                f"""SELECT j.job_id, j.document_id, j.version_id, j.route_json,
                           j.extraction_status, j.extraction_fields, j.web_research_status, j.web_supplement_fields,
                           j.supplement_json, j.archive_path, j.created_at,
                           d.filename, d.media_id, d.tos_upload_status, d.tos_uri,
                           m.media_name
                    FROM docflow_jobs j
                    JOIN docflow_documents d
                      ON d.document_id = j.document_id AND d.version_id = j.version_id
                    LEFT JOIN docflow_media m ON m.media_id = d.media_id
                    ORDER BY j.created_at DESC
                    LIMIT {placeholder} OFFSET {placeholder}""",
                (limit, offset),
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
            item["archive_url"] = f"/api/docflow/media/{item['media_id']}/download" if item.get("archive_path") and item.get("media_id") else None
            items.append(item)
        return items, int(total or 0)


def media_id_is_valid(value: str) -> bool:
    return bool(INTERNAL_ID_RE.fullmatch(value.strip()))
