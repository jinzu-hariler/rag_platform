"""Business-facing version assets; the existing ledgers remain the source of truth."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from rag_agent.catalog import DocumentNotFoundError
from rag_agent.catalog import ConcurrentModificationError
from web.file_management import version_content
from web.docflow_store import LIBRARY_DELETE_REASON, DocFlowStoreError
from web.tos_storage import same_origin
from web.library_originals import (
    LibraryOriginalError, OriginalObject, collect_originals, delete_originals,
    document_original_lock, restore_original_objects, restore_originals,
)

router = APIRouter(prefix="/api/library", tags=["文件库"], dependencies=[Depends(same_origin)])
SOURCE_KEYS = ("knowledge_source_filename", "knowledge_source_sha256")
INLINE_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp", ".bmp": "image/bmp",
                ".md": "text/plain", ".txt": "text/plain"}
logger = logging.getLogger(__name__)


def _log_unexpected_file_library_error(action: str, kind: str, document_id: str) -> str:
    error_id = uuid4().hex[:12]
    logger.exception(
        "Unexpected file-library operation error_id=%s action=%s kind=%s document_id=%s",
        error_id, action, kind, document_id,
    )
    return error_id


@router.post("/batch")
def batch_file_action(request: Request, payload: dict = Body(...)):
    """Apply an existing per-file lifecycle action to selected file records."""
    action = payload.get("action")
    items = payload.get("items")
    if action not in {"delete", "restore", "permanent_delete"}:
        raise HTTPException(422, "action 必须是 delete、restore 或 permanent_delete")
    if not isinstance(items, list) or not items or len(items) > 100:
        raise HTTPException(422, "items 必须包含 1 到 100 个文件")

    results = []
    for item in items:
        if not isinstance(item, dict):
            results.append({"ok": False, "message": "条目格式无效"})
            continue
        kind, document_id = item.get("kind"), item.get("document_id")
        version_id = item.get("expected_version_id")
        if kind not in {"knowledge_base", "media"} or not document_id or not version_id:
            results.append({"kind": kind, "document_id": document_id, "ok": False,
                            "message": "缺少文件类型、文档 ID 或版本 ID"})
            continue
        try:
            with document_original_lock(kind, str(document_id)):
                if action == "delete":
                    result = _delete_file_locked(request, kind, str(document_id), str(version_id))
                elif action == "restore":
                    result = _restore_file_locked(request, kind, str(document_id), str(version_id))
                else:
                    result = _permanently_delete_file_locked(request, kind, str(document_id), str(version_id))
            results.append({"kind": kind, "document_id": document_id, "ok": True, "result": result})
        except HTTPException as exc:
            results.append({"kind": kind, "document_id": document_id, "ok": False,
                            "skipped": action == "permanent_delete" and exc.status_code == 404,
                            "status_code": exc.status_code,
                            "message": ("数据库记录已不存在；本次未执行云端清理，请核对关联发布台账"
                                        if action == "permanent_delete" and exc.status_code == 404
                                        else str(exc.detail))})
        except Exception:
            error_id = _log_unexpected_file_library_error(action, str(kind), str(document_id))
            results.append({"kind": kind, "document_id": document_id, "ok": False,
                            "status_code": 500,
                            "message": f"该文件处理异常（错误编号 {error_id}）；已记录详细原因，请刷新状态后重试"})
    skipped = sum(1 for item in results if item.get("skipped"))
    failed = sum(1 for item in results if not item.get("ok") and not item.get("skipped"))
    return {"action": action, "succeeded": sum(1 for item in results if item.get("ok")),
            "failed": failed, "skipped": skipped, "results": results}


@router.delete("/{kind}/{document_id}")
def delete_file(request: Request, kind: str, document_id: str,
                expected_version_id: str = Query(..., min_length=1)):
    with document_original_lock(kind, document_id):
        return _delete_file_locked(request, kind, document_id, expected_version_id)


def _delete_file_locked(request: Request, kind: str, document_id: str, expected_version_id: str):
    sync_lock = _acquire_knowledge_sync(request, kind)
    try:
        return _delete_file_under_sync_lock(request, kind, document_id, expected_version_id)
    finally:
        if sync_lock:
            sync_lock.release()


def _delete_file_under_sync_lock(request: Request, kind: str, document_id: str, expected_version_id: str):
    context = request.app.state.context
    removed = []
    deleted_count = 0
    shared = 0
    publication_items = []
    if kind == "knowledge_base":
        try:
            record = context.catalog.get(document_id)
            if record.lifecycle == "deleted" and expected_version_id == f"{document_id}:v{record.version}":
                return {"status": "deleted", "document_id": document_id,
                        "affected_versions": len(context.catalog.list_versions(record.doc_id)),
                        "tos_originals_deleted": 0, "tos_small_bucket_documents_deleted": 0,
                        "tos_originals_shared": 0,
                        "message": "文件已在回收站中"}
            if record.lifecycle != "active" or expected_version_id != f"{document_id}:v{record.version}":
                raise ConcurrentModificationError("文件不存在、已移入回收站或版本已变化，请刷新后重试")
            removable, shared = collect_originals(request, kind, document_id)
            publication_items = [item for item in removable if item.role == "kb_sync_publication"]
            _mark_publication_withdrawals(request, publication_items)
            try:
                deleted_count, removed = delete_originals(removable)
            except LibraryOriginalError:
                _resolve_publication_withdrawals(request, publication_items, deleted=False)
                raise
            _resolve_publication_withdrawals(request, publication_items, deleted=True)
            record = context.catalog.soft_delete(document_id, expected_version_id=expected_version_id)
        except DocumentNotFoundError:
            _restore_after_failed_delete(request, removed, publication_items, "文件状态已变化")
            raise HTTPException(404, "文件不存在") from None
        except ConcurrentModificationError as exc:
            _restore_after_failed_delete(request, removed, publication_items, "文件版本已变化")
            raise HTTPException(409, str(exc)) from exc
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
        except Exception as exc:
            _restore_after_failed_delete(request, removed, publication_items, "文件状态更新失败")
            raise HTTPException(500, f"文件仍保持原状态：{exc}") from exc
        versions = len(context.catalog.list_versions(record.doc_id))
    elif kind == "media":
        try:
            store = request.app.state.docflow.store
            rows = store.list_versions(document_id)
            current = next((row for row in rows if row["is_current"]), None)
            if (not current or current["version_id"] != expected_version_id
                    or current["record_state"] in {"deleted", "pending_delete", "purged"}):
                raise DocFlowStoreError("文件不存在或版本已变化，请刷新后重试")
            removable, shared = collect_originals(request, kind, document_id)
            deleted_count, removed = delete_originals(removable)
            versions = store.change_library_deletion(document_id, expected_version_id)
            if versions == 0:
                raise DocFlowStoreError("文件已在回收站中；未变更 TOS 原件")
        except DocFlowStoreError as exc:
            _restore_after_failed_delete(request, removed, publication_items, "文件状态未变更")
            raise HTTPException(409, str(exc)) from exc
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
        except Exception as exc:
            _restore_after_failed_delete(request, removed, publication_items, "文件状态更新失败")
            raise HTTPException(500, f"文件仍保持原状态：{exc}") from exc
    else:
        raise HTTPException(400, "未知文件类型")
    context.cache.clear()
    small_deleted = sum(item.role == "kb_sync_publication" for item in removed)
    originals_deleted = sum(item.role == "original" for item in removed)
    return {"status": "deleted", "document_id": document_id, "affected_versions": versions,
            "tos_originals_deleted": originals_deleted, "tos_small_bucket_documents_deleted": small_deleted,
            "tos_originals_shared": shared,
            "message": "已移入回收站；平台原件和知识库小桶发布文档已从 TOS 删除，本地原件仍保留以供恢复"}


@router.post("/{kind}/{document_id}/restore")
def restore_file(request: Request, kind: str, document_id: str,
                 expected_version_id: str = Query(..., min_length=1)):
    with document_original_lock(kind, document_id):
        return _restore_file_locked(request, kind, document_id, expected_version_id)


def _restore_file_locked(request: Request, kind: str, document_id: str, expected_version_id: str):
    sync_lock = _acquire_knowledge_sync(request, kind)
    try:
        return _restore_file_under_sync_lock(request, kind, document_id, expected_version_id)
    finally:
        if sync_lock:
            sync_lock.release()


def _restore_file_under_sync_lock(request: Request, kind: str, document_id: str, expected_version_id: str):
    context = request.app.state.context
    restored_count = 0
    small_bucket_restored = 0
    if kind == "knowledge_base":
        try:
            record = context.catalog.get(document_id)
            if record.lifecycle != "deleted" or expected_version_id != f"{document_id}:v{record.version}":
                raise ConcurrentModificationError("文件不在回收站或版本已变化，请刷新后重试")
            restore_objects, _shared = collect_originals(request, kind, document_id, restoring=True)
            # A missing object is re-created and SHA-256 verified before exposing the file.
            restored_items = restore_original_objects(restore_objects)
            restored_count = len(restored_items)
            small_bucket_restored = sum(item.role == "kb_sync_publication" for item in restored_items)
            _resolve_publication_withdrawals(
                request, [item for item in restore_objects if item.role == "kb_sync_publication"], deleted=False,
            )
            context.catalog.restore(document_id, expected_version_id=expected_version_id, recheck=True)
        except DocumentNotFoundError:
            raise HTTPException(404, "文件不存在或已超过保留期") from None
        except ConcurrentModificationError as exc:
            raise HTTPException(409, str(exc)) from exc
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
    elif kind == "media":
        try:
            store = request.app.state.docflow.store
            rows = store.list_versions(document_id)
            current = next((row for row in rows if row["is_current"]), None)
            if not current or current["version_id"] != expected_version_id or current["record_state"] not in {"deleted", "pending_delete"}:
                raise DocFlowStoreError("文件不在回收站或版本已变化，请刷新后重试")
            restore_objects, _shared = collect_originals(request, kind, document_id, restoring=True)
            restored_items = restore_original_objects(restore_objects)
            restored_count = len(restored_items)
            store.change_library_deletion(document_id, expected_version_id, restore=True)
        except DocFlowStoreError as exc:
            raise HTTPException(409, str(exc)) from exc
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
    else:
        raise HTTPException(400, "未知文件类型")
    context.cache.clear()
    return {"status": "restored", "document_id": document_id, "published": False,
            "tos_originals_restored": restored_count,
            "tos_small_bucket_documents_restored": small_bucket_restored,
            "message": "文件与原版本已恢复，不增加版本；TOS 原件已从数据库资产校验并补回；需重新检查，不自动恢复发布"}


def _acquire_knowledge_sync(request: Request, kind: str):
    if kind != "knowledge_base":
        return None
    lock = getattr(request.app.state, "docflow_kb_sync_lock", None)
    if lock is not None and not lock.acquire(blocking=False):
        raise HTTPException(409, "知识库同步正在运行，请稍后再执行文件库删除或恢复")
    return lock


def _mark_publication_withdrawals(request: Request, items) -> None:
    store = request.app.state.docflow.store
    from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
    try:
        active_target = ArkKnowledgeSyncer.target_json(KnowledgeSyncConfig.from_environment())
    except KnowledgeSyncError as exc:
        raise LibraryOriginalError(f"当前知识库目标未配置完整，拒绝删除其 TOS 发布对象：{exc}") from exc
    marked = []
    try:
        for item in items:
            row = store.get_kb_sync_object_by_key(item.key)
            if not row or row.get("document_id") != item.meta.get("document_id"):
                raise LibraryOriginalError(f"知识库小桶对象缺少匹配的发布台账：{item.key}")
            if row.get("target_json") != active_target:
                raise LibraryOriginalError(f"知识库小桶对象属于其他发布目标，拒绝删除：{item.key}")
            if row.get("withdrawal_json"):
                raise LibraryOriginalError(f"知识库小桶对象已有待撤回任务：{item.key}")
            store.mark_kb_sync_object_pending_delete(item.key, target_json=active_target)
            marked.append(item)
    except Exception:
        _resolve_publication_withdrawals(request, marked, deleted=False)
        raise


def _resolve_publication_withdrawals(request: Request, items, *, deleted: bool) -> None:
    store = request.app.state.docflow.store
    for item in items:
        row = store.get_kb_sync_object_by_key(item.key)
        if row and row.get("withdrawal_json"):
            store.resolve_kb_sync_object_delete(item.key, deleted=deleted)


def _restore_after_failed_delete(request: Request, removed, publication_items, reason: str) -> None:
    if removed:
        try:
            restore_originals(removed)
        except LibraryOriginalError as exc:
            raise HTTPException(502, f"{reason}，补偿恢复 TOS 原件失败：{exc}") from exc
    try:
        _resolve_publication_withdrawals(request, publication_items, deleted=False)
    except Exception as exc:
        raise HTTPException(502, f"{reason}，回滚知识库撤回标记失败：{exc}") from exc


@router.delete("/{kind}/{document_id}/permanent")
def permanently_delete_file(request: Request, kind: str, document_id: str,
                            expected_version_id: str = Query(..., min_length=1)):
    """Empty one recycle-bin entry after its managed cloud publication is retired."""
    with document_original_lock(kind, document_id):
        return _permanently_delete_file_locked(request, kind, document_id, expected_version_id)


def _permanently_delete_file_locked(request: Request, kind: str, document_id: str,
                                    expected_version_id: str):
    sync_lock = _acquire_knowledge_sync(request, kind)
    try:
        return _permanently_delete_file(request, kind, document_id, expected_version_id)
    except HTTPException:
        raise
    except Exception as exc:
        error_id = _log_unexpected_file_library_error("permanent_delete", kind, document_id)
        raise HTTPException(
            500,
            f"永久清理异常（错误编号 {error_id}）；服务端已记录详细原因，请刷新状态确认后重试",
        ) from exc
    finally:
        if sync_lock:
            sync_lock.release()


def _permanently_delete_file(request: Request, kind: str, document_id: str,
                             expected_version_id: str):
    context = request.app.state.context
    processor = request.app.state.docflow
    if kind == "knowledge_base":
        try:
            record = context.catalog.get(document_id)
        except DocumentNotFoundError:
            raise HTTPException(404, "文件不存在") from None
        if record.lifecycle != "deleted":
            raise HTTPException(409, "只能永久删除回收站中的文件")
        if expected_version_id != f"{document_id}:v{record.version}":
            raise HTTPException(409, "文件版本已变化，请刷新后重试")

        objects = processor.store.list_kb_sync_objects(limit=5000)
        if len(objects) >= 5000:
            raise HTTPException(409, "知识库发布台账超过安全核对上限，请先缩小台账范围")
        linked = [item for item in objects if item.get("document_id") == document_id]
        from web.knowledge_retirement import retire_publications
        from web.knowledge_sync import KnowledgeSyncError
        try:
            retire_publications(processor.store, linked, objects)
        except (KnowledgeSyncError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc

        prefix = os.environ.get("DOCFLOW_KB_SMALL_PREFIX", "docflow-kb-small").strip("/")
        bucket = os.environ.get("TOS_BUCKET", "").strip()
        try:
            to_delete, shared_originals = collect_originals(request, kind, document_id)
        except LibraryOriginalError as exc:
            raise HTTPException(409, str(exc)) from exc
        shared_publications = 0
        for item in linked:
            key = str(item.get("object_key") or "")
            if not key:
                continue
            try:
                target = json.loads(item.get("target_json") or 'null')
            except (TypeError, ValueError):
                target = None
            if not isinstance(target, dict):
                raise HTTPException(409, '发布历史缺少有效的 TOS 目标，无法核实其副本；文件已保留')
            if (target.get('bucket') != bucket or target.get('prefix') != prefix
                    or str(target.get('region', '')).replace('cn-cn-', 'cn-', 1)
                    != os.environ.get('TOS_REGION', 'cn-beijing').replace('cn-cn-', 'cn-', 1)):
                raise HTTPException(409, '历史发布副本属于其他 TOS 桶或前缀，请恢复对应配置后重试；文件已保留')
            if (not prefix or not key.startswith(f"{prefix}/")
                    or "\\" in key or any(part in {"", ".", ".."} for part in key.split("/"))):
                raise HTTPException(409, "发布台账中的对象不在知识库小桶前缀内，拒绝自动删除")
            publication_shared = any(item.get("object_key") == key and item.get("document_id") != document_id for item in objects)
            if publication_shared:
                shared_publications += 1
                continue
            content = context.catalog.read_version(item["version_id"]).encode("utf-8")
            digest = hashlib.sha256(content).hexdigest()
            if digest != item.get("content_sha256"):
                raise HTTPException(409, f"知识库小桶对象与本地版本哈希不符，拒绝删除：{key}")
            uri = f"tos://{bucket}/{quote(key, safe='/')}"
            to_delete.append(OriginalObject(uri, bucket, key, digest, content))
        try:
            deleted_tos, removed = delete_originals(to_delete)
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
        try:
            versions = context.catalog.purge_document(document_id, expected_version_id=expected_version_id)
        except (DocumentNotFoundError, ConcurrentModificationError) as exc:
            try:
                restore_originals(removed)
            except LibraryOriginalError as restore_exc:
                raise HTTPException(502, f"数据库未删除，补回 TOS 对象失败：{restore_exc}") from restore_exc
            raise HTTPException(409, str(exc)) from exc
        except Exception as exc:
            try:
                restore_originals(removed)
            except LibraryOriginalError as restore_exc:
                raise HTTPException(502, f"数据库清理失败，补回 TOS 对象失败：{restore_exc}") from restore_exc
            raise HTTPException(500, f"数据库清理失败，TOS 对象已补回：{exc}") from exc
        context.cache.clear()
        return {"status": "purged", "document_id": document_id, "deleted_versions": versions,
                "cloud_index_retired": True, "tos_objects_deleted": deleted_tos,
                "tos_shared_objects_retained": shared_publications,
                "tos_originals_shared": shared_originals}

    if kind == "media":
        versions = processor.store.list_versions(document_id)
        if not versions:
            raise HTTPException(404, "文件不存在")
        current = next((item for item in versions if item["is_current"]), None)
        if not current or current["version_id"] != expected_version_id:
            raise HTTPException(409, "文件版本已变化，请刷新后重试")
        if any(item["record_state"] not in {"deleted", "pending_delete", "purged"} for item in versions):
            raise HTTPException(409, "只能永久删除已完整移入回收站的文件")
        jobs = []
        offset = 0
        while True:
            page, total = processor.store.list_jobs(limit=200, offset=offset, search=document_id,
                                                   route_target="media", include_terminal=True)
            jobs.extend(item for item in page if item.get("document_id") == document_id)
            offset += len(page)
            if offset >= total or not page:
                break
        head_job = next((item for item in jobs if item.get('is_current')), None)
        if not head_job or not str(head_job.get('record_state_reason') or '').startswith(LIBRARY_DELETE_REASON):
            raise HTTPException(409, "该文件并非由文件库移入回收站，拒绝清除")
        try:
            processor.store.physically_delete_terminal_versions(
                {(document_id, item['version_id']) for item in versions}, validate_only=True,
            )
            collect_originals(request, kind, document_id)
        except (DocFlowStoreError, LibraryOriginalError) as exc:
            raise HTTPException(409, str(exc)) from exc
        from web.media_package_lifecycle import purge_package
        for item in versions:
            purge_package(request, document_id, item['version_id'])
        try:
            result = processor.permanently_delete_jobs([item["job_id"] for item in jobs])
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc
        if result.get("errors"):
            raise HTTPException(502, "部分云端对象删除失败：" + "；".join(result["errors"]))
        return {"status": "purged", "document_id": document_id, **result}
    raise HTTPException(400, "未知文件类型")


def selected_version(request, kind, document_id, version_id):
    if kind == "media":
        snapshot = request.app.state.docflow.store.get_version(document_id, version_id)
        if snapshot and snapshot["record_state"] not in {"deleted", "purged"}:
            return snapshot
    elif kind == "knowledge_base":
        catalog = request.app.state.context.catalog
        try:
            document_id, version_id = catalog.resolve_version(document_id, version_id)
            record = catalog.get(document_id)
            if record.lifecycle == "active":
                for version in catalog.list_versions(document_id):
                    if version["version_id"] == version_id:
                        metadata = record.metadata if version["version"] == record.version else version["metadata"]
                        return {**version, "metadata": metadata,
                                "filename": metadata.get("knowledge_filename") or record.name,
                                "is_current": version["version"] == record.version,
                                "version_number": version["version"]}
        except DocumentNotFoundError:
            pass
    else:
        raise HTTPException(400, "未知文件类型")
    raise HTTPException(404, "文件或版本不存在，或已被删除")


def source_identity(kind, snapshot):
    if kind == "media":
        return snapshot["filename"], snapshot["content_sha256"], snapshot.get("tos_uri")
    metadata = snapshot["metadata"]
    digest = metadata.get(SOURCE_KEYS[1])
    raw_uri = metadata.get("knowledge_raw_tos_uri")
    if metadata.get("knowledge_raw_tos_version_id") not in {None, snapshot["version_id"]}:
        raw_uri = None
    return ((metadata.get(SOURCE_KEYS[0]) or snapshot["filename"]) if digest else snapshot["filename"], digest, raw_uri)


def file_response(content, filename, *, inline=False, media_type=None):
    filename = Path(filename.replace("\\", "/")).name
    media_type = media_type or INLINE_TYPES.get(Path(filename).suffix.lower(), "application/octet-stream")
    disposition = "inline" if inline and Path(filename).suffix.lower() in INLINE_TYPES else "attachment"
    policy = "frame-ancestors 'self'" if media_type == "application/pdf" else "default-src 'none'; frame-ancestors 'self'"
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Content-Security-Policy": policy,
    })


@router.get("/{kind}/{document_id}/{version_id}")
def version_assets(request: Request, kind: str, document_id: str, version_id: str):
    snapshot = selected_version(request, kind, document_id, version_id)
    if kind == "knowledge_base":
        document_id, version_id = snapshot["doc_id"], snapshot["version_id"]
    assets = request.app.state.docflow.assets
    store = request.app.state.docflow.store
    filename, digest, raw_uri = source_identity(kind, snapshot)
    original = assets.info(digest) if digest else None
    # Text-only catalog versions ARE the original of an online edit or legacy MD import.
    text_original = kind == "knowledge_base" and not digest
    body = version_content(request, kind, document_id, version_id)["content"]
    base = f"/api/library/{kind}/{quote(document_id, safe='')}/{quote(version_id, safe='')}"
    download = f"/api/files/{kind}/{quote(document_id, safe='')}/{quote(version_id, safe='')}/download"
    manifest = [{"role": "original", "label": "原始文件" if not text_original else "原文（Markdown / TXT）",
                 "filename": filename, "zone": "raw", "available": bool(original or text_original or raw_uri),
                 "size_bytes": original["size_bytes"] if original else len(body.encode()) if text_original else None,
                 "sha256": digest or snapshot.get("content_hash"), "tos_uri": raw_uri,
                 "storage": "database" if original or text_original else "tos" if raw_uri else "missing",
                 "preview_type": "pdf" if Path(filename).suffix.lower() == ".pdf" else
                     "image" if INLINE_TYPES.get(Path(filename).suffix.lower(), "").startswith("image/") else
                     "text" if Path(filename).suffix.lower() in {".md", ".txt"} else "download",
                 "download_url": f"{base}/original", "preview_url": f"{base}/original?inline=true"},
                {"role": "text", "label": "处理后正文" if kind == "media" else "知识正文",
                 "filename": f"{Path(snapshot['filename']).stem}.md", "zone": "working",
                 "available": bool(body), "size_bytes": len(body.encode()),
                 "storage": "database", "preview_type": "text",
                 "download_url": f"{base}/text", "preview_url": f"/api/files/{kind}/{quote(document_id, safe='')}/{quote(version_id, safe='')}/content"}]
    publication = None
    if kind == "media":
        publication = store.media_publication(document_id)
        reference = snapshot.get("archive_path") or ""
        archive = assets.info(reference) if reference.startswith("db://assets/") else None
        package_deleted = (document_id, version_id) in store.deleted_media_packages()
        manifest.append({"role": "package", "label": "媒体交付包（已移入回收站）" if package_deleted else "媒体交付包", "filename": f"{Path(filename).stem}-v{snapshot['version_number']}.tar.gz",
                         "zone": "small", "available": not package_deleted and bool(archive or snapshot.get("media_package_uri")),
                         "unavailable_reason": "已移入媒体包回收站" if package_deleted else None,
                         "size_bytes": archive["size_bytes"] if archive else None,
                         "storage": "database" if archive else "tos" if snapshot.get("media_package_uri") else "missing",
                         "tos_uri": snapshot.get("media_package_uri"), "download_url": download,
                         "preview_type": "download"})
        state = snapshot["record_state"]
        cloud = None
    else:
        from web.file_management import published_knowledge
        publication = published_knowledge(store).get(document_id, {}).get("version_id")
        cloud = next((row for row in store.list_kb_sync_objects(limit=5000)
                      if row["document_id"] == document_id and row["version_id"] == version_id), None)
        state = snapshot["metadata"].get("maintenance_status", "unscanned")
        key = cloud.get("object_key") if cloud else None
        uri = key if key and key.startswith("tos://") else f"tos://{os.environ.get('TOS_BUCKET', '')}/{key}" if key else None
        manifest.append({"role": "publication", "label": "知识发布副本", "filename": f"{Path(filename).stem}.md",
                         "zone": "small", "available": False, "storage": "tos" if key else "missing",
                         "tos_uri": uri, "preview_type": "download"})
    return {"document_id": document_id, "version_id": version_id, "version_number": snapshot["version_number"],
            "is_current": snapshot["is_current"], "published_version_id": publication,
            "state": state, "restored_from_version_id": snapshot.get("restored_from_version_id") or
                snapshot.get("metadata", {}).get("restored_from_version_id"),
            "assets": manifest, "knowledge": {"status": cloud["status"], "remote_document_id": cloud.get("remote_document_id")}
                if cloud else None, "cloud_verified": False}


@router.get("/{kind}/{document_id}/{version_id}/original")
def original_download(request: Request, kind: str, document_id: str, version_id: str, inline: bool = False):
    snapshot = selected_version(request, kind, document_id, version_id)
    filename, digest, uri = source_identity(kind, snapshot)
    if not digest and kind == "knowledge_base":
        content = request.app.state.context.catalog.read_version(snapshot["version_id"]).encode("utf-8")
    else:
        try:
            content = request.app.state.docflow.read_original(digest, uri)
        except FileNotFoundError:
            raise HTTPException(404, "此版本的原件未保留；可下载已保留的处理后正文") from None
        except ValueError:
            raise HTTPException(409, "原件校验失败，不能下载此版本") from None
    if digest and hashlib.sha256(content).hexdigest() != digest:
        raise HTTPException(409, "原件校验失败")
    return file_response(content, filename, inline=inline)


@router.get("/{kind}/{document_id}/{version_id}/text")
def text_download(request: Request, kind: str, document_id: str, version_id: str):
    snapshot = selected_version(request, kind, document_id, version_id)
    content = version_content(request, kind, document_id, version_id)["content"]
    return file_response(content.encode("utf-8"), f"{Path(snapshot['filename']).stem}.md")
