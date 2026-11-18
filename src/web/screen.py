from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rag_agent.catalog import DocumentNotFoundError, LocalDocumentCatalog
from rag_agent.llm import ModelConfigurationError, OpenAICompatibleClient, load_env_file
from rag_agent.maintenance import MaintenanceStore
from rag_agent.volcengine import KnowledgeBaseConfig, KnowledgeBaseOperationPlanner
from rag_agent.workflow import process_changed_documents, refresh_document_labels
from web.docflow import DocFlowError, DocFlowProcessor
from web.docflow_store import DocFlowStoreError


WEB_ROOT = Path(__file__).resolve().parent
DEFAULT_ROOT = Path("/home/kali/app/original_knowledge")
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


def _clean_filter(value: str | None) -> str | None:
    """Treat browser clearable-control sentinels as an empty filter."""

    if value is None or value.strip().casefold() in {"", "null", "undefined"}:
        return None
    return value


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


class DocFlowCandidateDecision(BaseModel):
    decision: str


class DocumentScanPayload(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=500)


_DOCFLOW_RUNS: dict[str, dict[str, Any]] = {}
_DOCFLOW_RUNS_LOCK = threading.Lock()


def _docflow_run_update(job_id: str, **values: Any) -> None:
    with _DOCFLOW_RUNS_LOCK:
        current = _DOCFLOW_RUNS.get(job_id)
        if current is not None:
            current.update(values)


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


def _document_json(record: Any, *, content: str | None = None) -> dict[str, Any]:
    metadata = dict(record.metadata)
    label_keys = list(metadata.get("maintenance_labels", []))
    if not label_keys:
        label_keys = {
            "normal": ["normal"],
            "pending_review": ["pending_review"],
            "queued": ["queued"],
            "scan_error": ["scan_error"],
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
    }


def _review_json(detail: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "task_id", "task_type", "claim_id", "other_claim_id", "proposed_relation",
        "effective_at", "confidence", "reason", "status", "resolution", "created_at",
        "resolved_at", "new_doc_id", "old_doc_id", "new_document_title", "old_document_title",
        "new_document_content", "old_document_content", "new_subject", "new_predicate",
        "new_object", "new_quote", "new_market", "old_subject", "old_predicate",
        "old_object", "old_quote", "old_market", "new_valid_from", "new_valid_to",
        "old_valid_from", "old_valid_to", "new_authority_level", "old_authority_level",
    )
    return {key: detail.get(key) for key in allowed}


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


class ScreenContext:
    def __init__(self, root: str | Path, db: str | Path | None, env_file: str | Path) -> None:
        load_env_file(env_file)
        root_value = Path(root).expanduser() if root else Path(os.environ.get("RAG_SOURCE_ROOT", DEFAULT_ROOT))
        db_value = (
            db
            or os.environ.get("SCREEN_CATALOG_DB")
            or os.environ.get("RAG_DATABASE_URL")
            or root_value / ".rag-agent-catalog.sqlite3"
        )
        self.root = root_value
        self.db = db_value
        self.env_file = env_file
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
            }
        data = dict(row)
        summary_json = data.pop("summary_json", None)
        try:
            data["summary"] = json.loads(summary_json) if summary_json else None
        except (TypeError, ValueError):
            data["summary"] = None
        total = int(data.get("total") or 0)
        completed = int(data.get("completed") or 0)
        data["percent"] = round(completed / total * 100, 1) if total else 0
        data["running"] = data.get("status") in {"running", "finalizing"}
        return data

    def scan_state(self) -> dict[str, Any]:
        with self.catalog.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_runs ORDER BY started_at DESC, run_id DESC LIMIT 1"
            ).fetchone()
        return self._scan_row_json(row)

    def _create_scan_run(self, total: int, run_type: str = "full_scan") -> str:
        run_id = "run_" + uuid.uuid4().hex
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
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
    ) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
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
        claims = self.store.list_claims(doc_id=doc_id, limit=10000)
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
        for detail in self.store.pending_review_details(limit=10000):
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
        agent = OpenAICompatibleClient.from_environment(self.env_file)
        if full_scan:
            agent.test_connection()
        with self.scan_lock:
            reconciliation = self.catalog.reconcile()
            if full_scan:
                candidates = self.catalog.list(lifecycle="active")
            else:
                candidates = list(reconciliation.changed)
                known_ids = {record.doc_id for record in candidates}
                candidates.extend(
                    record for record in self.catalog.list(lifecycle="active")
                    if record.doc_id not in known_ids
                    and record.metadata.get("maintenance_needs_scan") is True
                )
            selected_ids = document_ids or ({document_id} if document_id else None)
            if selected_ids is not None:
                candidates = [record for record in candidates if record.doc_id in selected_ids]
            queued = len(candidates)
            if max_documents is not None:
                queued = min(queued, max_documents)
            current = self.scan_state()
            if current["running"]:
                return {"mode": "scan_running", "queued": 0, "run_id": current["run_id"]}
            run_id = self._create_scan_run(
                queued,
                "full_scan" if full_scan else "document_scan" if len(selected_ids or ()) == 1 else "batch_scan" if selected_ids else "incremental_scan",
            )
            self.scan_running = True
            self.scan_started_at = self.scan_state()["started_at"]
            self.scan_run_id = run_id
            self.scan_completed = 0
            self.scan_succeeded = 0
            self.scan_failed = 0

        def on_progress(result: dict[str, Any]) -> None:
            with self._scan_state_lock:
                if result.get("phase") == "finalizing":
                    self._update_scan_run(run_id, status="finalizing")
                    return
                self.scan_completed += 1
                if result.get("error"):
                    self.scan_failed += 1
                else:
                    self.scan_succeeded += 1
                self._update_scan_run(
                    run_id,
                    completed=self.scan_completed,
                    succeeded=self.scan_succeeded,
                    failed=self.scan_failed,
                )

        def run() -> None:
            try:
                self.purge_expired_documents()
                selected_ids = document_ids or ({document_id} if document_id else None)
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
                )
                self.reconcile_summary = self.scan_result.get("reconcile")
                self._update_scan_run(
                    run_id,
                    status="completed",
                    completed=self.scan_completed,
                    succeeded=self.scan_succeeded,
                    failed=self.scan_failed,
                    summary=self.reconcile_summary,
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
        valid_ids: set[str] = set()
        for doc_id in doc_ids:
            record = self.catalog.get(doc_id)
            if record.lifecycle != "active":
                raise ValueError("只有活跃文档可以扫描")
            valid_ids.add(doc_id)
            self.catalog.update_metadata(
                doc_id,
                {
                    **record.metadata,
                    "maintenance_labels": ["unscanned"],
                    "maintenance_status": "unscanned",
                    "maintenance_gate": "blocked",
                    "maintenance_needs_scan": True,
                    "pending_review_count": 0,
                },
            )
        return self._queue_scan(full_scan=False, document_ids=valid_ids)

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
    app.state.context = context
    app.state.docflow = DocFlowProcessor()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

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

    @app.post("/api/docflow/jobs", status_code=201)
    def create_docflow_job(
        file: UploadFile = File(...),
        target: str = Form(default="auto"),
        media_id: str | None = Form(default=None),
        version_of_document_id: str | None = Form(default=None),
    ) -> dict[str, Any]:
        try:
            content = file.file.read(20 * 1024 * 1024 + 1)
            return app.state.docflow.process_bytes(
                content,
                file.filename or "upload.bin",
                target=target,
                media_id=media_id,
                version_of_document_id=version_of_document_id,
            )
        except (DocFlowError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/docflow/jobs/async", status_code=202)
    def create_docflow_job_async(
        file: UploadFile = File(...),
        target: str = Form(default="auto"),
        media_id: str | None = Form(default=None),
        version_of_document_id: str | None = Form(default=None),
    ) -> dict[str, Any]:
        try:
            content = file.file.read(20 * 1024 * 1024 + 1)
            if not content:
                raise DocFlowError("上传文件不能为空")
            job_id = uuid.uuid4().hex
            filename = file.filename or "upload.bin"
            with _DOCFLOW_RUNS_LOCK:
                _DOCFLOW_RUNS[job_id] = {
                    "job_id": job_id,
                    "status": "running",
                    "progress": {"stage": "queued", "label": "已进入处理队列", "percent": 1},
                    "result": None,
                    "error": None,
                }

            def worker() -> None:
                try:
                    result = app.state.docflow.process_bytes(
                        content,
                        filename,
                        target=target,
                        media_id=media_id,
                        version_of_document_id=version_of_document_id,
                        progress_callback=lambda progress: _docflow_run_update(job_id, progress=progress),
                    )
                    _docflow_run_update(job_id, status="completed", progress={"stage": "completed", "label": "处理完成", "percent": 100}, result=result)
                except Exception as exc:
                    _docflow_run_update(job_id, status="failed", progress={"stage": "failed", "label": "处理失败", "percent": 100}, error=str(exc) or type(exc).__name__)

            threading.Thread(target=worker, name=f"docflow-{job_id[:8]}", daemon=True).start()
            return {"job_id": job_id, "status": "running", "progress": _DOCFLOW_RUNS[job_id]["progress"]}
        except (DocFlowError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/docflow/jobs/{job_id}")
    def get_docflow_job(job_id: str) -> dict[str, Any]:
        with _DOCFLOW_RUNS_LOCK:
            job = _DOCFLOW_RUNS.get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="找不到该处理任务")
            return dict(job)

    @app.get("/api/docflow/records")
    def docflow_records(page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": [], "total": 0, "page": page, "page_size": page_size, "database": "未配置"}
        items, total = store.list_jobs(limit=page_size, offset=(page - 1) * page_size)
        return {"items": items, "total": total, "page": page, "page_size": page_size, "database": f"{store.dialect}/{store.database_name}"}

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
        document_id: str | None = None,
        version_id: str | None = None,
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        store = getattr(app.state.docflow, "store", None)
        if store is None:
            return {"items": []}
        return {"items": store.list_candidates(document_id=document_id, version_id=version_id, status=status, limit=limit)}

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
        archive = store.archive_for_job(job_id) if store else None
        output_root = Path(app.state.docflow.output_dir).resolve()
        if not archive or not archive.is_file() or not archive.resolve().is_relative_to(output_root):
            raise HTTPException(status_code=404, detail="找不到该版本的 DocFlow 归档")
        return FileResponse(archive, media_type="application/gzip", filename=archive.name)

    @app.get("/api/docflow/media/{media_id}/download")
    def download_docflow_archive(media_id: str) -> FileResponse:
        try:
            archive = app.state.docflow.archive_path(media_id)
        except (DocFlowError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="找不到该媒体的 DocFlow 归档") from exc
        return FileResponse(archive, media_type="application/gzip", filename=archive.name)

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        scan_state = ctx().scan_state()
        if not scan_state["running"]:
            cached = ctx().cache.get("dashboard")
            if cached is not None:
                return cached
        documents = ctx().catalog.list()
        claims = [
            claim for claim in ctx().store.list_claims(limit=100000)
            if not _is_placeholder_claim(claim)
        ]
        pending = ctx().store.pending_reviews(limit=100000)
        category_counts = Counter(
            (record.metadata.get("category") or category_for(record.name))
            for record in documents
            if record.lifecycle != "deleted"
        )
        lifecycle_counts = Counter(record.lifecycle for record in documents)
        claim_status_counts = Counter(claim.verification_status for claim in claims)
        label_counts: Counter[str] = Counter()
        for record in documents:
            label_counts.update(
                "pending_review" if label == "claim_review" else label
                for label in record.metadata.get("maintenance_labels", [])
            )
        response = {
            "documents_total": len(documents),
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
        response = {
            "items": [_document_json(record) for record in records[start:start + page_size]],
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

    @app.get("/api/claims")
    def claims(
        search: str = "",
        lifecycle_status: str | None = None,
        verification_status: str | None = None,
        category: str | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        search = search if search.strip().casefold() not in {"null", "undefined"} else ""
        lifecycle_status = _clean_filter(lifecycle_status)
        verification_status = _clean_filter(verification_status)
        category = _clean_filter(category)
        params = {"search": search, "lifecycle_status": lifecycle_status, "verification_status": verification_status, "category": category, "page": page, "page_size": page_size}
        cached = ctx().cache.get("claims", params)
        if cached is not None:
            return cached
        records = ctx().catalog.list()
        doc_map = {record.doc_id: record for record in records}
        items = [
            claim for claim in ctx().store.list_claims(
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
                claim.subject, claim.predicate, claim.object, claim.quote, claim.doc_id,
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
        try:
            task = ctx().store.enqueue_claim_review(claim_id, payload.reason)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().cache.clear()
        return {
            "task_id": task.task_id,
            "claim_id": task.claim_id,
            "status": task.status,
            "message": "已加入人工核验队列，请到人工审批页面查看原文并处理。",
        }

    @app.get("/api/reviews")
    def reviews(search: str = "", status: str = "pending") -> dict[str, Any]:
        params = {"search": search, "status": status}
        cached = ctx().cache.get("reviews", params)
        if cached is not None:
            return cached
        details = ctx().store.pending_review_details(limit=100000) if status == "pending" else []
        if search.strip():
            needle = search.casefold()
            details = [
                detail for detail in details
                if needle in json.dumps(detail, ensure_ascii=False).casefold()
            ]
        response = {"items": [_review_json(detail) for detail in details], "total": len(details)}
        ctx().cache.set("reviews", response, params)
        return response

    @app.post("/api/reviews/{task_id}/decision")
    def review_decision(task_id: str, payload: ReviewDecision) -> dict[str, Any]:
        label = payload.label or payload.decision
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


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Screen knowledge maintenance service")
    parser.add_argument("--root", default=os.environ.get("RAG_SOURCE_ROOT", str(DEFAULT_ROOT)))
    parser.add_argument("--db", default=None)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9663)
    args = parser.parse_args()
    import uvicorn
    uvicorn.run(create_app(args.root, args.db, args.env_file), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
