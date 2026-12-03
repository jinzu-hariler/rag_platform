"""Read-only publication view: ledger history is distinct from live cloud assets."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncError
from web.tos_storage import connection_info, storage


def _tos_state(reference):
    if not reference:
        return "not_recorded", None
    uri = urlsplit(reference)
    if uri.scheme:
        if uri.scheme != "tos" or uri.netloc != connection_info()["bucket"]:
            return "unknown", "对象所属桶与当前配置不同，未核实"
        key = unquote(uri.path.lstrip("/"))
    else:
        key = reference
    try:
        with storage() as (client, bucket):
            client.head_object(bucket, key)
        return "present", None
    except HTTPException as exc:
        return ("missing", "云端 TOS 对象已不存在") if exc.status_code == 404 else ("unknown", str(exc.detail))


def _cloud_state(syncer, remote_id):
    if not remote_id:
        return "not_registered", None
    try:
        config = syncer._config()
        data = syncer._knowledge_request(config, "/api/knowledge/doc/info", {
            **syncer._knowledge_target(config), "doc_id": remote_id,
        }).get("data") or {}
        status = data.get("status") or {}
        process = str(status.get("process_status"))
        if process == "0":
            return "present", None
        if process == "1":
            return "failed", status.get("failed_msg") or "云端解析失败"
        return "processing", None
    except KnowledgeSyncError as exc:
        if exc.status_code == 404 or exc.document_missing:
            return "missing", "云端知识库文档已不存在"
        return "unknown", str(exc)


def publication_status(store, catalog, *, verify_cloud=False):
    records = {record.doc_id: record for record in catalog.list(lifecycle="active")
               if record.metadata.get("ingest_source") == "docflow_knowledge_base"}
    objects = store.list_kb_sync_objects(limit=200)
    tracked = {(item["document_id"], item["version_id"]) for item in objects}
    for record in records.values():
        version_id = f"{record.doc_id}:v{record.version}"
        if (record.doc_id, version_id) in tracked:
            continue
        metadata = record.metadata
        labels = set(metadata.get("maintenance_labels") or [])
        if "pending_review" in labels or metadata.get("maintenance_status") == "pending_review":
            phase, reason = "pending_review", "存在待审批的差异，请先处理人工审批"
        elif metadata.get("maintenance_needs_scan") or metadata.get("maintenance_version") != record.version:
            phase, reason = "awaiting_extraction", "本地台账保留此版本；请先在录入记录完成健康扫描"
        elif metadata.get("maintenance_gate") != "ready" or labels.intersection({"conflict", "duplicate", "to_delete", "scan_error", "unscanned"}):
            phase, reason = "blocked", "当前版本未通过健康门禁，不能发布"
        else:
            phase, reason = "ready_to_sync", "已通过健康门禁，可立即同步"
        objects.append({
            "document_id": record.doc_id, "version_id": version_id, "filename": record.name,
            "object_key": metadata.get("knowledge_raw_tos_uri"), "content_sha256": record.content_hash,
            "remote_document_id": None, "status": phase, "reason": reason, "last_synced_at": None,
        })

    for item in objects:
        record = records.get(item["document_id"])
        item["is_current"] = bool(record and item["version_id"] == f"{record.doc_id}:v{record.version}")
        item["recorded_status"] = item["status"]
        item["filename"] = (record.name if record else None) or item.get("filename") or PurePosixPath(item.get("object_key") or item["document_id"]).name
        item.update(tos_state="unknown" if item.get("object_key") else "not_recorded",
                    knowledge_state="unknown" if item.get("remote_document_id") else "not_registered",
                    checked_at=None, verification_error=None)

    def verify(item):
        tos_state, tos_error = _tos_state(item.get("object_key"))
        cloud_state, cloud_error = _cloud_state(ArkKnowledgeSyncer(store, catalog), item.get("remote_document_id"))
        item.update(tos_state=tos_state, knowledge_state=cloud_state,
                    checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    verification_error="；".join(error for error in (tos_error, cloud_error) if error) or None)
        if item["status"] == "succeeded" and "missing" in (tos_state, cloud_state):
            item["status"] = "cloud_missing"
        return item

    if verify_cloud:
        # Only verify versions still in use or awaiting retirement. Historical
        # task results remain available without presenting them as live assets.
        current = [item for item in objects if item["is_current"] or item["status"] == "pending_delete"]
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(verify, current))
    return {"latest_run": store.latest_kb_sync_run(), "objects": objects}
