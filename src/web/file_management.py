"""Unified file records and durable version downloads over the existing ledgers."""
from __future__ import annotations

import os
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from rag_agent.catalog import DocumentNotFoundError

from web.tos_storage import download_object, same_origin
from web.docflow_store import LIBRARY_DELETE_REASON, DocFlowStoreError

router = APIRouter(prefix="/api/files", tags=["文件管理"], dependencies=[Depends(same_origin)])


def instant(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
    except ValueError:
        raise HTTPException(400, "日期必须为 ISO 8601 格式") from None


def media_records(store, *, include_terminal=False):
    offset = 0
    while True:
        items, total = store.list_jobs(limit=200, offset=offset, route_target="media", include_terminal=include_terminal)
        yield from items
        offset += len(items)
        if offset >= total or not items:
            break


def published_knowledge(store):
    published = {}
    for item in store.list_kb_sync_objects(limit=5000):
        if item["status"] == "succeeded":
            previous = published.get(item["document_id"])
            if not previous or (item.get("last_synced_at") or "") > (previous.get("last_synced_at") or ""):
                published[item["document_id"]] = item
    return published


@router.get('/media-packages')
def media_packages(request: Request, search: str = '', deleted: bool = False, page: int = Query(1, ge=1),
                   page_size: int = Query(15, ge=1, le=100)):
    """Retained media archives, independent of transient upload results."""
    processor = request.app.state.docflow
    packages = {}
    rows = list(media_records(processor.store, include_terminal=True))
    heads = {row['document_id']: row['record_state'] for row in rows if row['is_current']}
    tombstones = processor.store.deleted_media_packages()
    terminal = {'pending_delete', 'deleted', 'purged'}
    for row in rows:
        key = (row['document_id'], row['version_id'])
        removed = row['record_state'] in terminal or heads.get(key[0]) in terminal
        in_trash = removed or key in tombstones
        if (key in packages or row['record_state'] == 'purged'
                or row.get('media_package_status') == 'purged' or in_trash != deleted):
            continue
        if search.casefold() not in (row['filename'] + row['document_id']).casefold():
            continue
        reference = row.get('archive_path') or ''
        info = processor.assets.info(reference) if reference.startswith('db://assets/') else None
        uri = row.get('media_package_uri')
        packages[key] = {
            'id': ':'.join(key), 'document_id': key[0], 'version_id': key[1],
            'filename': f"{Path(row['filename']).stem}-v{row['version_number']}.tar.gz",
            'source_filename': row['filename'], 'version_number': row['version_number'],
            'is_current': row['is_current'], 'created_at': row['created_at'],
            'health': row['record_state'], 'health_reason': row.get('record_state_reason'),
            'deleted': in_trash, 'deleted_at': tombstones.get(key),
            'removal_reason': ('原文件或版本已移除／进入清理队列' if removed else '该版本媒体包已移入回收站') if in_trash else None,
            'can_restore': key in tombstones and not removed, 'can_open': not removed,
            'storage': 'database' if info else 'tos' if uri else 'missing',
            'size_bytes': info['size_bytes'] if info else None,
            'sha256': info['sha256'] if info else None,
            'download_url': f'/api/files/media/{key[0]}/{key[1]}/download' + ('?deleted=true' if deleted else '') if info or uri else None,
        }
    items = sorted(packages.values(), key=lambda item: (instant(item['created_at']), item['id']), reverse=True)
    return {'items': items[(page - 1) * page_size:page * page_size], 'total': len(items), 'page': page}


@router.delete('/media-packages/{document_id}/{version_id}')
def delete_media_package(request: Request, document_id: str, version_id: str):
    return change_media_package(request, document_id, version_id)


@router.post('/media-packages/{document_id}/{version_id}/restore')
def restore_media_package(request: Request, document_id: str, version_id: str):
    return change_media_package(request, document_id, version_id, restore=True)


@router.delete('/media-packages/{document_id}/{version_id}/permanent')
def permanently_delete_media_package(request: Request, document_id: str, version_id: str):
    from web.media_package_lifecycle import purge_package
    try:
        return purge_package(request, document_id, version_id)
    except HTTPException:
        raise
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception('Media package purge failed: %s/%s', document_id, version_id)
        raise HTTPException(500, '媒体包永久删除异常，请查看服务端日志后重试') from exc


@router.post('/media-packages/batch')
def batch_media_packages(request: Request, payload: dict = Body(...)):
    action = payload.get('action')
    items = payload.get('items')
    if action not in {'delete', 'restore', 'permanent_delete'}:
        raise HTTPException(422, 'action 必须是 delete、restore 或 permanent_delete')
    if not isinstance(items, list) or not items or len(items) > 100:
        raise HTTPException(422, 'items 必须包含 1 到 100 个媒体包')
    results = []
    for item in items:
        if not isinstance(item, dict) or not item.get('document_id') or not item.get('version_id'):
            results.append({'ok': False, 'message': '缺少文档 ID 或版本 ID'})
            continue
        document_id, version_id = str(item['document_id']), str(item['version_id'])
        try:
            result = (permanently_delete_media_package(request, document_id, version_id)
                      if action == 'permanent_delete' else
                      change_media_package(request, document_id, version_id, restore=action == 'restore'))
            results.append({'document_id': document_id, 'version_id': version_id, 'ok': True, 'result': result})
        except HTTPException as exc:
            results.append({'document_id': document_id, 'version_id': version_id, 'ok': False,
                            'status_code': exc.status_code, 'message': str(exc.detail)})
        except Exception:
            import logging
            logging.getLogger(__name__).exception('Media package batch action failed: %s/%s', document_id, version_id)
            results.append({'document_id': document_id, 'version_id': version_id, 'ok': False,
                            'status_code': 500, 'message': '媒体包处理异常，请查看服务端日志后重试'})
    return {'action': action, 'succeeded': sum(1 for item in results if item.get('ok')),
            'failed': sum(1 for item in results if not item.get('ok')), 'results': results}


def change_media_package(request, document_id, version_id, *, restore=False):
    from web.library_originals import document_original_lock
    with document_original_lock('media', document_id):
        return _change_media_package_locked(request, document_id, version_id, restore=restore)


def _change_media_package_locked(request, document_id, version_id, *, restore=False):
    store = request.app.state.docflow.store
    if not store.get_version(document_id, version_id):
        raise HTTPException(404, '媒体版本不存在')
    try:
        store.change_media_package_deletion(document_id, version_id, restore=restore)
    except DocFlowStoreError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'status': 'restored' if restore else 'deleted', 'document_id': document_id,
            'version_id': version_id, 'cloud_deleted': False, 'original_deleted': False}


@router.get("")
def records(request: Request, search: str = "", kind: str = "", health: str = "",
            created_from: str = "", created_to: str = "", deleted: bool = False,
            page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    context = request.app.state.context
    store = request.app.state.docflow.store
    if kind not in {"", "media", "knowledge_base"}:
        raise HTTPException(400, "未知文件类型")
    start = instant(created_from) if created_from else None
    end = instant(created_to) + (86400 if len(created_to) == 10 else 0) if created_to else None
    if start is not None and end is not None and start >= end:
        raise HTTPException(400, "起始日期必须早于截止日期")
    published = published_knowledge(store)
    groups = {}
    if kind in ("", "media"):
        for item in media_records(store, include_terminal=deleted):
            identity = f"media:{item['document_id']}"
            item["record_source"] = "media"
            group = groups.setdefault(identity, {
                "id": identity, "document_id": item["document_id"], "kind": "media", "versions": [],
            })
            group["versions"].append(item)
        for group in groups.values():
            # Multiple processing jobs can belong to the same immutable version.
            unique = {version["version_id"]: version for version in reversed(group["versions"])}
            versions = sorted(unique.values(), key=lambda x: (x.get("version_number") or 0, instant(x.get("created_at")), x["version_id"]), reverse=True)
            current = next((version for version in versions if version.get("is_current")), None)
            if current is None:
                continue
            if deleted and not (current.get("record_state") in {"deleted", "pending_delete"}
                                and str(current.get("record_state_reason") or "").startswith(LIBRARY_DELETE_REASON)):
                continue
            health_state = current.get("record_state", "active")
            if current.get("extraction_status") in {"failed", "llm_failed", "empty", "llm_unavailable"}:
                health_state = "extraction_failed"
            group.update(title=current["filename"], versions=versions, current=current,
                         created_at=versions[0].get("created_at"), health=health_state,
                         published_version_id=store.media_publication(group["document_id"]),
                         deleted=deleted, retention_days=15)
    if kind in ("", "knowledge_base"):
        for record in context.catalog.list(lifecycle="deleted" if deleted else "active"):
            versions = []
            document = asdict(record)
            first_content = {}
            for version in reversed(context.catalog.list_versions(record.doc_id)):
                first_content.setdefault(version["content_hash"], version)
            for version in context.catalog.list_versions(record.doc_id):
                metadata = record.metadata if version["version"] == record.version else version.get("metadata", {})
                original = first_content[version["content_hash"]]
                repeated = original["version_id"] != version["version_id"] and not metadata.get("restored_from_version_id")
                versions.append({
                    **version, "document_id": record.doc_id, "version_number": version["version"],
                    "filename": metadata.get("knowledge_filename") or record.name,
                    "duplicate_of_version_number": original["version"] if repeated else None,
                    "record_source": "knowledge_base", "knowledge_document": document,
                    "is_current": version["version"] == record.version,
                    "extraction_status": metadata.get("maintenance_status", "unscanned"),
                    "record_state": metadata.get("maintenance_status", "unscanned"),
                    "archive_url": f"/api/files/knowledge_base/{record.doc_id}/{version['version_id']}/download",
                })
            versions.sort(key=lambda x: x["version_number"], reverse=True)
            if not versions:
                continue
            groups[f"knowledge_base:{record.doc_id}"] = {
                "id": f"knowledge_base:{record.doc_id}", "document_id": record.doc_id,
                "title": record.metadata.get("knowledge_filename") or record.name,
                "kind": "knowledge_base", "versions": versions, "current": versions[0],
                "distinct_content_count": len(first_content),
                "created_at": versions[0].get("created_at"),
                "health": record.metadata.get("maintenance_status", "unscanned"),
                "published_version_id": published.get(record.doc_id, {}).get("version_id"),
                "deleted": deleted, "deleted_at": record.deleted_at,
                "retention_days": int(os.environ.get("SCREEN_SOFT_DELETE_TTL_DAYS", "30")),
            }
    items = [g for g in groups.values() if g.get("current") and search.casefold() in (g["title"] + g["document_id"]).casefold()
             and (not health or g["health"] == health or health == "normal" and g["health"] in {"active", "processed"})
             and (start is None or instant(g.get("created_at")) >= start)
             and (end is None or instant(g.get("created_at")) < end)]
    items.sort(key=lambda x: (instant(x.get("created_at")), x["id"]), reverse=True)
    return {"items": items[(page - 1) * page_size:page * page_size], "total": len(items), "page": page,
            "page_size": page_size, "database": context.catalog.database.dialect}


def archive_response(processor, snapshot, *, include_deleted=False):
    if not snapshot or snapshot.get("record_state") == "purged":
        raise HTTPException(404, "该版本的归档已清理或不存在")
    if not include_deleted and (snapshot['document_id'], snapshot['version_id']) in processor.store.deleted_media_packages():
        raise HTTPException(404, '该媒体包已移入回收站，请在媒体包回收站查看或恢复')
    from urllib.parse import quote
    reference = snapshot.get("archive_path")
    if reference and reference.startswith("db://assets/"):
        try:
            content = processor.assets.read(reference)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(409, "数据库中的版本包缺失或校验失败") from exc
        filename = f"{Path(snapshot['filename']).stem}-v{snapshot.get('version_number', 1)}.tar.gz"
        return Response(content, media_type="application/gzip",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})
    uri = urlsplit(snapshot.get("media_package_uri") or "")
    if uri.scheme == "tos":
        import os
        if uri.netloc != os.environ.get("TOS_BUCKET", "").strip():
            raise HTTPException(409, "归档所属桶与当前配置不一致")
        try:
            return download_object(unquote(uri.path.lstrip("/")))
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    raise HTTPException(404, "该版本没有数据库归档或可用的 TOS 副本")


@router.get("/{kind}/{document_id}/{version_id}/download")
def version_download(request: Request, kind: str, document_id: str, version_id: str, deleted: bool = False):
    context = request.app.state.context
    if kind == "knowledge_base":
        try:
            document_id, version_id = context.catalog.resolve_version(document_id, version_id)
            record = context.catalog.get(document_id)
        except DocumentNotFoundError:
            raise HTTPException(404, "找不到该文件") from None
        if not any(v["version_id"] == version_id for v in context.catalog.list_versions(document_id)):
            raise HTTPException(404, "找不到该文件版本")
        from urllib.parse import quote
        return Response(context.catalog.read_version(version_id), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(record.name)}"})
    if kind != "media":
        raise HTTPException(400, "未知文件类型")
    processor = request.app.state.docflow
    return archive_response(processor, processor.store.get_version(document_id, version_id), include_deleted=deleted)


@router.get("/{kind}/{document_id}/{version_id}/content")
def version_content(request: Request, kind: str, document_id: str, version_id: str):
    context = request.app.state.context
    if kind == "knowledge_base":
        try:
            document_id, version_id = context.catalog.resolve_version(document_id, version_id)
        except DocumentNotFoundError:
            raise HTTPException(404, "找不到该版本") from None
        if not any(v["version_id"] == version_id for v in context.catalog.list_versions(document_id)):
            raise HTTPException(404, "找不到该版本")
        return {"content": context.catalog.read_version(version_id)}
    if kind == "media":
        return request.app.state.docflow.get_processed_markdown(document_id, version_id)
    raise HTTPException(400, "未知文件类型")


@router.get("/{kind}/{document_id}/{version_id}/compare")
def compare_versions(request: Request, kind: str, document_id: str, version_id: str, other_version_id: str):
    import difflib
    left = version_content(request, kind, document_id, version_id)["content"]
    right = version_content(request, kind, document_id, other_version_id)["content"]
    return {"diff": "\n".join(difflib.unified_diff(left.splitlines(), right.splitlines(),
                                                  fromfile=version_id, tofile=other_version_id, n=3))}


@router.post("/media/{document_id}/{version_id}/approve")
def approve_media_version(request: Request, document_id: str, version_id: str):
    store = request.app.state.docflow.store
    snapshot = store.get_version(document_id, version_id)
    if not snapshot or not snapshot.get("is_current") or snapshot.get("record_state") != "pending_review":
        raise HTTPException(409, "版本或审核状态已变化，请刷新后重试")
    if any(item["status"] == "pending" for item in store.list_candidates(document_id=document_id, version_id=version_id)):
        raise HTTPException(409, "此版本有未解决的相似或冲突候选，请先在人工审批中处理")
    if snapshot.get("extraction_status") != "succeeded" or snapshot.get("media_package_status") != "uploaded":
        raise HTTPException(409, "解析或 TOS 媒体包未就绪，不能发布")
    store.set_record_state(document_id, version_id, "processed", reason="人工核对版本差异后确认发布")
    store.publish_media(document_id, version_id)
    if store.media_publication(document_id) != version_id:
        raise HTTPException(409, "发布期间当前版本已变化，请刷新后重新审核")
    return {"status": "published", "version_id": version_id}
