"""Read-only cloud knowledge diagnostics; never import or delete remote documents."""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
from web.tos_storage import same_origin


router = APIRouter(prefix="/api/knowledge/cloud", tags=["Cloud knowledge"], dependencies=[Depends(same_origin)])


def connection():
    config = KnowledgeSyncConfig.from_environment()
    return config, ArkKnowledgeSyncer(None, None, config)


def _document_rows(documents: list[dict]) -> list[dict]:
    rows = []
    for doc in documents:
        status = doc.get("status") or {}
        rows.append({
            "doc_id": doc.get("doc_id"), "name": doc.get("doc_name"),
            "type": doc.get("doc_type"), "tos_path": doc.get("tos_path"),
            "process_status": status.get("process_status"), "error": status.get("failed_msg"),
        })
    return rows


@router.get("")
def list_cloud_documents(
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=200),
) -> dict:
    try:
        config, client = connection()
        target = client._knowledge_target(config)
        info = client._knowledge_request(config, "/api/knowledge/collection/info", target).get("data") or {}
        query = q.strip().casefold()
        if query:
            matches = []
            scan_offset = 0
            remote_total = None
            batch_size = 100
            while remote_total is None or scan_offset < remote_total:
                docs = client._knowledge_request(config, "/api/knowledge/doc/list", {
                    **target, "offset": scan_offset, "limit": batch_size,
                }).get("data") or {}
                remote_docs = docs.get("doc_list", [])
                remote_total = max(int(docs.get("total_num", 0) or 0), scan_offset + len(remote_docs))
                for row in _document_rows(remote_docs):
                    searchable = " ".join(str(row.get(field) or "") for field in ("name", "tos_path", "doc_id"))
                    if query in searchable.casefold():
                        matches.append(row)
                if not remote_docs:
                    break
                scan_offset += len(remote_docs)
            total = len(matches)
            items = matches[offset:offset + limit]
        else:
            docs = client._knowledge_request(config, "/api/knowledge/doc/list", {
                **target, "offset": offset, "limit": limit,
            }).get("data") or {}
            total = docs.get("total_num", 0)
            items = _document_rows(docs.get("doc_list", []))
        return {
            "connected": True, "name": info.get("collection_name"), "project": info.get("project"),
            "resource_id": info.get("resource_id"), "total": total,
            "items": items, "offset": offset, "limit": limit, "query": q, "error": None,
        }
    except KnowledgeSyncError as exc:
        return {"connected": False, "items": [], "total": 0, "error": str(exc)}


class SearchQuery(BaseModel):
    query: str = Field(min_length=1, max_length=1000)


@router.post("/search")
def search_cloud(query: SearchQuery) -> dict:
    if not query.query.strip():
        raise HTTPException(400, "请输入检索问题")
    try:
        config, client = connection()
        response = client._knowledge_request(config, "/api/knowledge/collection/search_knowledge", {
            **client._knowledge_target(config), "query": query.query.strip(), "limit": 3,
            "pre_processing": {"rewrite": False}, "post_processing": {"rerank_switch": False},
        })
        data = response.get("data") or {}
        return {"name": data.get("collection_name"), "items": [
            {"id": item.get("id"), "content": item.get("content"), "score": item.get("score"),
             "document": (item.get("doc_info") or {}).get("doc_name")}
            for item in data.get("result_list", [])
        ]}
    except KnowledgeSyncError as exc:
        raise HTTPException(502, str(exc)) from None
