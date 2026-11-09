from __future__ import annotations

import argparse
import json
import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rag_agent.catalog import DocumentNotFoundError, LocalDocumentCatalog
from rag_agent.llm import ModelConfigurationError, OpenAICompatibleClient, load_env_file
from rag_agent.maintenance import MaintenanceStore
from rag_agent.volcengine import KnowledgeBaseConfig, KnowledgeBaseOperationPlanner
from rag_agent.workflow import process_changed_documents, refresh_document_labels


WEB_ROOT = Path(__file__).resolve().parent
DEFAULT_ROOT = Path("/home/kali/app/original_knowledge")


class DocumentPayload(BaseModel):
    relative_path: str = Field(min_length=1, max_length=500)
    content: str = Field(default="")
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentUpdate(BaseModel):
    content: str
    metadata: dict[str, Any] | None = None


class ReviewDecision(BaseModel):
    decision: str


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


def _claim_json(claim: Any, *, category: str | None = None) -> dict[str, Any]:
    return {
        "claim_id": claim.claim_id,
        "doc_id": claim.doc_id,
        "version_id": claim.version_id,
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
        "resolved_at", "new_doc_id", "old_doc_id", "new_subject", "new_predicate",
        "new_object", "new_quote", "new_market", "old_subject", "old_predicate",
        "old_object", "old_quote", "old_market", "new_valid_from", "new_valid_to",
        "old_valid_from", "old_valid_to", "new_authority_level", "old_authority_level",
    )
    return {key: detail.get(key) for key in allowed}


class ScreenContext:
    def __init__(self, root: str | Path, db: str | Path | None, env_file: str | Path) -> None:
        load_env_file(env_file)
        root_value = Path(root).expanduser() if root else Path(os.environ.get("RAG_SOURCE_ROOT", DEFAULT_ROOT))
        db_value = db or os.environ.get("RAG_DATABASE_URL") or root_value / ".rag-agent-catalog.sqlite3"
        self.root = root_value
        self.db = db_value
        self.env_file = env_file
        self.catalog = LocalDocumentCatalog(self.root, self.db)
        self.store = MaintenanceStore(self.catalog.database)
        self._reconcile_lock = threading.RLock()
        self._last_reconcile_at = 0.0
        self._last_reconcile: Any | None = None

    def invalidate_reconcile(self) -> None:
        with self._reconcile_lock:
            self._last_reconcile_at = 0.0

    def reconcile(self, *, force: bool = False) -> Any:
        with self._reconcile_lock:
            now = time.monotonic()
            if not force and self._last_reconcile is not None and now - self._last_reconcile_at < 30:
                return self._last_reconcile
            self._last_reconcile = self.catalog.reconcile()
            self._last_reconcile_at = now
            return self._last_reconcile


def create_app(
    root: str | Path | None = None,
    db: str | Path | None = None,
    env_file: str | Path = ".env",
) -> FastAPI:
    context = ScreenContext(root or os.environ.get("RAG_SOURCE_ROOT", DEFAULT_ROOT), db, env_file)
    app = FastAPI(title="Screen 知识库维护平台", version="0.1.0")
    app.state.context = context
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
        return {"ok": True, "service": "screen", "root": str(ctx().root), "database": str(ctx().db)}

    @app.get("/api/dashboard")
    def dashboard() -> dict[str, Any]:
        reconciliation = ctx().reconcile()
        documents = ctx().catalog.list()
        claims = ctx().store.list_claims(limit=100000)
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
            label_counts.update(record.metadata.get("maintenance_labels", []))
        return {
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
            "labels": [{"name": key, "value": value} for key, value in label_counts.most_common()],
            "reconcile": {
                "added": len(reconciliation.added),
                "modified": len(reconciliation.modified),
                "unchanged": len(reconciliation.unchanged),
                "missing": len(reconciliation.missing),
            },
        }

    @app.get("/api/documents")
    def documents(
        search: str = "",
        lifecycle: str | None = None,
        label: str | None = None,
        category: str | None = None,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        ctx().reconcile()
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
        return {
            "items": [_document_json(record) for record in records[start:start + page_size]],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    @app.post("/api/documents", status_code=201)
    def create_document(payload: DocumentPayload) -> dict[str, Any]:
        try:
            record = ctx().catalog.create(payload.relative_path, payload.content, metadata=payload.metadata)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().invalidate_reconcile()
        return _document_json(record, content=payload.content)

    @app.get("/api/documents/{doc_id}")
    def get_document(doc_id: str) -> dict[str, Any]:
        try:
            record = ctx().catalog.get(doc_id)
            content = ctx().catalog.read_version(f"{doc_id}:v{record.version}")
        except (DocumentNotFoundError, KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _document_json(record, content=content)

    @app.put("/api/documents/{doc_id}")
    def update_document(doc_id: str, payload: DocumentUpdate) -> dict[str, Any]:
        try:
            record = ctx().catalog.update(doc_id, payload.content, metadata=payload.metadata)
        except (DocumentNotFoundError, ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ctx().invalidate_reconcile()
        return _document_json(record, content=payload.content)

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str) -> dict[str, Any]:
        try:
            record = ctx().catalog.delete(doc_id)
        except (DocumentNotFoundError, OSError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        ctx().invalidate_reconcile()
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
        records = ctx().catalog.list()
        doc_map = {record.doc_id: record for record in records}
        items = ctx().store.list_claims(
            lifecycle_status=lifecycle_status,
            verification_status=verification_status,
            limit=100000,
        )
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
            filtered.append(_claim_json(claim, category=doc_category))
        total = len(filtered)
        start = (page - 1) * page_size
        return {"items": filtered[start:start + page_size], "total": total, "page": page, "page_size": page_size}

    @app.get("/api/reviews")
    def reviews(search: str = "", status: str = "pending") -> dict[str, Any]:
        details = ctx().store.pending_review_details(limit=100000) if status == "pending" else []
        if search.strip():
            needle = search.casefold()
            details = [
                detail for detail in details
                if needle in json.dumps(detail, ensure_ascii=False).casefold()
            ]
        return {"items": [_review_json(detail) for detail in details], "total": len(details)}

    @app.post("/api/reviews/{task_id}/decision")
    def review_decision(task_id: str, payload: ReviewDecision) -> dict[str, Any]:
        try:
            task = ctx().store.decide_review(task_id, payload.decision)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        claim_ids = {task.claim_id}
        if task.other_claim_id:
            claim_ids.add(task.other_claim_id)
        refresh_document_labels(ctx().catalog, ctx().store, ctx().store.document_ids_for_claims(claim_ids))
        return {"task_id": task.task_id, "status": task.status, "resolution": task.resolution}

    @app.post("/api/process")
    def process() -> dict[str, Any]:
        try:
            ctx().invalidate_reconcile()
            agent = OpenAICompatibleClient.from_environment(ctx().env_file)
            config = KnowledgeBaseConfig(
                project=os.environ.get("VIKING_PROJECT", "FS_RAG"),
                collection=os.environ.get("VIKING_COLLECTION", "FS_RAG"),
                tos_bucket=os.environ.get("TOS_BUCKET", "<TODO_TOS_BUCKET>"),
                tos_prefix=os.environ.get("TOS_PREFIX", "<TODO_TOS_PREFIX>"),
            )
            return process_changed_documents(
                ctx().catalog,
                ctx().store,
                agent,
                KnowledgeBaseOperationPlanner(config),
            )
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
