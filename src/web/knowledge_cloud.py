"""Read-only cloud knowledge diagnostics; never import or delete remote documents."""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
from web.tos_storage import same_origin


router = APIRouter(prefix="/api/knowledge/cloud", tags=["Cloud knowledge"], dependencies=[Depends(same_origin)])


def connection():
    config = KnowledgeSyncConfig.from_environment()
    return config, ArkKnowledgeSyncer(None, None, config)


@router.get("")
def list_cloud_documents(offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)) -> dict:
    try:
        config, client = connection()
        target = client._knowledge_target(config)
        info = client._knowledge_request(config, "/api/knowledge/collection/info", target).get("data") or {}
        docs = client._knowledge_request(config, "/api/knowledge/doc/list", {**target, "offset": offset, "limit": limit}).get("data") or {}
        items = []
        for doc in docs.get("doc_list", []):
            status = doc.get("status") or {}
            items.append({
                "doc_id": doc.get("doc_id"), "name": doc.get("doc_name"),
                "type": doc.get("doc_type"), "tos_path": doc.get("tos_path"),
                "process_status": status.get("process_status"), "error": status.get("failed_msg"),
            })
        return {
            "connected": True, "name": info.get("collection_name"), "project": info.get("project"),
            "resource_id": info.get("resource_id"), "total": docs.get("total_num", 0),
            "items": items, "offset": offset, "error": None,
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
