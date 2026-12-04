"""Adopt existing knowledge-prefix objects through the normal review gate."""
from __future__ import annotations

import hashlib
import threading
from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from rag_agent.document_identity import IdentityChoiceRequired

from web.knowledge_sync import KnowledgeSyncConfig
from web.tos_storage import file_info, same_origin, storage

router = APIRouter(prefix="/api/knowledge/import", tags=["小桶导入"], dependencies=[Depends(same_origin)])
_ADOPTION_LOCK = threading.Lock()


def checked_key(key: str) -> str:
    config = KnowledgeSyncConfig.from_environment()
    prefix = config.tos_prefix.rstrip("/") + "/"
    if not key.startswith(prefix) or any(part in {".", ".."} for part in key.split("/")):
        raise HTTPException(400, "仅允许导入配置的知识小桶前缀，不支持原件区和媒体区")
    if PurePosixPath(key).suffix.lower() not in {".md", ".txt"}:
        raise HTTPException(415, "首期小桶导入支持 UTF-8 Markdown / TXT，请先转换其他格式")
    return key


class ObjectSelection(BaseModel):
    key: str
    etag: str = ""


def read_selected(selection: ObjectSelection) -> dict:
    key = checked_key(selection.key)
    with storage() as (client, bucket):
        head = client.head_object(bucket, key)
        if selection.etag and selection.etag != head.etag:
            raise HTTPException(412, "预检后对象已变化，请重新预检")
        if head.content_length > 1024 * 1024:
            raise HTTPException(413, "单篇知识文本不能超过 1 MB")
        response = client.get_object(bucket, key, if_match=head.etag)
        raw = response.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(415, "仅支持 UTF-8 文本") from None
        if not text.strip():
            raise HTTPException(400, "文件正文为空")
        return {"key": key, "etag": head.etag, "content_sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw), "content": text, "bucket": bucket}


@router.get("")
def available(request: Request, continuation_token: str | None = None, limit: int = Query(50, ge=1, le=100)):
    config = KnowledgeSyncConfig.from_environment()
    tracked = {row["object_key"]: row for row in request.app.state.docflow.store.list_kb_sync_objects(limit=5000)}
    adopted = {row.metadata["tos_import_source"]["key"]: row.metadata.get("maintenance_status", "unscanned")
               for row in request.app.state.context.catalog.list(lifecycle="active")
               if isinstance(row.metadata.get("tos_import_source"), dict) and row.metadata["tos_import_source"].get("key")}
    with storage() as (client, bucket):
        response = client.list_objects_type2(bucket, prefix=config.tos_prefix.rstrip("/") + "/",
                                             continuation_token=continuation_token, max_keys=limit, list_only_once=True)
        return {"prefix": config.tos_prefix, "bucket": bucket, "items": [
            {**file_info(item), "tracked_status": tracked.get(item.key, {}).get("status"),
             "adoption_status": adopted.get(item.key),
             "supported": PurePosixPath(item.key).suffix.lower() in {".md", ".txt"}}
            for item in response.contents], "next_token": response.next_continuation_token if response.is_truncated else None}


@router.post("/preflight")
def preflight(selection: ObjectSelection):
    result = read_selected(selection)
    result.pop("content")
    return result


@router.post("")
def adopt(request: Request, selection: ObjectSelection):
    if not selection.etag:
        raise HTTPException(400, "请先预检并提交对象 ETag")
    selected = read_selected(selection)
    context = request.app.state.context
    store = request.app.state.docflow.store
    tracked = next((row for row in store.list_kb_sync_objects(limit=5000)
                    if row["object_key"] == selected["key"] and row["content_sha256"] == selected["content_sha256"]
                    and row["status"] == "succeeded"), None)
    if tracked:
        return {"reused": True, "document_id": tracked["document_id"], "status": "succeeded", "message": "该对象已发布，未重复注册"}
    source_id = hashlib.sha256(f"{selected['bucket']}/{selected['key']}:{selected['etag']}".encode()).hexdigest()
    with _ADOPTION_LOCK:
        existing = next((row for row in context.catalog.list() if row.metadata.get("tos_import_identity") == source_id), None)
        reused = existing is not None
        if not existing:
            path = PurePosixPath(selected["key"])
            filename = f"{path.stem}-{source_id[:8]}.md"
            try:
                result = context.ingest_knowledge_markdown(filename, selected["content"])
            except IdentityChoiceRequired as exc:
                raise HTTPException(409, "该对象与已有文档可能存在修订关系，请下载后从文件录入入口核对差异并确认归属") from exc
            existing = context.catalog.get(result["document_id"])
            context.catalog.update_metadata(existing.doc_id, {**existing.metadata,
                "tos_import_identity": source_id, "tos_import_source": {k: v for k, v in selected.items() if k != "content"}},
                expected_version=existing.version)
    if existing.lifecycle != "active":
        raise HTTPException(409, "此来源已纳管但处于删除状态，请先恢复对应文档")
    scan = context.queue_document_scan(existing.doc_id)
    if scan["mode"] == "scan_running":
        return {"reused": reused, "document_id": existing.doc_id, "status": "awaiting_scan", "scan": scan,
                "message": "文件已纳管；其他扫描正在进行，请稍后对本文件再次提交扫描。原对象保持不变。"}
    if scan["mode"] == "already_scanned":
        return {"reused": reused, "document_id": existing.doc_id, "status": existing.metadata.get("maintenance_status"),
                "message": "该来源已完成扫描，请查看录入记录中的健康结论，通过门禁后再同步发布。"}
    return {"reused": reused, "document_id": existing.doc_id,
            "status": "scanning", "scan": scan, "message": "已纳管并提交健康扫描；通过后可点击立即同步发布。原对象保持不变。"}
