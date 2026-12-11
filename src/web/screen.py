from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import tempfile
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from web.file_management import router as file_router, archive_response
from web.file_library import router as library_router
from web.knowledge_import import router as knowledge_import_router
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rag_agent.catalog import ConcurrentModificationError, DocumentNotFoundError, LocalDocumentCatalog
from rag_agent.document_identity import IdentityChoiceRequired, plan_upload, save_upload
from rag_agent.llm import ModelConfigurationError, OpenAICompatibleClient, load_env_file
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore
from rag_agent.knowledge_health import needs_health_scan
from rag_agent.volcengine import KnowledgeBaseConfig, KnowledgeBaseOperationPlanner
from rag_agent.workflow import (
    _document_labels, process_changed_documents, refresh_document_labels,
    repair_claim_duplicate_labels,
)
from web.docflow import (
    MAX_UPLOAD_BYTES,
    DocFlowDuplicateError,
    DocFlowError,
    DocFlowProcessor,
    _docflow_text_client,
    friendly_docflow_error,
    tos_console_url,
)
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncError
from web.docflow_store import DocFlowStore, DocFlowStoreError
from web.processing_runs import ProcessingRuns
from web.tos_storage import router as tos_router, same_origin
from web.upload_recovery import restore_cloud_assets
from web.knowledge_cloud import router as knowledge_cloud_router
from web.knowledge_status import publication_status
from web.knowledge_input import knowledge_filename, knowledge_text
from web.claims import router as claims_router
from rag_agent.runtime import default_database, runtime_directory
from web.library_originals import OriginalObject, delete_originals, document_original_lock


WEB_ROOT = Path(__file__).resolve().parent
DEFAULT_ROOT = runtime_directory() / "imports"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
LABEL_ZH = {
    "normal": "正常",
    "conflict": "冲突",
    "duplicate": "重复",
    "superseded": "已被更替",
    "scan_error": "扫描失败",
    "unscanned": "未扫描",
    "to_delete": "待删除",
    "pending_review": "待人工审批",
    "claim_review": "待人工审批",
}
_DOCFLOW_UPLOADS_LOCK = threading.Lock()
_DOCFLOW_UPLOADS_INFLIGHT: set[str] = set()


def _reserve_docflow_upload(
    content: bytes,
) -> str:
    content_hash = hashlib.sha256(content).hexdigest()
    with _DOCFLOW_UPLOADS_LOCK:
        if content_hash in _DOCFLOW_UPLOADS_INFLIGHT:
            raise DocFlowDuplicateError("该文件正在处理中，请勿重复提交。")
        _DOCFLOW_UPLOADS_INFLIGHT.add(content_hash)
    return content_hash


def _release_docflow_upload(content_hash: str | None) -> None:
    if content_hash:
        with _DOCFLOW_UPLOADS_LOCK:
            _DOCFLOW_UPLOADS_INFLIGHT.discard(content_hash)


def _clean_filter(value: str | None) -> str | None:
    """Treat browser clearable-control sentinels as an empty filter."""

    if value is None or value.strip().casefold() in {"", "null", "undefined"}:
        return None
    return value


class UploadIdentityDecision(BaseModel):
    independent: bool = False
    document_id: str | None = None
    expected_version_id: str | None = None


class DocumentPayload(BaseModel):
    relative_path: str = Field(min_length=1, max_length=500)
    content: str = Field(default="")
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentUpdate(BaseModel):
    content: str
    metadata: dict[str, Any] | None = None


class ReviewDecision(BaseModel):
    decision: str = "dismiss"
    label: str | None = None


class ClaimReviewPayload(BaseModel):
    reason: str = Field(default="人工核验请求", max_length=500)


class RollbackPayload(BaseModel):
    version: int = Field(ge=1)


class DocFlowRollbackPayload(BaseModel):
    target_version_id: str = Field(min_length=1, max_length=160)


class DocFlowTextContentPayload(BaseModel):
    content: str = Field(max_length=20_000_000)


class DocFlowCandidateDecision(BaseModel):
    decision: str


class DocFlowHealthDecision(BaseModel):
    preferred_document_id: str = ""
    preferred_version_id: str = ""
    decision: str = "keep"


class DocFlowRecordDeletePayload(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=100)


class DocumentScanPayload(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=500)


def _normalize_document_path(value: str) -> str:
    """Give UI-created documents a Markdown extension when omitted."""

    normalized = value.strip().replace("\\", "/")
    if not normalized:
        raise ValueError("文件名不能为空")
    path = Path(normalized)
    if not path.suffix:
        normalized += ".md"
    return normalized


def category_for(name: str) -> str:
    known = (
        "行业新闻",
        "广告行业标准与技术",
        "中文品牌案例",
        "市场研究",
        "户外媒体测量",
        "学术方法",
    )
    for prefix in known:
        if name.startswith(prefix):
            return prefix
    return "其他"


def _document_json(
    record: Any,
    *,
    content: str | None = None,
    has_conflict_review: bool | None = None,
) -> dict[str, Any]:
    metadata = dict(record.metadata)
    label_keys = list(metadata.get("maintenance_labels", []))
    if "duplicate" in label_keys and metadata.get("maintenance_status") == "normal":
        metadata["maintenance_status"] = "duplicate"
        metadata["maintenance_gate"] = "blocked"
    if has_conflict_review is False:
        if metadata.get("maintenance_status") == "pending_review":
            waiting = bool(metadata.get("maintenance_run_id"))
            metadata["maintenance_status"] = "unscanned" if waiting else "normal"
            metadata["maintenance_gate"] = "blocked" if waiting else "ready"
            metadata["pending_review_count"] = 0
            label_keys = [metadata["maintenance_status"]]
        else:
            label_keys = [label for label in label_keys if label not in {"pending_review", "claim_review"}]
    if not label_keys:
        label_keys = {
            "normal": ["normal"],
            "pending_review": ["pending_review"],
            "queued": ["queued"],
            "scan_error": ["scan_error"],
            "duplicate": ["duplicate"],
        }.get(metadata.get("maintenance_status"), ["unscanned"])
    visible_labels = {"normal", "conflict", "duplicate", "superseded", "scan_error", "unscanned", "to_delete", "pending_review", "claim_review"}
    visible_keys = ["pending_review" if label == "claim_review" else label for label in label_keys if label in visible_labels]
    if label_keys and not visible_keys:
        visible_keys = ["normal"]
    metadata["maintenance_label_keys"] = visible_keys
    metadata["maintenance_labels"] = [LABEL_ZH.get(label, label) for label in visible_keys]
    metadata["maintenance_status_display"] = {
        "normal": "正常",
        "conflict": "冲突",
        "duplicate": "重复",
        "superseded": "已被更替",
        "to_delete": "待删除",
        "pending_review": "待人工审批",
        "unscanned": "未扫描",
        "queued": "等待扫描",
        "scan_error": "扫描失败",
    }.get(metadata.get("maintenance_status", "unscanned"), metadata.get("maintenance_status", "未扫描"))
    return {
        "doc_id": record.doc_id,
        "relative_path": record.relative_path,
        "name": record.name,
        "category": metadata.get("category") or category_for(record.name),
        "content_hash": record.content_hash,
        "size_bytes": record.size_bytes,
        "version": record.version,
        "lifecycle": record.lifecycle,
        "metadata": metadata,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "last_seen_at": record.last_seen_at,
        "deleted_at": record.deleted_at,
        **({"content": content} if content is not None else {}),
    }


def _claim_json(
    claim: Any,
    *,
    category: str | None = None,
    document_title: str | None = None,
) -> dict[str, Any]:
    return {
        "claim_id": claim.claim_id,
        "doc_id": claim.doc_id,
        "version_id": claim.version_id,
        "document_title": document_title or "未找到来源文章",
        "category": category,
        "quote": claim.quote,
        "subject": claim.subject,
        "predicate": claim.predicate,
        "object": claim.object,
        "market": claim.market,
        "platform": claim.platform,
        "objective": claim.objective,
        "valid_from": claim.valid_from,
        "valid_to": claim.valid_to,
        "published_at": claim.published_at,
        "authority_level": claim.authority_level,
        "extraction_confidence": claim.extraction_confidence,
        "lifecycle_status": claim.lifecycle_status,
        "verification_status": claim.verification_status,
        "source_chunk_id": claim.source_chunk_id,
        "review_at": claim.review_at,
        "extracted_at": claim.extracted_at,
        "claim_type": claim.claim_type,
        "source_section": claim.source_section,
        "notes": claim.notes,
        "document_lifecycle": claim.document_lifecycle,
    }


def _review_json(detail: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "task_id", "task_type", "candidate_id", "claim_id", "other_claim_id", "proposed_relation",
        "effective_at", "confidence", "reason", "status", "resolution", "created_at",
        "case_id", "case_type", "case_title",
        "resolved_at", "new_doc_id", "old_doc_id", "new_document_title", "old_document_title",
        "new_document_name", "old_document_name", "new_version_id", "old_version_id",
        "new_version_number", "old_version_number", "new_published_at", "old_published_at",
        "new_document_content", "old_document_content", "new_subject", "new_predicate",
        "new_object", "new_quote", "new_market", "old_subject", "old_predicate",
        "old_object", "old_quote", "old_market", "new_valid_from", "new_valid_to",
        "old_valid_from", "old_valid_to", "new_authority_level", "old_authority_level",
        "new_scope", "old_scope", "new_platform", "old_platform", "new_objective", "old_objective",
    )
    return {key: detail.get(key) for key in allowed}


def _is_conflict_review(detail: dict[str, Any]) -> bool:
    return detail.get("task_type") == "relation" and detail.get("proposed_relation") in {
        "contradicts", "supersedes", "needs_review",
    }


def _relation_label(relation: str | None) -> str:
    return {
        "contradicts": "冲突",
        "duplicate": "重复",
        "supersedes": "已被更替",
        "supports": "支持",
        "qualifies": "补充限定",
    }.get(relation or "", relation or "关系")


def _is_placeholder_claim(claim: Any) -> bool:
    return str(getattr(claim, "notes", "")).startswith("系统占位审核项：")


MANUAL_LABELS = {"normal", "conflict", "duplicate", "superseded", "to_delete", "scan_error", "unscanned"}


def _apply_manual_label(catalog: LocalDocumentCatalog, doc_id: str, label: str) -> None:
    if label not in MANUAL_LABELS:
        raise ValueError("不支持的文章标签")
    record = catalog.get(doc_id)
    metadata = {
        **record.metadata,
        "maintenance_labels": [label],
        "maintenance_manual_label": label,
        "maintenance_manual_label_version": record.version,
        "maintenance_gate": "ready" if label not in {"to_delete", "scan_error", "unscanned"} else "blocked",
        "maintenance_status": label,
        "pending_review_count": 0,
    }
    if label != "scan_error":
        metadata.pop("maintenance_error", None)
    catalog.update_metadata(doc_id, metadata)


class _ScanAgent:
    """Load the model client only if an extraction or comparison needs it."""

    def __init__(self, env_file: str | Path | None) -> None:
        self.env_file = env_file
        self.client = None

    def __getattr__(self, name: str) -> Any:
        if self.client is None:
            self.client = OpenAICompatibleClient.from_environment(self.env_file)
        return getattr(self.client, name)

    def extract_claims(self, chunk: str, metadata: dict[str, Any]) -> list[dict[str, Any]]:
        if self.client is None:
            self.client = OpenAICompatibleClient.from_environment(self.env_file)
        text_client, _model, _timeout = _docflow_text_client(
            self.client, fallback_model="deepseek-flash",
        )
        return text_client.extract_claims(chunk, metadata)

    def extract_claim_bundle(
        self, chunk: str, metadata: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        if self.client is None:
            self.client = OpenAICompatibleClient.from_environment(self.env_file)
        text_client, _model, _timeout = _docflow_text_client(
            self.client, fallback_model="deepseek-flash",
        )
        bundle = getattr(text_client, "extract_claim_bundle", None)
        if callable(bundle):
            return bundle(chunk, metadata)
        return text_client.extract_claims(chunk, metadata), {}

    def review_knowledge_article(self, text: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.client is None:
            self.client = OpenAICompatibleClient.from_environment(self.env_file)
        text_client, _model, _timeout = _docflow_text_client(self.client, fallback_model="deepseek-flash")
        return text_client.review_knowledge_article(text, candidates)


class ScreenContext:
    def __init__(self, root: str | Path, db: str | Path | None, env_file: str | Path) -> None:
        load_env_file(env_file)
        root_value = Path(root).expanduser() if root else Path(os.environ.get("RAG_SOURCE_ROOT", DEFAULT_ROOT))
        db_value = (
            db
            or os.environ.get("SCREEN_CATALOG_DB")
            or os.environ.get("RAG_DATABASE_URL")
            or default_database()
        )
        self.root = root_value
        self.db = db_value
        self.env_file = env_file
        self.docflow_store = None
        self.catalog = LocalDocumentCatalog(self.root, self.db)
        self.store = MaintenanceStore(self.catalog.database)
        self.claim_quality_audit = self.store.audit_claim_quality(self.catalog)
        stale_review_documents = set(self.claim_quality_audit.get("review_documents", []))
        if stale_review_documents:
            # Historical relation-classification placeholders must not leave
            # the document list stuck on a pending label after cleanup.
            refresh_document_labels(self.catalog, self.store, stale_review_documents)
        for doc_id in self.claim_quality_audit.get("documents", []):
            record = self.catalog.get(doc_id)
            if record.metadata.get("maintenance_needs_scan") is True:
                continue
            # Any version containing a retracted claim has its extraction marker
            # cleared by the audit and must be scanned again.
            current_version_id = f"{doc_id}:v{record.version}"
            if current_version_id in self.claim_quality_audit.get("reprocess_versions", []):
                self.catalog.update_metadata(
                    doc_id,
                    {
                        **record.metadata,
                        "maintenance_needs_scan": True,
                        "maintenance_labels": ["unscanned"],
                        "maintenance_status": "unscanned",
                        "maintenance_gate": "blocked",
                    },
                )
        self.repaired_claim_duplicate_documents = repair_claim_duplicate_labels(self.catalog, self.store)
        self._scan_state_lock = threading.RLock()
        self._initialize_scan_runs()
        self.reconcile_summary: dict[str, Any] | None = None
        self.cache = RedisCache(
            os.environ.get("SCREEN_REDIS_URL", DEFAULT_REDIS_URL),
            int(os.environ.get("SCREEN_CACHE_TTL_SECONDS", "30")),
            namespace=f"{self.root}:{self.db}",
        )
        self.scan_lock = threading.Lock()
        self.scan_running = False
        self.scan_started_at: str | None = None
        self.scan_result: dict[str, Any] | None = None

    def _initialize_scan_runs(self) -> None:
        with self.catalog.database.connect() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS maintenance_runs (
                    run_id TEXT PRIMARY KEY,
                    run_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    succeeded INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    error TEXT,
                    summary_json TEXT
                )"""
            )
            if connection.dialect == "sqlite":
                columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(maintenance_runs)")
                }
            else:
                columns = {
                    row["column_name"] for row in connection.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'maintenance_runs'"
                    )
                }
            if "summary_json" not in columns:
                connection.execute("ALTER TABLE maintenance_runs ADD COLUMN summary_json TEXT")
            if "phase" not in columns:
                connection.execute("ALTER TABLE maintenance_runs ADD COLUMN phase TEXT")
            if "phase_label" not in columns:
                connection.execute("ALTER TABLE maintenance_runs ADD COLUMN phase_label TEXT")
            if "phase_percent" not in columns:
                connection.execute("ALTER TABLE maintenance_runs ADD COLUMN phase_percent INTEGER NOT NULL DEFAULT 0")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            connection.execute(
                """UPDATE maintenance_runs
                   SET status = 'interrupted', finished_at = ?, updated_at = ?,
                       error = COALESCE(error, '维护服务重启，扫描任务被中断')
                   WHERE status IN ('running', 'finalizing')""",
                (now, now),
            )

    @staticmethod
    def _scan_row_json(row: Any) -> dict[str, Any]:
        if row is None:
            return {
                "run_id": None, "status": "idle", "running": False,
                "total": 0, "completed": 0, "succeeded": 0, "failed": 0,
                "percent": 0, "started_at": None, "updated_at": None,
                "finished_at": None, "error": None, "summary": None,
                "phase": None, "phase_label": None, "phase_percent": 0,
            }
        data = dict(row)
        summary_json = data.pop("summary_json", None)
        try:
            data["summary"] = json.loads(summary_json) if summary_json else None
        except (TypeError, ValueError):
            data["summary"] = None
        total = int(data.get("total") or 0)
        completed = int(data.get("completed") or 0)
        data["running"] = data["status"] in {"running", "finalizing"}
        if data["status"] == "completed":
            data["percent"] = 100
        elif data["running"] and data["run_type"] == "document_scan":
            data["percent"] = min(99, data.get("phase_percent") or 5)
        else:
            data["percent"] = min(99 if data["running"] else 100, round(completed / total * 100, 1)) if total else 0
        return data

    def scan_state(self, run_id: str | None = None) -> dict[str, Any]:
        with self.catalog.database.connect() as connection:
            if run_id:
                row = connection.execute(
                    "SELECT * FROM maintenance_runs WHERE run_id = ?", (run_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM maintenance_runs ORDER BY started_at DESC, run_id DESC LIMIT 1"
                ).fetchone()
        return self._scan_row_json(row)

    def visible_conflict_reviews(self) -> list[dict[str, Any]]:
        """Expose cases for current versions whose maintenance scans finished."""
        cases = [detail for detail in self.store.pending_review_details(limit=100000)
                 if _is_conflict_review(detail)]
        if not cases:
            return []
        comparison_versions = self.comparison_candidate_version_ids()
        records = {item.doc_id: item for item in self.catalog.list(lifecycle="active")}
        run_status: dict[str, str] = {}
        visible = []
        for detail in cases:
            new = records.get(detail["new_doc_id"])
            old = records.get(detail["old_doc_id"])
            if new is None or old is None or new.version != detail["new_version_number"]:
                continue
            if old.doc_id != new.doc_id and old.version != detail["old_version_number"]:
                continue
            old_version_id = f"{old.doc_id}:v{detail['old_version_number']}"
            if (old.doc_id, old_version_id) not in comparison_versions:
                continue
            if (new.metadata.get("maintenance_version") != new.version
                    or new.metadata.get("maintenance_needs_scan") is True
                    or new.metadata.get("maintenance_status") != "pending_review"):
                continue
            run_id = new.metadata.get("maintenance_run_id")
            if run_id:
                if run_id not in run_status:
                    run_status[run_id] = self.scan_state(run_id)["status"]
                if run_status[run_id] not in {"completed", "failed"}:
                    continue
            visible.append(detail)
        return visible

    def small_bucket_version_ids(self) -> set[tuple[str, str]]:
        store = self.docflow_store
        if store is None:
            return set()
        return {
            (item["document_id"], item["version_id"])
            for item in store.list_kb_sync_objects(limit=100000)
            if item.get("status") in {"uploaded", "registered", "succeeded"}
        }

    def comparison_candidate_version_ids(self) -> set[tuple[str, str]]:
        """Include stored versions and both active sides of unresolved reviews."""
        candidates = self.small_bucket_version_ids()
        active_records = {
            item.doc_id: item for item in self.catalog.list(lifecycle="active")
        }
        for record in active_records.values():
            parent = record.metadata.get("parent_version_id")
            if parent and any(version["version_id"] == parent for version in self.catalog.list_versions(record.doc_id)):
                candidates.add((record.doc_id, parent))
        for detail in self.store.pending_review_details(limit=100000):
            for side in ("new", "old"):
                doc_id = detail.get(f"{side}_doc_id")
                version_id = detail.get(f"{side}_version_id")
                version_number = detail.get(f"{side}_version_number")
                record = active_records.get(doc_id)
                if (record is not None and version_id
                        and version_number == record.version
                        and version_id == f"{doc_id}:v{record.version}"):
                    candidates.add((doc_id, version_id))
        preferred_by_title: dict[str, Any] = {}
        for record in active_records.values():
            metadata = record.metadata
            title = str(metadata.get("knowledge_title") or "").strip().casefold()
            if (not title or metadata.get("maintenance_status") != "pending_review"
                    or metadata.get("maintenance_version") != record.version
                    or metadata.get("maintenance_needs_scan") is True):
                continue
            current = preferred_by_title.get(title)
            if current is None or record.updated_at > current.updated_at:
                preferred_by_title[title] = record
        candidates.update(
            (record.doc_id, f"{record.doc_id}:v{record.version}")
            for record in preferred_by_title.values()
        )
        return candidates

    def has_pending_article_peer(self, record: Any) -> bool:
        title = str(record.metadata.get("knowledge_title") or "").strip().casefold()
        if not title:
            return False
        return any(
            other.doc_id != record.doc_id
            and str(other.metadata.get("knowledge_title") or "").strip().casefold() == title
            and other.metadata.get("maintenance_status") == "pending_review"
            and other.metadata.get("maintenance_version") == other.version
            and other.metadata.get("maintenance_needs_scan") is not True
            for other in self.catalog.list(lifecycle="active")
        )

    def _create_scan_run(self, total: int, run_type: str = "full_scan") -> str:
        run_id = "run_" + uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with self.catalog.database.connect() as connection:
            connection.execute(
                """INSERT INTO maintenance_runs
                   (run_id, run_type, status, total, completed, succeeded, failed,
                    started_at, updated_at, finished_at, error)
                   VALUES (?, ?, 'running', ?, 0, 0, 0, ?, ?, NULL, NULL)""",
                (run_id, run_type, total, now, now),
            )
        return run_id

    def _update_scan_run(
        self,
        run_id: str,
        *,
        completed: int | None = None,
        succeeded: int | None = None,
        failed: int | None = None,
        status: str | None = None,
        error: str | None = None,
        summary: dict[str, Any] | None = None,
        phase: str | None = None,
        phase_label: str | None = None,
        phase_percent: int | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        assignments = ["updated_at = ?"]
        values: list[Any] = [now]
        for field, value in (("completed", completed), ("succeeded", succeeded), ("failed", failed), ("status", status)):
            if value is not None:
                assignments.append(f"{field} = ?")
                values.append(value)
        if status in {"completed", "failed", "interrupted"}:
            assignments.append("finished_at = ?")
            values.append(now)
        if error is not None:
            assignments.append("error = ?")
            values.append(error[:1000])
        if summary is not None:
            assignments.append("summary_json = ?")
            values.append(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        for field, value in (("phase", phase), ("phase_label", phase_label), ("phase_percent", phase_percent)):
            if value is not None:
                assignments.append(f"{field} = ?")
                values.append(value)
        values.append(run_id)
        with self.catalog.database.connect() as connection:
            connection.execute(
                f"UPDATE maintenance_runs SET {', '.join(assignments)} WHERE run_id = ?",
                values,
            )

    def count_active_documents(self) -> int:
        """Count scan candidates without writing a misleading queued result."""

        return len(self.catalog.list(lifecycle="active"))

    def purge_expired_documents(self) -> int:
        ttl_days = int(os.environ.get("SCREEN_SOFT_DELETE_TTL_DAYS", "30"))
        return self.catalog.purge_deleted(ttl_days)

    def document_maintenance(self, doc_id: str) -> dict[str, Any]:
        """Return a readable semantic diff for one source document."""

        record = self.catalog.get(doc_id)
        claims = self.store.list_claims(doc_id=doc_id, include_deleted_documents=True, limit=10000)
        items: list[dict[str, Any]] = []
        relation_keys: set[tuple[str, str]] = set()
        for claim in claims:
            for relation in self.store.relations_for(claim.claim_id):
                relation_key = (relation["relation_id"], relation["related_doc_id"])
                if relation_key in relation_keys:
                    continue
                relation_keys.add(relation_key)
                items.append({
                    "kind": "relation",
                    "label": _relation_label(relation.get("relation_type")),
                    "relation": relation.get("relation_type"),
                    "confidence": relation.get("confidence"),
                    "reason": relation.get("reason") or "模型未提供理由",
                    "source_quote": claim.quote,
                    "related_title": relation.get("related_document_title"),
                    "related_quote": relation.get("related_quote"),
                    "related_content": relation.get("related_document_content"),
                })

        # Pending tasks contain the same evidence for unresolved conflicts and
        # duplicates. Merge their human-review state into the semantic diff.
        for detail in self.visible_conflict_reviews():
            if detail.get("new_doc_id") != doc_id and detail.get("old_doc_id") != doc_id:
                continue
            current_is_new = detail.get("new_doc_id") == doc_id
            current_quote = detail.get("new_quote") if current_is_new else detail.get("old_quote")
            related_title = detail.get("old_document_title") if current_is_new else detail.get("new_document_title")
            related_quote = detail.get("old_quote") if current_is_new else detail.get("new_quote")
            relation = detail.get("proposed_relation")
            existing = next(
                (item for item in items
                 if item.get("relation") == relation and item.get("related_title") == related_title
                 and item.get("source_quote") == current_quote),
                None,
            )
            if existing is not None:
                existing["review_status"] = "待人工审批"
                existing["review_reason"] = detail.get("reason") or existing["reason"]
                continue
            items.append({
                "kind": "review",
                "label": _relation_label(relation),
                "relation": relation,
                "confidence": detail.get("confidence"),
                "reason": detail.get("reason") or "模型未提供理由",
                "source_quote": current_quote,
                "related_title": related_title,
                "related_quote": related_quote,
                "related_content": detail.get("old_document_content") if current_is_new
                    else detail.get("new_document_content"),
                "review_status": "待人工审批",
            })
        labels = record.metadata.get("maintenance_labels", [])
        return {
            "document": record.name,
            "labels": [LABEL_ZH.get(label, label) for label in labels],
            "items": items,
        }

    def _queue_scan(
        self,
        *,
        full_scan: bool,
        max_documents: int | None = None,
        document_id: str | None = None,
        document_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if full_scan:
            agent = OpenAICompatibleClient.from_environment(self.env_file)
            agent.test_connection()
        else:
            agent = _ScanAgent(self.env_file)
        selected_ids = document_ids or ({document_id} if document_id else None)
        with self.scan_lock:
            current = self.scan_state()
            if current["running"]:
                return {"mode": "scan_running", "queued": 0, "run_id": current["run_id"]}
            reconciliation = None
            if selected_ids is not None:
                reconciliation = self.catalog.reconcile(selected_ids)
                if reconciliation.missing:
                    raise ValueError("找不到所选文档的原件")
                candidates = list(reconciliation.modified)
                candidates.extend(
                    record for record in reconciliation.unchanged
                    if (needs_health_scan(record)
                        or record.metadata.get("knowledge_raw_tos_status") == "failed"
                        or (selected_ids is not None and self.has_pending_article_peer(record)))
                )
                if not candidates:
                    return {"mode": "already_scanned", "queued": 0, "document_ids": sorted(selected_ids)}
                selected_ids = {record.doc_id for record in candidates}
            elif full_scan:
                candidates = self.catalog.list(lifecycle="active")
            else:
                reconciliation = self.catalog.reconcile()
                candidates = list(reconciliation.changed)
                known_ids = {record.doc_id for record in candidates}
                candidates.extend(
                    record for record in self.catalog.list(lifecycle="active")
                    if record.doc_id not in known_ids
                    and needs_health_scan(record)
                )
            queued = len(candidates)
            if max_documents is not None:
                queued = min(queued, max_documents)
            run_id = self._create_scan_run(
                queued,
                "full_scan" if full_scan else "document_scan" if len(selected_ids or ()) == 1 else "batch_scan" if selected_ids else "incremental_scan",
            )
            self.scan_running = True
            self.scan_started_at = self.scan_state(run_id)["started_at"]
            self.scan_run_id = run_id
            self.scan_completed = 0
            self.scan_succeeded = 0
            self.scan_failed = 0
        scan_errors: list[str] = []

        def on_progress(result: dict[str, Any]) -> None:
            with self._scan_state_lock:
                if result.get("phase") == "stage":
                    self._update_scan_run(
                        run_id,
                        phase=str(result.get("stage") or "processing"),
                        phase_label=str(result.get("label") or "正在处理"),
                        phase_percent=max(0, min(100, int(result.get("percent") or 0))),
                    )
                    return
                if result.get("phase") == "finalizing":
                    self._update_scan_run(
                        run_id, status="finalizing", phase="finalizing",
                        phase_label="正在整理扫描结果", phase_percent=95,
                    )
                    return
                self.scan_completed += 1
                if result.get("error"):
                    self.scan_failed += 1
                    document = result.get("relative_path") or result.get("doc_id") or "未知文档"
                    scan_errors.append(f"{document}: {result['error']}")
                else:
                    self.scan_succeeded += 1
                self._update_scan_run(
                    run_id,
                    completed=self.scan_completed,
                    succeeded=self.scan_succeeded,
                    failed=self.scan_failed,
                    error="；".join(scan_errors) if scan_errors else None,
                )

        def run() -> None:
            try:
                if not selected_ids:
                    self.purge_expired_documents()
                scan_mode = "full_scan" if full_scan else "document_scan" if len(selected_ids or ()) == 1 else "batch_scan" if selected_ids else "incremental_scan"
                self.scan_result = {"mode": scan_mode, "phase": "extracting"}
                config = KnowledgeBaseConfig(
                    project=os.environ.get("VIKING_PROJECT", "FS_RAG"),
                    collection=os.environ.get("VIKING_COLLECTION", "FS_RAG"),
                    tos_bucket=os.environ.get("TOS_BUCKET", "<TODO_TOS_BUCKET>"),
                    tos_prefix=os.environ.get("TOS_PREFIX", "<TODO_TOS_PREFIX>"),
                )
                self.scan_result = process_changed_documents(
                    self.catalog, self.store, agent,
                    KnowledgeBaseOperationPlanner(config), force_all=full_scan,
                    progress_callback=on_progress,
                    max_documents=max_documents,
                    reconcile_relations=full_scan and max_documents is None,
                    document_ids=selected_ids,
                    scan_run_id=run_id,
                    reconciliation=reconciliation,
                    fast_markdown=not full_scan,
                    candidate_version_ids=self.comparison_candidate_version_ids(),
                    stage_callback=(lambda stage, label, percent: on_progress({
                        "phase": "stage", "stage": stage, "label": label, "percent": percent,
                    })) if scan_mode == "document_scan" else None,
                )
                for item in self.scan_result.get("documents", []):
                    extraction = item.get("extraction") or {}
                    if extraction.get("error"):
                        continue
                    try:
                        record = self.catalog.get(item["doc_id"])
                    except (DocumentNotFoundError, KeyError):
                        continue
                    if record.metadata.get("ingest_source") != "docflow_knowledge_base":
                        continue
                    version_id = f"{record.doc_id}:v{record.version}"
                    if record.version != item.get("version", record.version) or record.metadata.get("knowledge_raw_tos_version_id") == version_id:
                        continue
                    if scan_mode == "document_scan":
                        on_progress({"phase": "stage", "stage": "archiving", "label": "正在归档当前版本原件", "percent": 95})
                    source_name = record.metadata.get("knowledge_source_filename") or record.name
                    source_digest = record.metadata.get("knowledge_source_sha256")
                    raw_content = (
                        self.catalog.assets.read(source_digest)
                        if source_digest else self.catalog.read_version(version_id).encode("utf-8")
                    )
                    _archive_knowledge_original(
                        self.catalog, self.cache, source_name, raw_content, record.doc_id, record.version,
                    )
                self.reconcile_summary = self.scan_result.get("reconcile")
                failed = int((self.reconcile_summary or {}).get("failed") or self.scan_failed)
                error = "；".join(scan_errors) if scan_errors else None
                self._update_scan_run(
                    run_id,
                    status="failed" if failed else "completed",
                    completed=self.scan_completed,
                    succeeded=self.scan_succeeded,
                    failed=max(self.scan_failed, failed),
                    summary=self.reconcile_summary,
                    error=error,
                    phase="failed" if failed else "completed",
                    phase_label="扫描失败" if failed else "扫描完成",
                    phase_percent=100,
                )
            except Exception as exc:
                self.scan_result = {
                    "mode": "full_scan_failed" if full_scan else "batch_scan_failed" if document_ids else "incremental_scan_failed",
                    "error": str(exc),
                }
                self._update_scan_run(
                    run_id,
                    status="failed",
                    completed=self.scan_completed,
                    succeeded=self.scan_succeeded,
                    failed=self.scan_failed,
                    error=str(exc),
                )
            finally:
                self.scan_running = False
                self.cache.clear()

        thread_name = "screen-full-scan" if full_scan else "screen-document-scan" if len(selected_ids or ()) == 1 else "screen-batch-scan" if selected_ids else "screen-incremental-scan"
        threading.Thread(target=run, name=thread_name, daemon=True).start()
        mode = "full_scan_queued" if full_scan else "document_scan_queued" if len(selected_ids or ()) == 1 else "batch_scan_queued" if selected_ids else "incremental_scan_queued"
        result = {"mode": mode, "queued": queued, "started_at": self.scan_started_at, "run_id": run_id}
        if document_id:
            result["doc_id"] = document_id
        if selected_ids:
            result["document_ids"] = sorted(selected_ids)
        return result

    def queue_full_scan(self, max_documents: int | None = None) -> dict[str, Any]:
        return self._queue_scan(full_scan=True, max_documents=max_documents)

    def queue_incremental_scan(self) -> dict[str, Any]:
        return self._queue_scan(full_scan=False)

    def queue_document_scan(self, doc_id: str) -> dict[str, Any]:
        result = self.queue_documents_scan({doc_id})
        result["doc_id"] = doc_id
        return result

    def queue_documents_scan(self, doc_ids: set[str]) -> dict[str, Any]:
        if not doc_ids:
            raise ValueError("至少选择一篇活跃文档")
        for doc_id in doc_ids:
            record = self.catalog.get(doc_id)
            if record.lifecycle != "active":
                raise ValueError("只有活跃文档可以扫描")
        return self._queue_scan(full_scan=False, document_ids=doc_ids)

    def check_upload_conflicts(self, doc_id: str) -> dict[str, Any]:
        result = MaintenancePipeline(
            self.catalog, self.store, _ScanAgent(self.env_file),
        ).preflight_knowledge_upload(doc_id)
        self.cache.clear()
        return result

    def ingest_knowledge_upload(self, filename: str, content: bytes, *, parsed_text: str | None = None, **identity) -> dict[str, Any]:
        text = knowledge_text(filename, content) if parsed_text is None else parsed_text
        result = self.ingest_knowledge_markdown(
            knowledge_filename(filename), text, process_now=True,
            original_source=(filename, content),
            **identity,
        )
        if not result.get("reused_existing_version"):
            try:
                extraction = result.get("processing", {}).get("extraction", {})
                if extraction.get("status") == "failed":
                    raise DocFlowError(extraction.get("error") or "事实抽取失败，已保留原件，请重试")
                result["health_check"] = self.check_upload_conflicts(result["document_id"])
            except Exception as exc:
                record = self.catalog.get(result["document_id"])
                if f"{record.doc_id}:v{record.version}" == result["version_id"]:
                    self.catalog.update_metadata(record.doc_id, {
                        "upload_preflight_status": "failed",
                        "maintenance_gate": "blocked", "maintenance_error": friendly_docflow_error(exc),
                    }, expected_version=record.version, merge=True)
                raise
            result["scan"] = {"mode": "upload_preflight", "queued": 0}
            result["knowledge_document"] = _document_json(self.catalog.get(result["document_id"]))
        return result

    def ingest_knowledge_markdown(
        self,
        filename: str,
        content: str,
        *,
        process_now: bool = False,
        original_source: tuple[str, bytes] | None = None,
        version_of_document_id: str | None = None,
        independent: bool = False,
        expected_version_id: str | None = None,
    ) -> dict[str, Any]:
        """Store KB Markdown and optionally return a one-pass preview."""
        safe_name = Path(filename.replace("\\", "/")).name.strip()
        if Path(safe_name).suffix.casefold() not in {".md", ".txt"}:
            raise ValueError("知识库直入仅支持 Markdown 或 TXT 文件")
        _normalize_document_path(safe_name)
        saved = save_upload(self.catalog, safe_name, content, original_source=original_source,
                            version_of_document_id=version_of_document_id, independent=independent,
                            expected_version_id=expected_version_id)
        record = saved["record"]
        metadata = dict(record.metadata)
        if saved["reuse"] and (
            not process_now or saved["reuse"]["version"] != record.version
            or metadata.get("upload_preflight_status") != "failed"
        ):
            version = saved["reuse"]
            return {
                "document_id": record.doc_id, "version_id": version["version_id"], "version_number": version["version"],
                "current_version_id": f"{record.doc_id}:v{record.version}", "is_current": version["version"] == record.version,
                "filename": safe_name, "created_new_version": False, "reused_existing_version": True,
                "record_source": "knowledge_base", "knowledge_document": _document_json(record),
                "reuse_reason": saved["reason"], "route": {"targets": ["knowledge_base"]},
                "processing": {"extraction": {"status": "reused", "method": "existing_version"},
                               "web_research": {"status": "not_applicable"},
                               "tos_upload": {"status": "unchanged", "reason": "复用已有版本，不重复上传云端"}},
                "extracted_fields": [], "scan": {"mode": "reused_existing_version", "queued": 0},
            }
        if process_now:
            try:
                client = _ScanAgent(self.env_file)
                model = (
                    os.environ.get("DOCFLOW_PDF_LLM_MODEL", "").strip()
                    or os.environ.get("OPENAI_EXTRACT_MODEL", "").strip()
                    or os.environ.get("OPENAI_MODEL", "").strip()
                    or "deepseek-flash"
                )
                extraction_error = None
            except Exception as exc:
                client = None
                model = None
                extraction_error = friendly_docflow_error(exc)
        claim_index: dict[str, Any] | None = None
        if process_now and not extraction_error:
            try:
                claim_index = MaintenancePipeline(
                    self.catalog, self.store, client,
                ).prepare_knowledge_index(record.doc_id)
                version_id = f"{record.doc_id}:v{record.version}"
                claims = [
                    claim for claim in self.store.list_claims(doc_id=record.doc_id, limit=10000)
                    if claim.version_id == version_id
                ]
                extracted_fields = [{
                    "field": claim.predicate,
                    "value": f"{claim.subject}：{claim.object}",
                    "evidence": claim.quote,
                    "source_section": claim.source_section,
                    "claim_type": claim.claim_type,
                    "source": "atomic_claim",
                } for claim in claims]
            except Exception as exc:
                extracted_fields = []
                extraction_error = friendly_docflow_error(exc)
        else:
            extracted_fields = []
        if process_now:
            document_result = {
                "doc_id": record.doc_id,
                "version_id": f"{record.doc_id}:v{record.version}",
                "created": 0,
                "skipped": False,
                "extraction_method": f"atomic-claims:{model}" if model else "atomic-claims",
                "extracted_field_count": len(extracted_fields),
                "claim_count": (claim_index or {}).get("claim_count", 0),
                "fast_match_ready": bool((claim_index or {}).get("fast_match_ready")),
                "coverage": {
                    "core_units_total": (claim_index or {}).get("core_units_total", 0),
                    "core_units_covered": (claim_index or {}).get("core_units_covered", 0),
                    "coverage_ratio": (claim_index or {}).get("coverage_ratio", 0.0),
                    "fallback_count": (claim_index or {}).get("fallback_count", 0),
                },
                "error": extraction_error,
            }
            schedule_tos_upload = not extraction_error
            tos_upload = {"status": "uploading", "uri": None, "reason": "原件正在后台上传"}
            if not extraction_error:
                metadata["knowledge_raw_tos_status"] = "uploading"
            else:
                tos_upload = {"status": "skipped", "uri": None, "reason": "知识库抽取失败，未上传原件"}
                metadata["knowledge_raw_tos_status"] = "skipped"
            record = self.catalog.update_metadata(record.doc_id, metadata, expected_version=record.version)
            if schedule_tos_upload:
                self._schedule_knowledge_tos_upload(
                    original_source[0] if original_source else safe_name,
                    original_source[1] if original_source else content.encode("utf-8"),
                    record.doc_id, record.version,
                )
            self.cache.clear()
            scan = {
                "mode": "awaiting_manual_scan", "queued": 0,
                "document_id": record.doc_id,
                "reason": "粗提取失败，请重试" if extraction_error else "粗提取已完成，请手动启动维护扫描",
            }
            extraction = {
                "status": "failed" if extraction_error else "succeeded",
                "method": f"atomic-claims:{model}" if model else "atomic-claims",
                "error": extraction_error,
            }
            knowledge_result = document_result
        else:
            scan = {
                "mode": "awaiting_manual_scan", "queued": 0,
                "document_id": record.doc_id,
                "reason": "文档已保存；维护扫描需手动启动",
            }
            extraction = {
                "status": "queued",
                "method": "knowledge_claim_pipeline",
                "error": None,
            }
            extracted_fields = []
            knowledge_result = None
        return {
            "document_id": record.doc_id,
            "version_id": f"{record.doc_id}:v{record.version}",
            "version_number": record.version,
            "created_new_version": not bool(saved["reuse"]),
            "reprocessed_existing_version": bool(saved["reuse"]),
            "filename": safe_name,
            "record_source": "knowledge_base", "knowledge_document": _document_json(record),
            "relative_path": record.relative_path,
            "route": {"targets": ["knowledge_base"], "confidence": "user_selected", "llm_used": False},
            "processing": {
                "extraction": extraction,
                "web_research": {"status": "not_applicable", "llm_used": False, "reason": None},
                "tos_upload": tos_upload if process_now else {
                    "status": "pending_extraction", "uri": None,
                    "reason": "抽取成功后归档至知识库原件大桶",
                },
            },
            "extracted_fields": extracted_fields,
            "web_supplement_fields": [],
            "supplement_json": None,
            "media_id": None,
            "media_name": None,
            "archive_url": None,
            "archive_path": None,
            "scan": scan,
            **({"knowledge_base": knowledge_result} if knowledge_result is not None else {}),
        }

    def _schedule_knowledge_tos_upload(
        self, filename: str, content: bytes, doc_id: str, version: int,
    ) -> None:
        def upload() -> None:
            try:
                _archive_knowledge_original(self.catalog, self.cache, filename, content, doc_id, version)
            except Exception as exc:
                return

        threading.Thread(
            target=upload, name=f"knowledge-tos-{doc_id[:8]}-v{version}", daemon=True,
        ).start()


def _upload_knowledge_raw_tos(filename: str, content: bytes, document_id: str, version: int) -> dict[str, Any]:
    """Archive a successfully extracted KB source under its isolated raw prefix."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return {"status": "skipped", "uri": None, "reason": "自动化测试默认禁用外部 TOS 写入"}
    required = ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET")
    if any(not os.environ.get(key, "").strip() for key in required):
        return {"status": "skipped", "uri": None, "reason": "TOS 凭据未完整配置"}
    try:
        import tos
    except ImportError:
        return {"status": "unavailable", "uri": None, "reason": "未安装 TOS SDK"}
    bucket = os.environ["TOS_BUCKET"].strip()
    prefix = os.environ.get("DOCFLOW_KB_RAW_PREFIX", "rag-agent").strip("/")
    if not prefix:
        return {"status": "failed", "uri": None, "reason": "DOCFLOW_KB_RAW_PREFIX 不能为空"}
    safe_name = Path(filename.replace("\\", "/")).name
    digest = hashlib.sha256(content).hexdigest()
    key = f"{prefix}/versions/{document_id}/v{version}/{digest}/{safe_name}"
    endpoint = os.environ.get("TOS_ENDPOINT", "tos-cn-beijing.volces.com").removeprefix("https://").removeprefix("http://").rstrip("/")
    region = os.environ.get("TOS_REGION", "cn-beijing")
    uri = f"tos://{bucket}/{urllib.parse.quote(key, safe='/')}"
    try:
        with tempfile.NamedTemporaryFile(prefix="knowledge-raw-", suffix=Path(safe_name).suffix, delete=False) as source:
            source.write(content)
            source_path = Path(source.name)
        try:
            # A TOS outage must not hold a one-file maintenance scan for the
            # SDK's default retry budget (which can take several minutes).
            # A failed archive remains visible and can be retried by scanning.
            try:
                request_timeout = max(5, min(int(os.environ.get("DOCFLOW_TOS_TIMEOUT_SECONDS", "10")), 30))
            except ValueError:
                request_timeout = 10
            try:
                retry_count = max(0, min(int(os.environ.get("DOCFLOW_TOS_MAX_RETRIES", "1")), 2))
            except ValueError:
                retry_count = 1
            client = tos.TosClientV2(
                os.environ["TOS_ACCESS_KEY"], os.environ["TOS_SECRET_KEY"], endpoint, region,
                max_retry_count=retry_count,
                request_timeout=request_timeout,
                socket_timeout=request_timeout,
            )
            client.put_object_from_file(
                bucket, key, str(source_path),
                content_type=mimetypes.guess_type(safe_name)[0] or "text/markdown; charset=utf-8",
                content_sha256=digest,
                meta={"document_id": document_id, "version": str(version), "content_sha256": digest},
            )
        finally:
            source_path.unlink(missing_ok=True)
    except Exception as exc:
        return {"status": "failed", "uri": None, "reason": f"{type(exc).__name__}: {str(exc)[:240]}"}
    return {"status": "uploaded", "uri": uri, "content_sha256": digest}


def _archive_knowledge_original(catalog, cache, filename: str, content: bytes,
                               document_id: str, version: int) -> None:
    """Serialize raw-source archiving with recycle/restore for this document."""
    with document_original_lock("knowledge_base", document_id):
        try:
            record = catalog.get(document_id)
        except (DocumentNotFoundError, KeyError):
            return
        if record.lifecycle != "active" or record.version != version:
            return
        try:
            result = _upload_knowledge_raw_tos(filename, content, document_id, version)
        except Exception as exc:
            result = {"status": "failed", "uri": None, "reason": str(exc)}
        try:
            catalog.update_metadata(document_id, {
                "knowledge_raw_tos_status": result.get("status"),
                "knowledge_raw_tos_uri": result.get("uri"),
                "knowledge_raw_tos_sha256": result.get("content_sha256"),
                "knowledge_raw_tos_version_id": f"{document_id}:v{version}" if result.get("uri") else None,
            }, expected_version=version, merge=True)
        except ValueError:
            # A different process may have recycled the file after upload.
            # Remove only the just-created, content-verified managed object.
            uri = result.get("uri")
            digest = result.get("content_sha256")
            parsed = urllib.parse.urlsplit(uri or "")
            if uri and digest and parsed.scheme == "tos" and parsed.netloc:
                key = urllib.parse.unquote(parsed.path.lstrip("/"))
                delete_originals([OriginalObject(uri, parsed.netloc, key, digest, content)])
            return
        cache.clear()

class RedisCache:
    """可选 Redis 缓存；Redis 不可用时自动退回 PostgreSQL。"""

    def __init__(self, url: str, ttl_seconds: int, namespace: str = "default") -> None:
        self.url = url
        self.ttl_seconds = max(1, ttl_seconds)
        namespace_hash = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:16]
        self.prefix = f"screen:v3:{namespace_hash}:"
        self.client: Any | None = None
        try:
            import redis
            client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            client.ping()
            self.client = client
        except Exception:
            self.client = None

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _key(self, name: str, params: dict[str, Any] | None = None) -> str:
        encoded = json.dumps(params or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
        return f"{self.prefix}{name}:{digest}"

    def get(self, name: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not self.client:
            return None
        try:
            value = self.client.get(self._key(name, params))
            return json.loads(value) if value else None
        except Exception:
            return None

    def set(self, name: str, value: dict[str, Any], params: dict[str, Any] | None = None) -> None:
        if not self.client:
            return
        try:
            self.client.setex(self._key(name, params), self.ttl_seconds, json.dumps(value, ensure_ascii=False))
        except Exception:
            return

    def clear(self) -> None:
        if not self.client:
            return
        try:
            keys = list(self.client.scan_iter(match=f"{self.prefix}*"))
            if keys:
                self.client.delete(*keys)
        except Exception:
            return


def create_app(
    root: str | Path | None = None,
    db: str | Path | None = None,
    env_file: str | Path = ".env",
) -> FastAPI:
    context = ScreenContext(root or os.environ.get("RAG_SOURCE_ROOT", DEFAULT_ROOT), db, env_file)
    app = FastAPI(title="Screen 知识库维护平台", version="0.1.0")
    app.include_router(tos_router)
    app.include_router(knowledge_cloud_router)
    app.include_router(file_router)
    app.include_router(library_router)
    app.include_router(knowledge_import_router)
    app.include_router(claims_router)
    app.state.context = context
    app.state.docflow = DocFlowProcessor(store=DocFlowStore(str(context.catalog.database.location)))
    context.docflow_store = app.state.docflow.store
    runs = ProcessingRuns(context.catalog.database)
    app.state.docflow_lifecycle_worker_started = False
    app.state.docflow_kb_sync_lock = threading.Lock()
    app.state.docflow_kb_sync_worker_started = False
    try:
        upload_workers = max(1, min(8, int(os.environ.get("DOCFLOW_UPLOAD_WORKERS", "3"))))
    except ValueError:
        upload_workers = 3
    app.state.docflow_upload_executor = ThreadPoolExecutor(
        max_workers=upload_workers, thread_name_prefix="docflow-upload",
    )
    app.state.docflow_upload_slots = threading.BoundedSemaphore(upload_workers * 4)

    @app.exception_handler(IdentityChoiceRequired)
    def identity_choice_error(_request, exc):
        return JSONResponse(status_code=409, content={"detail": exc.detail})

    @app.exception_handler(ConcurrentModificationError)
    def identity_changed_error(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})
    allowed_origins = [
        origin.strip().rstrip("/")
        for origin in os.environ.get("SCREEN_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ]
    app.state.allowed_origins = allowed_origins
    if allowed_origins:
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "If-Match", "If-None-Match"],
        )

    @app.on_event("startup")
    def start_docflow_lifecycle_worker() -> None:
        if app.state.docflow_lifecycle_worker_started:
            return
        app.state.docflow_lifecycle_worker_started = True

        def lifecycle_loop() -> None:
            processor = app.state.docflow
            while True:
                try:
                    processor.process_health_tasks()
                    processor.process_due_lifecycle()
                except Exception:
                    pass
                time.sleep(5)

        threading.Thread(target=lifecycle_loop, name="docflow-lifecycle", daemon=True).start()

        if not app.state.docflow_kb_sync_worker_started:
            app.state.docflow_kb_sync_worker_started = True

            def knowledge_sync_loop() -> None:
                interval = max(30, int(os.environ.get("DOCFLOW_KB_SYNC_INTERVAL_SECONDS", "300")))
                while True:
                    time.sleep(interval)
                    try:
                        store = app.state.docflow.store
                        if not context.catalog.list(lifecycle="active") and not store.list_kb_sync_objects(limit=1):
                            continue
                        _run_kb_sync()
                    except Exception:
                        pass

            threading.Thread(target=knowledge_sync_loop, name="docflow-kb-sync", daemon=True).start()

    @app.on_event("shutdown")
    def stop_docflow_upload_workers() -> None:
        app.state.docflow_upload_executor.shutdown(wait=False, cancel_futures=True)

    def _run_kb_sync() -> dict[str, Any]:
        if not app.state.docflow_kb_sync_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="知识库同步正在运行")
        try:
            processor = app.state.docflow
            if not getattr(processor, "store", None):
                raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
            return ArkKnowledgeSyncer(processor.store, ctx().catalog).sync()
        except KnowledgeSyncError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            app.state.docflow_kb_sync_lock.release()

    def _knowledge_preflight(filename, content, identity):
        try:
            text = knowledge_text(filename, content)
            plan = plan_upload(ctx().catalog, knowledge_filename(filename), text,
                               source_sha256=hashlib.sha256(content).hexdigest(), **identity)
        except DocumentNotFoundError as exc:
            raise HTTPException(404, "目标知识文档不存在或已删除") from exc
        return plan, text

    def _validate_upload_target(route, document_id, expected_version_id):
        if not document_id:
            return
        targets = route.get("targets", [])
        if len(targets) != 1:
            raise HTTPException(400, "媒体和知识库使用独立的版本链；同时导入时请使用新建逻辑文档")
        if targets == ["media"]:
            parent = app.state.docflow.store.current_version(document_id)
            if not parent:
                raise HTTPException(400, "所选目标不是可用的媒体文档，请选择新建逻辑文档或已有媒体文件")
            if expected_version_id and parent["version_id"] != expected_version_id:
                raise ConcurrentModificationError("媒体目标已有更新，请刷新后重新选择")

    def _media_duplicate_preflight(content):
        # Preserve the existing same-version cloud repair choice, but an intact
        # duplicate is now reused instead of offering forced reprocessing.
        try:
            app.state.docflow.check_duplicate_content(content)
        except DocFlowDuplicateError as exc:
            if exc.code != "duplicate_content":
                raise

    def ctx() -> ScreenContext:
        return app.state.context

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "screen",
            "root": str(ctx().root),
            "database": ctx().catalog.database.dialect,
            "redis_enabled": ctx().cache.enabled,
            "cache_ttl_seconds": ctx().cache.ttl_seconds,
            "scan_running": ctx().scan_state()["running"],
        }

    @app.get("/api/scan/status")
    def scan_status() -> dict[str, Any]:
        return ctx().scan_state()

    @app.get("/api/docflow/knowledge-sync", dependencies=[Depends(same_origin)])
    def docflow_knowledge_sync_status(verify_cloud: bool = False) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"latest_run": None, "objects": []}
        return publication_status(store, ctx().catalog, verify_cloud=verify_cloud)

    @app.post("/api/docflow/knowledge-sync")
    def run_docflow_knowledge_sync() -> dict[str, Any]:
        return _run_kb_sync()

    @app.post("/api/docflow/jobs", status_code=201)
    def create_docflow_job(
        file: UploadFile = File(...),
        target: str = Form(default="auto"),
        media_id: str | None = Form(default=None),
        version_of_document_id: str | None = Form(default=None),
        knowledge_as_independent: bool = Form(default=False),
        expected_version_id: str | None = Form(default=None),
    ) -> dict[str, Any]:
        content_hash = None
        try:
            content = file.file.read(20 * 1024 * 1024 + 1)
            if not content:
                raise DocFlowError("上传文件不能为空")
            if len(content) > MAX_UPLOAD_BYTES:
                raise DocFlowError("单个文件不能超过 20 MB")
            content_hash = _reserve_docflow_upload(content)
            filename = file.filename or "upload.bin"
            selected_route = app.state.docflow._route(
                filename, content.decode("utf-8-sig", "replace"), target,
            )
            _validate_upload_target(selected_route, version_of_document_id, expected_version_id)
            identity = {"version_of_document_id": version_of_document_id, "independent": knowledge_as_independent,
                        "expected_version_id": expected_version_id}
            parsed_text = None
            if "knowledge_base" in selected_route.get("targets", []):
                _, parsed_text = _knowledge_preflight(filename, content, identity)
            if "media" in selected_route.get("targets", []):
                _media_duplicate_preflight(content)
            if selected_route.get("targets") == ["knowledge_base"]:
                return ctx().ingest_knowledge_upload(filename, content, parsed_text=parsed_text, **identity)
            result = app.state.docflow.process_bytes(
                content,
                filename,
                target=target,
                media_id=media_id,
                version_of_document_id=version_of_document_id,
            )
            if "knowledge_base" in selected_route.get("targets", []):
                result["knowledge_base"] = ctx().ingest_knowledge_upload(filename, content, parsed_text=parsed_text, **identity)
            return result
        except (IdentityChoiceRequired, ConcurrentModificationError):
            raise
        except DocFlowDuplicateError as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except (DocFlowError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            _release_docflow_upload(content_hash)

    @app.post("/api/docflow/jobs/async", status_code=202)
    def create_docflow_job_async(
        file: UploadFile = File(...),
        target: str = Form(default="auto"),
        media_id: str | None = Form(default=None),
        version_of_document_id: str | None = Form(default=None),
        knowledge_as_independent: bool = Form(default=False),
        expected_version_id: str | None = Form(default=None),
    ) -> dict[str, Any]:
        content_hash = None
        reservation_transferred = False
        upload_slot_acquired = False
        upload_slot_transferred = False
        try:
            content = file.file.read(20 * 1024 * 1024 + 1)
            if not content:
                raise DocFlowError("上传文件不能为空")
            if len(content) > MAX_UPLOAD_BYTES:
                raise DocFlowError("单个文件不能超过 20 MB")
            content_hash = _reserve_docflow_upload(content)
            if not app.state.docflow_upload_slots.acquire(blocking=False):
                raise HTTPException(status_code=429, detail="上传队列已满，请稍后重试")
            upload_slot_acquired = True
            job_id = uuid.uuid4().hex
            filename = file.filename or "upload.bin"
            selected_route = app.state.docflow._route(
                filename, content.decode("utf-8-sig", "replace"), target,
            )
            _validate_upload_target(selected_route, version_of_document_id, expected_version_id)
            identity = {"version_of_document_id": version_of_document_id, "independent": knowledge_as_independent,
                        "expected_version_id": expected_version_id}
            parsed_text = None
            if "knowledge_base" in selected_route.get("targets", []):
                plan, parsed_text = _knowledge_preflight(filename, content, identity)
                if (plan["reuse"] and selected_route.get("targets") == ["knowledge_base"]
                        and (plan["reuse"]["version"] != plan["record"].version
                             or plan["record"].metadata.get("upload_preflight_status") != "failed")):
                    return {"status": "completed", "result": ctx().ingest_knowledge_upload(filename, content, parsed_text=parsed_text, **identity)}
            if "media" in selected_route.get("targets", []):
                _media_duplicate_preflight(content)
            queued = runs.create(
                job_id, filename=filename, source_asset=ctx().catalog.assets.put(content),
                request={"target": target, "media_id": media_id,
                         "version_of_document_id": version_of_document_id,
                         "knowledge_as_independent": knowledge_as_independent,
                         "expected_version_id": expected_version_id},
                progress={"stage": "queued", "label": "已进入处理队列", "percent": 1},
            )

            def worker() -> None:
                try:
                    runs.update(job_id, status="running")
                    if selected_route.get("targets") == ["knowledge_base"]:
                        runs.update(
                            job_id,
                            progress={"stage": "extracting", "label": "正在解析文档并抽取事实声明", "percent": 20},
                        )
                        result = ctx().ingest_knowledge_upload(filename, content, parsed_text=parsed_text, **identity)
                        runs.update(job_id, status="completed", progress={"stage": "completed", "label": "上传预检完成", "percent": 100}, result=result)
                        return
                    result = app.state.docflow.process_bytes(
                        content,
                        filename,
                        target=target,
                        media_id=media_id,
                        version_of_document_id=version_of_document_id,
                        progress_callback=lambda progress: runs.update(job_id, progress=progress),
                    )
                    if "knowledge_base" in selected_route.get("targets", []):
                        result["knowledge_base"] = ctx().ingest_knowledge_upload(filename, content, parsed_text=parsed_text, **identity)
                    runs.update(job_id, status="completed", progress={"stage": "completed", "label": "处理完成", "percent": 100}, result=result)
                except IdentityChoiceRequired as exc:
                    runs.update(job_id, status="waiting_identity", error=None, identity_choice=exc.detail,
                                progress={"stage": "waiting_identity", "label": "待确认文档归属", "percent": 20})
                except Exception as exc:
                    runs.update(job_id, status="failed", progress={"stage": "failed", "label": "处理失败", "percent": 100}, error=friendly_docflow_error(exc))
                finally:
                    _release_docflow_upload(content_hash)
                    app.state.docflow_upload_slots.release()

            try:
                app.state.docflow_upload_executor.submit(worker)
            except RuntimeError as exc:
                runs.update(job_id, status="failed", error="上传 worker 当前不可用，请重试")
                raise HTTPException(status_code=503, detail="上传 worker 当前不可用，请重试") from exc
            reservation_transferred = True
            upload_slot_transferred = True
            return {"job_id": job_id, "status": "queued", "progress": queued["progress"]}
        except (IdentityChoiceRequired, ConcurrentModificationError):
            raise
        except DocFlowDuplicateError as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except (DocFlowError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if not reservation_transferred:
                _release_docflow_upload(content_hash)
            if upload_slot_acquired and not upload_slot_transferred:
                app.state.docflow_upload_slots.release()

    @app.post("/api/docflow/documents/{document_id}/versions/{version_id}/restore-cloud", dependencies=[Depends(same_origin)])
    def restore_docflow_cloud(document_id: str, version_id: str, file: UploadFile = File(...)) -> dict[str, Any]:
        reservation = None
        try:
            content = file.file.read(MAX_UPLOAD_BYTES + 1)
            if not content or len(content) > MAX_UPLOAD_BYTES:
                raise HTTPException(400, "上传文件不能为空或超过 20 MB")
            reservation = _reserve_docflow_upload(content)
            return restore_cloud_assets(app.state.docflow, document_id, version_id, content)
        except DocFlowDuplicateError as exc:
            raise HTTPException(409, detail=exc.detail()) from exc
        finally:
            _release_docflow_upload(reservation)

    @app.get("/api/docflow/jobs")
    def list_processing_jobs(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
        return {"items": runs.list(limit)}

    @app.post("/api/docflow/jobs/{job_id}/retry", dependencies=[Depends(same_origin)], status_code=202)
    def retry_processing_job(job_id: str) -> dict[str, Any]:
        import io
        job = runs.get(job_id)
        if not job:
            raise HTTPException(404, "找不到该处理任务")
        if job["status"] != "failed" or not job.get("request"):
            raise HTTPException(409, "只有保留了上传参数的失败任务可以重试")
        content = ctx().catalog.assets.read(job["source_asset"])
        return create_docflow_job_async(
            file=UploadFile(filename=job["filename"], file=io.BytesIO(content)), **job["request"],
        )

    @app.post("/api/docflow/jobs/{job_id}/resolve", dependencies=[Depends(same_origin)], status_code=202)
    def resolve_upload_identity(job_id: str, decision: UploadIdentityDecision) -> dict[str, Any]:
        import io
        # Serialize decisions for this task so double clicks reuse the continuation.
        with runs.lock:
            job = runs.get(job_id)
            if not job:
                raise HTTPException(404, "找不到该处理任务")
            if job.get("continuation"):
                return job["continuation"]
            if job["status"] != "waiting_identity":
                raise HTTPException(409, "此任务当前无需确认文档归属，请刷新任务")
            if (decision.independent and decision.document_id) or (
                not decision.independent and (not decision.document_id or not decision.expected_version_id)
            ):
                raise HTTPException(400, "请选择作为独立文档，或提供目标文档与当前版本")
            request = {**job["request"],
                       "knowledge_as_independent": decision.independent,
                       "version_of_document_id": decision.document_id,
                       "expected_version_id": decision.expected_version_id}
            content = ctx().catalog.assets.read(job["source_asset"])
            continuation = create_docflow_job_async(
                file=UploadFile(filename=job["filename"], file=io.BytesIO(content)), **request,
            )
            runs.update(job_id, status="continued", continuation=continuation, identity_decision=decision.model_dump(),
                        progress={"stage": "continued", "label": "已确认归属，继续处理", "percent": 100})
            return continuation

    @app.get("/api/docflow/jobs/{job_id}")
    def get_docflow_job(job_id: str) -> dict[str, Any]:
        job = runs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到该处理任务")
        return job

    @app.get("/api/docflow/records")
    def docflow_records(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        search: str | None = None,
        route_target: str | None = None,
        status: str | None = None,
        extraction_status: str | None = None,
        processing_status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": [], "total": 0, "page": page, "page_size": page_size, "database": "未配置"}
        items, total = store.list_jobs(
            limit=page_size,
            offset=(page - 1) * page_size,
            search=_clean_filter(search),
            route_target=_clean_filter(route_target),
            status=_clean_filter(status),
            extraction_status=_clean_filter(extraction_status),
            processing_status=_clean_filter(processing_status),
            created_from=_clean_filter(created_from),
            created_to=_clean_filter(created_to),
        )
        for item in items:
            item["tos_console_url"] = tos_console_url(item.get("tos_uri"))
        return {"items": items, "total": total, "page": page, "page_size": page_size, "database": f"{store.dialect}/{store.database_name}"}

    @app.delete("/api/docflow/records/permanent-delete")
    def permanently_delete_docflow_records(payload: DocFlowRecordDeletePayload) -> dict[str, Any]:
        processor = getattr(app.state, "docflow", None)
        if processor is None or getattr(processor, "store", None) is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        try:
            return processor.permanently_delete_jobs(payload.job_ids)
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/docflow/records")
    def delete_docflow_records(payload: DocFlowRecordDeletePayload) -> dict[str, Any]:
        processor = getattr(app.state, "docflow", None)
        if processor is None or getattr(processor, "store", None) is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        try:
            return processor.delete_jobs(payload.job_ids)
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/docflow/records/soft-delete")
    def soft_delete_docflow_records(payload: DocFlowRecordDeletePayload) -> dict[str, Any]:
        processor = getattr(app.state, "docflow", None)
        if processor is None or getattr(processor, "store", None) is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        try:
            return processor.soft_delete_jobs(payload.job_ids)
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/docflow/documents")
    def docflow_documents(limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": []}
        return {"items": store.list_documents(limit=limit)}

    @app.get("/api/docflow/documents/{document_id}/versions")
    def docflow_document_versions(document_id: str) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        items = store.list_versions(document_id)
        if not items:
            raise HTTPException(status_code=404, detail="找不到该文档版本记录")
        return {"items": items, "current": store.current_version(document_id)}

    @app.get("/api/docflow/documents/{document_id}/versions/{version_id}")
    def docflow_version_detail(document_id: str, version_id: str) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        version = store.get_version(document_id, version_id)
        if version is None:
            raise HTTPException(status_code=404, detail="找不到该文档版本")
        return version

    @app.get("/api/docflow/documents/{document_id}/versions/{version_id}/content")
    def get_docflow_version_content(document_id: str, version_id: str) -> dict[str, str]:
        processor = getattr(app.state, "docflow", None)
        store = getattr(processor, "store", None)
        if processor is None or store is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        snapshot = store.get_version(document_id, version_id)
        if not snapshot:
            raise HTTPException(status_code=404, detail="找不到该文件版本")
        filename = str(snapshot.get("filename") or "")
        if Path(filename).suffix.casefold() not in {".md", ".txt"}:
            try:
                processed = processor.get_processed_markdown(document_id, version_id)
            except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not processed or not processed.get("content"):
                raise HTTPException(status_code=415, detail="该版本没有可编辑的处理后 Markdown")
            return {
                "content": processed["content"],
                "content_type": "processed_markdown",
                "source_filename": filename,
            }
        content_hash = str(snapshot.get("content_sha256") or "")
        try:
            return {"content": processor.read_original(content_hash).decode("utf-8-sig", "replace")}
        except (DocFlowError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/docflow/documents/{document_id}/versions/{version_id}/content")
    def update_docflow_version_content(
        document_id: str,
        version_id: str,
        payload: DocFlowTextContentPayload,
    ) -> dict[str, Any]:
        processor = getattr(app.state, "docflow", None)
        store = getattr(processor, "store", None)
        if processor is None or store is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        snapshot = store.get_version(document_id, version_id)
        current = store.current_version(document_id)
        if not snapshot or not current:
            raise HTTPException(status_code=404, detail="找不到该文件版本")
        if current["version_id"] != version_id:
            raise HTTPException(status_code=409, detail="只能编辑当前版本，请刷新版本历史后重试")
        filename = str(snapshot.get("filename") or "")
        is_text_file = Path(filename).suffix.casefold() in {".md", ".txt"}
        if not is_text_file:
            if not snapshot.get("media_id"):
                raise HTTPException(status_code=415, detail="该版本没有可编辑的处理后 Markdown")
            try:
                current_markdown = processor.get_processed_markdown(document_id, version_id)
            except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not current_markdown or not current_markdown.get("content"):
                raise HTTPException(status_code=415, detail="该版本没有可编辑的处理后 Markdown")
        content = payload.content.encode("utf-8")
        if not content.strip():
            raise HTTPException(status_code=400, detail="文件内容不能为空")
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="单个文件不能超过 20 MB")
        if not is_text_file:
            try:
                result = processor.save_processed_markdown(document_id, version_id, payload.content)
                ctx().cache.clear()
                return result
            except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        route_targets = snapshot.get("route_targets") or []
        target = "both" if {"media", "knowledge_base"}.issubset(route_targets) else (
            "media" if "media" in route_targets else "knowledge_base"
        )
        try:
            return processor.process_bytes(
                content,
                str(snapshot["filename"]),
                target=target,
                media_id=snapshot.get("media_id"),
                version_of_document_id=document_id,
            )
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/docflow/documents/{document_id}/rollback")
    def rollback_docflow_document(
        document_id: str,
        payload: DocFlowRollbackPayload,
    ) -> dict[str, Any]:
        try:
            return app.state.docflow.rollback_version(document_id, payload.target_version_id)
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/docflow/candidates")
    def docflow_candidates(
        candidate_id: str | None = None,
        document_id: str | None = None,
        version_id: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": []}
        return {"items": store.list_candidates(
            candidate_id=candidate_id,
            document_id=document_id,
            version_id=version_id,
            status=status,
            limit=limit,
        )}

    @app.get("/api/docflow/health-tasks")
    def docflow_health_tasks(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": []}
        return {"items": store.list_health_tasks(limit=limit)}

    @app.post("/api/docflow/health-tasks/{candidate_id}/decision")
    def decide_docflow_health_task(candidate_id: str, payload: DocFlowHealthDecision) -> dict[str, Any]:
        try:
            if payload.decision == "keep_both":
                return app.state.docflow.resolve_health_task(candidate_id, "", keep_both=True)
            if payload.decision != "keep":
                raise ValueError("请选择保留一方或两份都保留")
            return app.state.docflow.resolve_health_task(candidate_id, payload.preferred_document_id,
                                                         preferred_version_id=payload.preferred_version_id)
        except (DocFlowError, DocFlowStoreError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/docflow/candidates/{candidate_id}/decision")
    def decide_docflow_candidate(candidate_id: str, payload: DocFlowCandidateDecision) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            raise HTTPException(status_code=503, detail="DocFlow 数据库未配置")
        try:
            return store.decide_candidate(candidate_id, payload.decision)
        except DocFlowStoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/docflow/relationships")
    def docflow_relationships(
        document_id: str | None = None,
        media_id: str | None = None,
        placement_record_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": []}
        return {"items": store.list_relationships(document_id=document_id, media_id=media_id, placement_record_id=placement_record_id, limit=limit)}

    @app.get("/api/docflow/jobs/{job_id}/archive")
    def download_docflow_job_archive(job_id: str) -> FileResponse:
        store = getattr(app.state.docflow, "store", None)
        items, _ = store.list_jobs(job_ids=[job_id], include_terminal=True) if store else ([], 0)
        if not items:
            raise HTTPException(status_code=404, detail="找不到该版本的 DocFlow 归档")
        return archive_response(app.state.docflow, items[0])

    @app.get("/api/docflow/media/{media_id}/download")
    def download_docflow_archive(media_id: str) -> FileResponse:
        processor = app.state.docflow
        snapshot = processor.store.published_media_for(media_id) if processor.store else None
        if not snapshot:
            raise HTTPException(status_code=409, detail="该媒体尚无通过健康门禁的发布版本，请从录入记录查看具体版本")
        # Recycling an admin archive entry is not a withdrawal of the approved delivery.
        return archive_response(processor, snapshot, include_deleted=True)

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        scan_state = ctx().scan_state()
        if not scan_state["running"]:
            cached = ctx().cache.get("dashboard")
            if cached is not None:
                return cached
        documents = ctx().catalog.list()
        visible_documents = [record for record in documents if record.lifecycle == "active"]
        current_versions = {record.doc_id: f"{record.doc_id}:v{record.version}" for record in visible_documents}
        claims = [
            claim for claim in ctx().store.list_claims(limit=100000)
            if (not _is_placeholder_claim(claim) and claim.lifecycle_status == "active"
                and current_versions.get(claim.doc_id) == claim.version_id)
        ]
        pending = ctx().visible_conflict_reviews()
        conflict_doc_ids = {
            doc_id for detail in pending
            for doc_id in (detail.get("new_doc_id"), detail.get("old_doc_id"))
            if doc_id
        }
        category_counts = Counter(
            (record.metadata.get("category") or category_for(record.name))
            for record in visible_documents
        )
        lifecycle_counts = Counter(record.lifecycle for record in documents)
        claim_status_counts = Counter(claim.verification_status for claim in claims)
        label_counts: Counter[str] = Counter()
        for record in visible_documents:
            for label in record.metadata.get("maintenance_labels", []):
                if label in {"pending_review", "claim_review"} and record.doc_id not in conflict_doc_ids:
                    continue
                label_counts.update(["pending_review" if label == "claim_review" else label])
        response = {
            "documents_total": len(visible_documents),
            "active_documents": lifecycle_counts.get("active", 0),
            "missing_documents": lifecycle_counts.get("missing", 0),
            "deleted_documents": lifecycle_counts.get("deleted", 0),
            "claims_total": len(claims),
            "pending_reviews": len(pending),
            "verified_claims": claim_status_counts.get("verified", 0),
            "contested_claims": claim_status_counts.get("contested", 0),
            "unverified_claims": claim_status_counts.get("unverified", 0),
            "categories": [{"name": key, "value": value} for key, value in category_counts.most_common()],
            "labels": [{"name": key, "label": LABEL_ZH.get(key, key), "value": value} for key, value in label_counts.most_common()],
            "reconcile": ctx().reconcile_summary or scan_state.get("summary"),
            "scan": {
                **scan_state,
                "last_result": (
                    {"mode": ctx().scan_result.get("mode"), "reconcile": ctx().scan_result.get("reconcile")}
                    if ctx().scan_result else None
                ),
            },
        }
        if not scan_state["running"]:
            ctx().cache.set("dashboard", response)
        return response

    @app.get("/api/documents")
    def documents(
        search: str = "",
        lifecycle: str | None = None,
        label: str | None = None,
        category: str | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        search = search if search.strip().casefold() not in {"null", "undefined"} else ""
        lifecycle = _clean_filter(lifecycle)
        label = _clean_filter(label)
        category = _clean_filter(category)
        params = {"search": search, "lifecycle": lifecycle, "label": label, "category": category, "page": page, "page_size": page_size}
        cached = ctx().cache.get("documents", params)
        if cached is not None:
            return cached
        records = ctx().catalog.list(lifecycle=lifecycle, label=label)
        search_lower = search.strip().casefold()
        if search_lower:
            records = [
                record for record in records
                if search_lower in record.name.casefold()
                or search_lower in record.relative_path.casefold()
                or search_lower in record.doc_id.casefold()
            ]
        if category:
            records = [
                record for record in records
                if (record.metadata.get("category") or category_for(record.name)) == category
            ]
        total = len(records)
        start = (page - 1) * page_size
        conflict_doc_ids = {
            doc_id for detail in ctx().visible_conflict_reviews()
            for doc_id in (detail.get("new_doc_id"), detail.get("old_doc_id"))
            if doc_id
        }
        version_rows: dict[str, list[dict[str, Any]]] = {}
        for record in records[start:start + page_size]:
            versions = ctx().catalog.list_versions(record.doc_id)
            rows: list[dict[str, Any]] = []
            for version in versions:
                version_number = int(version["version"])
                version_id = version["version_id"]
                is_current = version_number == record.version
                if is_current:
                    current = _document_json(
                        record,
                        has_conflict_review=record.doc_id in conflict_doc_ids,
                    )["metadata"]
                    status = current.get("maintenance_status", "unscanned")
                    labels = current.get("maintenance_label_keys", [])
                    error = current.get("maintenance_error")
                    updated_at = current.get("maintenance_scanned_at")
                else:
                    version_labels, _claims, pending = _document_labels(
                        ctx().store, record.doc_id, "historical",
                        {**version.get("metadata", {}), "version": version_number},
                    )
                    extracted = ctx().store.has_claims(version_id)
                    if pending:
                        status = "pending_review"
                    elif "conflict" in version_labels:
                        status = "conflict"
                    elif "duplicate" in version_labels:
                        status = "duplicate"
                    elif "superseded" in version_labels:
                        status = "superseded"
                    else:
                        status = "normal" if extracted else "unscanned"
                    labels = [label for label in version_labels if label != status]
                    error = version.get("metadata", {}).get("maintenance_error")
                    updated_at = version.get("metadata", {}).get("maintenance_scanned_at")
                rows.append({
                    **version,
                    "is_current": is_current,
                    "maintenance_status": status,
                    "maintenance_status_display": LABEL_ZH.get(status, status),
                    "maintenance_labels": [LABEL_ZH.get(label, label) for label in labels],
                    "maintenance_error": error,
                    "maintenance_scanned_at": updated_at,
                })
            version_rows[record.doc_id] = rows
        response = {
            "items": [
                {
                    **_document_json(
                    record,
                    has_conflict_review=record.doc_id in conflict_doc_ids,
                    ),
                    "versions": version_rows.get(record.doc_id, []),
                }
                for record in records[start:start + page_size]
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
        }
        ctx().cache.set("documents", response, params)
        return response

    @app.post("/api/documents", status_code=201)
    def create_document(payload: DocumentPayload) -> dict[str, Any]:
        try:
            metadata = dict(payload.metadata)
            metadata.setdefault("maintenance_labels", ["unscanned"])
            metadata.setdefault("maintenance_status", "unscanned")
            metadata.setdefault("maintenance_gate", "blocked")
            record = ctx().catalog.create(
                _normalize_document_path(payload.relative_path),
                payload.content,
                metadata=metadata,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return _document_json(record, content=payload.content)

    @app.get("/api/documents/{doc_id}")
    def get_document(doc_id: str) -> dict[str, Any]:
        try:
            record = ctx().catalog.get(doc_id)
            content = ctx().catalog.read_version(f"{doc_id}:v{record.version}")
        except (DocumentNotFoundError, KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _document_json(record, content=content)

    @app.get("/api/documents/{doc_id}/maintenance")
    def document_maintenance(doc_id: str) -> dict[str, Any]:
        try:
            return ctx().document_maintenance(doc_id)
        except (DocumentNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/documents/scan")
    def scan_documents(payload: DocumentScanPayload) -> dict[str, Any]:
        try:
            result = ctx().queue_documents_scan(set(payload.document_ids))
        except (DocumentNotFoundError, ValueError, ModelConfigurationError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return result

    @app.post("/api/documents/{doc_id}/scan")
    def scan_document(doc_id: str) -> dict[str, Any]:
        try:
            result = ctx().queue_document_scan(doc_id)
        except (DocumentNotFoundError, ValueError, ModelConfigurationError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return result

    @app.get("/api/documents/{doc_id}/versions")
    def document_versions(doc_id: str) -> dict[str, Any]:
        try:
            return {"items": ctx().catalog.list_versions(doc_id)}
        except (DocumentNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/documents/{doc_id}/rollback")
    def rollback_document(doc_id: str, payload: RollbackPayload) -> dict[str, Any]:
        try:
            record = ctx().catalog.rollback(doc_id, payload.version)
        except (DocumentNotFoundError, KeyError, FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return _document_json(record, content=ctx().catalog.read(record.doc_id))

    @app.post("/api/documents/{doc_id}/restore")
    def restore_document(doc_id: str) -> dict[str, Any]:
        try:
            record = ctx().catalog.restore(doc_id)
        except (DocumentNotFoundError, FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return _document_json(record)

    @app.post("/api/maintenance/purge")
    def purge_deleted(ttl_days: int | None = Query(default=None, ge=1, le=3650)) -> dict[str, Any]:
        configured_ttl = int(os.environ.get("SCREEN_SOFT_DELETE_TTL_DAYS", "30"))
        days = ttl_days or configured_ttl
        deleted = ctx().catalog.purge_deleted(days)
        ctx().cache.clear()
        return {"purged": deleted, "ttl_days": days}

    @app.put("/api/documents/{doc_id}")
    def update_document(doc_id: str, payload: DocumentUpdate) -> dict[str, Any]:
        try:
            record = ctx().catalog.update(doc_id, payload.content, metadata=payload.metadata)
        except (DocumentNotFoundError, ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return _document_json(record, content=payload.content)

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str) -> dict[str, Any]:
        try:
            record = ctx().catalog.soft_delete(doc_id)
        except (DocumentNotFoundError, OSError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        ctx().cache.clear()
        return {
            "document": _document_json(record),
            "remote_operation": {
                "action": "delete",
                "status": "planned",
                "operation": "delete_doc",
                "doc_id": doc_id,
                "message": "本地文件已删除；远端删除操作已生成计划，等待火山权限接入。",
            },
        }

    @app.get("/api/claims", dependencies=[Depends(same_origin)])
    def claims(
        search: str = "",
        lifecycle_status: str | None = None,
        verification_status: str | None = None,
        category: str | None = None,
        doc_id: str | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        search = search if search.strip().casefold() not in {"null", "undefined"} else ""
        lifecycle_status = _clean_filter(lifecycle_status)
        verification_status = _clean_filter(verification_status)
        category = _clean_filter(category)
        params = {"search": search, "lifecycle_status": lifecycle_status, "verification_status": verification_status, "category": category, "doc_id": doc_id, "page": page, "page_size": page_size}
        if lifecycle_status and lifecycle_status not in {"active", "historical", "superseded", "retracted"}:
            raise HTTPException(400, "未知声明生命周期")
        if verification_status and verification_status not in {"verified", "unverified", "contested"}:
            raise HTTPException(400, "未知声明核验状态")
        cached = ctx().cache.get("claims", params)
        if cached is not None:
            return cached
        records = ctx().catalog.list()
        doc_map = {record.doc_id: record for record in records}
        items = [
            claim for claim in ctx().store.list_claims(
                doc_id=doc_id,
                lifecycle_status=lifecycle_status,
                verification_status=verification_status,
                limit=100000,
            )
            if not _is_placeholder_claim(claim)
        ]
        search_lower = search.strip().casefold()
        filtered = []
        for claim in items:
            record = doc_map.get(claim.doc_id)
            doc_category = (record.metadata.get("category") if record else None) or category_for(record.name if record else "")
            if category and doc_category != category:
                continue
            if search_lower and not any(search_lower in str(value or "").casefold() for value in (
                claim.subject, claim.predicate, claim.object, claim.quote, claim.doc_id, claim.claim_id,
                claim.market, claim.platform, claim.objective, claim.notes, record.name if record else None,
            )):
                continue
            filtered.append(_claim_json(
                claim,
                category=doc_category,
                document_title=record.name if record else None,
            ))
        total = len(filtered)
        start = (page - 1) * page_size
        response = {"items": filtered[start:start + page_size], "total": total, "page": page, "page_size": page_size}
        ctx().cache.set("claims", response, params)
        return response

    @app.post("/api/claims/{claim_id}/review")
    def claim_review(claim_id: str, payload: ClaimReviewPayload) -> dict[str, Any]:
        raise HTTPException(
            status_code=409,
            detail="声明字段不单独进入人工审批；只有模型无法判断的跨文档或跨版本冲突才进入案例队列。",
        )

    @app.get("/api/reviews")
    def reviews(search: str = "", status: str = "pending") -> dict[str, Any]:
        details = (
            ctx().visible_conflict_reviews()
            if status == "pending" else []
        )
        processor = getattr(app.state, "docflow", None)
        store = getattr(processor, "store", None)
        if status == "pending" and store is not None:
            for task in store.list_health_tasks(limit=500):
                if task.get("status") != "pending_review":
                    continue
                if task.get("candidate_status") not in (None, "pending"):
                    continue
                from web.media_health import pair_is_current
                if not pair_is_current(store, task):
                    continue
                new_snapshot = store.get_version(task["new_document_id"], task["new_version_id"])
                old_snapshot = store.get_version(task["matched_document_id"], task["matched_version_id"])
                if not new_snapshot or not old_snapshot:
                    continue
                decision = task.get("decision") or {}
                evidence = decision.get("evidence")
                if not isinstance(evidence, list) or not evidence:
                    evidence = [{}]
                new_content = processor._processed_markdown_for_snapshot(new_snapshot)
                old_content = processor._processed_markdown_for_snapshot(old_snapshot)
                for evidence_item in evidence:
                    if not isinstance(evidence_item, dict):
                        continue
                    new_quote = str(evidence_item.get("new_quote") or "")
                    old_quote = str(evidence_item.get("old_quote") or "")
                    details.append({
                        "task_id": task["candidate_id"],
                        "candidate_id": task["candidate_id"],
                        "task_type": "docflow_health",
                        "case_id": task["candidate_id"],
                        "case_type": "conflict" if task.get("candidate_type") == "conflict" else "media_review",
                        "case_title": f"{task.get('new_filename') or '媒体文章'} 与 {task.get('matched_filename') or '媒体文章'}",
                        "proposed_relation": "contradicts" if task.get("candidate_type") == "conflict" else "needs_review",
                        "confidence": decision.get("confidence", task.get("score")),
                        "reason": decision.get("reason") or decision.get("conclusion") or task.get("reason") or task.get("candidate_reason"),
                        "new_doc_id": task["new_document_id"],
                        "old_doc_id": task["matched_document_id"],
                        "new_version_id": task["new_version_id"],
                        "old_version_id": task["matched_version_id"],
                        "new_version_number": task.get("new_version_number"),
                        "old_version_number": task.get("matched_version_number"),
                        "new_document_title": task.get("new_filename"),
                        "old_document_title": task.get("matched_filename"),
                        "new_document_name": task.get("new_filename"),
                        "old_document_name": task.get("matched_filename"),
                        "new_document_content": new_content,
                        "old_document_content": old_content,
                        "new_subject": evidence_item.get("field") or task.get("candidate_type"),
                        "old_subject": evidence_item.get("field") or task.get("candidate_type"),
                        "new_predicate": evidence_item.get("field") or "匹配字段",
                        "old_predicate": evidence_item.get("field") or "匹配字段",
                        "new_object": new_quote,
                        "old_object": old_quote,
                        "new_quote": new_quote,
                        "old_quote": old_quote,
                        "status": task["status"],
                        "created_at": task.get("created_at"),
                    })
        if search.strip():
            needle = search.casefold()
            details = [
                detail for detail in details
                if needle in json.dumps(detail, ensure_ascii=False).casefold()
            ]
        return {"items": [_review_json(detail) for detail in details], "total": len(details)}

    @app.post("/api/reviews/{task_id}/decision")
    def review_decision(task_id: str, payload: ReviewDecision) -> dict[str, Any]:
        # Scan startup uses the same lock, so it cannot race an approval write.
        with ctx().scan_lock:
            if ctx().scan_state()["running"]:
                raise HTTPException(409, "知识库正在扫描，请等待扫描完成后重新提交审批")
            return apply_review_decision(task_id, payload)

    def apply_review_decision(task_id: str, payload: ReviewDecision) -> dict[str, Any]:
        label = payload.label or payload.decision
        if label == "keep_both":
            details = ctx().visible_conflict_reviews()
            target = next((item for item in details if task_id in {item.get("case_id"), item.get("task_id")}), None)
            if not target:
                raise HTTPException(409, "审核任务已变化，请刷新后重试")
            case = [item for item in details if item.get("case_id") == target.get("case_id")]
            document_ids = set()
            for item in case:
                review = ctx().store.decide_review(item["task_id"], "dismiss")
                claim_ids = {review.claim_id, review.other_claim_id} - {None}
                document_ids.update(ctx().store.document_ids_for_claims(claim_ids))
            refresh_document_labels(ctx().catalog, ctx().store, document_ids)
            ctx().cache.clear()
            return {"status": "kept_both", "resolved_tasks": len(case)}
        if label in {"keep_new", "keep_existing"}:
            try:
                details = ctx().visible_conflict_reviews()
                detail = next((item for item in details if task_id in {item.get("case_id"), item.get("task_id")}), None)
                if detail is None:
                    raise HTTPException(409, "审核任务已变化，请刷新后重试")
                winning_doc_id = detail.get("new_doc_id") if label == "keep_new" else detail.get("old_doc_id")
                winning_version_id = detail.get("new_version_id") if label == "keep_new" else detail.get("old_version_id")
                review = ctx().store.decide_review(detail["task_id"], label)
                claim_ids = {review.claim_id}
                if review.other_claim_id:
                    claim_ids.add(review.other_claim_id)
                document_ids = ctx().store.document_ids_for_claims(claim_ids)
                docflow_store = getattr(app.state.docflow, "store", None)
                if docflow_store is not None:
                    for doc_id in document_ids:
                        keep_version = winning_version_id if doc_id == winning_doc_id else ""
                        docflow_store.mark_kb_sync_versions_pending_delete(doc_id, keep_version)
                for doc_id in document_ids:
                    try:
                        record = ctx().catalog.get(doc_id)
                    except DocumentNotFoundError:
                        continue
                    if record.lifecycle != "deleted":
                        refresh_document_labels(ctx().catalog, ctx().store, {doc_id})
                        record = ctx().catalog.get(doc_id)
                    if doc_id == winning_doc_id:
                        metadata = {
                            **record.metadata,
                            "maintenance_labels": ["normal"],
                            "maintenance_status": "normal",
                            "maintenance_gate": "ready",
                            "maintenance_manual_label": "manually_handled",
                            "maintenance_manual_label_version": record.version,
                            "resolution_status": "human_processed",
                            "pending_review_count": 0,
                        }
                        ctx().catalog.update_metadata(doc_id, metadata)
                ctx().cache.clear()
                return {
                    "task_id": review.task_id,
                    "case_id": task_id if task_id.startswith("case_") else None,
                    "status": review.status,
                    "resolution": review.resolution,
                    "decision": label,
                }
            except (KeyError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if label not in MANUAL_LABELS and label not in {"dismiss", "confirm", "verify", "reject"}:
            raise HTTPException(status_code=400, detail="请选择有效的文章标签")
        try:
            review = ctx().store.get_review(task_id)
            claim_ids = {review.claim_id}
            if review.other_claim_id:
                claim_ids.add(review.other_claim_id)
            document_ids = ctx().store.document_ids_for_claims(claim_ids)
            if label in MANUAL_LABELS:
                if review.task_type == "claim":
                    decision = "verify" if label == "normal" else "reject"
                else:
                    decision = "confirm" if label in {"conflict", "duplicate", "superseded"} else "dismiss"
            else:
                decision = label
            task = ctx().store.decide_review(task_id, decision)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        refresh_document_labels(ctx().catalog, ctx().store, document_ids)
        if label in MANUAL_LABELS:
            new_doc_id = next(iter(ctx().store.document_ids_for_claims({review.claim_id})), None)
            old_doc_id = next(iter(ctx().store.document_ids_for_claims({review.other_claim_id})), None) if review.other_claim_id else None
            if label == "superseded" and old_doc_id:
                with ctx().store._connect() as connection:
                    connection.execute(
                        "UPDATE claims SET lifecycle_status = 'superseded' WHERE claim_id = ?",
                        (review.other_claim_id,),
                    )
                _apply_manual_label(ctx().catalog, old_doc_id, "superseded")
                if new_doc_id:
                    _apply_manual_label(ctx().catalog, new_doc_id, "normal")
            elif label == "conflict":
                for doc_id in document_ids:
                    _apply_manual_label(ctx().catalog, doc_id, "conflict")
            elif label == "duplicate":
                if new_doc_id:
                    _apply_manual_label(ctx().catalog, new_doc_id, "duplicate")
            elif new_doc_id:
                _apply_manual_label(ctx().catalog, new_doc_id, label)
        ctx().cache.clear()
        return {
            "task_id": task.task_id,
            "status": task.status,
            "resolution": task.resolution,
            "label": label,
        }

    @app.post("/api/process")
    def process(
        full_scan: bool = False,
        limit: int | None = Query(default=None, ge=1, le=10000),
    ) -> dict[str, Any]:
        try:
            if full_scan:
                result = ctx().queue_full_scan(limit)
                ctx().cache.clear()
                return result
            result = ctx().queue_incremental_scan()
            ctx().cache.clear()
            return result
        except (ModelConfigurationError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    dist_index = WEB_ROOT / "dist" / "index.html"
    if dist_index.is_file():
        app.mount("/assets", StaticFiles(directory=WEB_ROOT / "dist" / "assets"), name="assets")

        @app.get("/{path:path}")
        def frontend(path: str) -> FileResponse:
            return FileResponse(dist_index)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Screen knowledge maintenance service")
    parser.add_argument("--root", default=os.environ.get("RAG_SOURCE_ROOT", str(DEFAULT_ROOT)))
    parser.add_argument("--db", default=None)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9664)
    args = parser.parse_args()
    import uvicorn
    uvicorn.run(create_app(args.root, args.db, args.env_file), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
