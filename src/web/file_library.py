"""Business-facing version assets; the existing ledgers remain the source of truth."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from rag_agent.catalog import DocumentNotFoundError
from web.file_management import version_content
from web.docflow_store import DocFlowStoreError
from web.tos_storage import same_origin

router = APIRouter(prefix="/api/library", tags=["文件库"], dependencies=[Depends(same_origin)])
SOURCE_KEYS = ("knowledge_source_filename", "knowledge_source_sha256")
INLINE_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp", ".bmp": "image/bmp",
                ".md": "text/plain", ".txt": "text/plain"}


@router.delete("/{kind}/{document_id}")
def delete_file(request: Request, kind: str, document_id: str,
                expected_version_id: str = Query(..., min_length=1)):
    context = request.app.state.context
    if kind == "knowledge_base":
        try:
            record = context.catalog.soft_delete(document_id, expected_version_id=expected_version_id)
        except DocumentNotFoundError:
            raise HTTPException(404, "文件不存在") from None
        versions = len(context.catalog.list_versions(record.doc_id))
    elif kind == "media":
        try:
            versions = request.app.state.docflow.store.change_library_deletion(document_id, expected_version_id)
        except DocFlowStoreError as exc:
            raise HTTPException(409, str(exc)) from exc
    else:
        raise HTTPException(400, "未知文件类型")
    context.cache.clear()
    return {"status": "deleted", "document_id": document_id, "affected_versions": versions,
            "cloud_deleted": False,
            "message": "已移入回收站，TOS 对象未立即删除；知识文档的云端索引由后续同步撤回"}


@router.post("/{kind}/{document_id}/restore")
def restore_file(request: Request, kind: str, document_id: str,
                 expected_version_id: str = Query(..., min_length=1)):
    context = request.app.state.context
    if kind == "knowledge_base":
        try:
            context.catalog.restore(document_id, expected_version_id=expected_version_id, recheck=True)
        except DocumentNotFoundError:
            raise HTTPException(404, "文件不存在或已超过保留期") from None
    elif kind == "media":
        try:
            request.app.state.docflow.store.change_library_deletion(document_id, expected_version_id, restore=True)
        except DocFlowStoreError as exc:
            raise HTTPException(409, str(exc)) from exc
    else:
        raise HTTPException(400, "未知文件类型")
    context.cache.clear()
    return {"status": "restored", "document_id": document_id, "published": False,
            "message": "文件与原版本已恢复，不增加版本；需重新检查，不自动恢复发布"}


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
