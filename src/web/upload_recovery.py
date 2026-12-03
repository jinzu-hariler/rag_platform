"""Restore missing remote assets without changing document content or approval."""
from __future__ import annotations

import hashlib
import io
import mimetypes
import os
import tarfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

from web.tos_storage import storage


def _assets(snapshot):
    for role, label, field in (("original", "原件", "tos_uri"),
                               ("package", "媒体交付包", "media_package_uri")):
        uri = snapshot.get(field)
        if uri:
            parsed = urlsplit(uri)
            if parsed.scheme != "tos" or parsed.netloc != os.environ.get("TOS_BUCKET", "").strip():
                raise HTTPException(409, "历史资产所属桶与当前配置不一致，不能自动补传")
            yield {"role": role, "label": label, "key": unquote(parsed.path.lstrip("/"))}


def _missing(client, bucket, asset):
    try:
        client.head_object(bucket, asset["key"])
        return False
    except Exception as exc:
        # Permissions, timeouts and service failures are NOT evidence of deletion.
        if getattr(exc, "status_code", None) != 404:
            raise
        return True


def inspect_cloud_assets(snapshot):
    assets = list(_assets(snapshot))
    if not assets:
        return []
    with storage() as (client, bucket):
        return [asset for asset in assets if _missing(client, bucket, asset)]


def restore_cloud_assets(processor, document_id, version_id, content):
    store = processor.store
    snapshot = store.get_version(document_id, version_id) if store else None
    if not snapshot:
        raise HTTPException(404, "找不到待补传的文档版本")
    if (not snapshot["is_current"] or snapshot["record_state"] not in {"active", "processed", "pending_review"}
            or snapshot["extraction_status"] != "succeeded"):
        raise HTTPException(409, "待补传版本已删除、已被替换或未成功解析，请刷新后重试")
    if hashlib.sha256(content).hexdigest() != snapshot["content_sha256"]:
        raise HTTPException(422, "文件内容与历史版本不一致，不能按原版本补传；请使用上传新版本")
    assets = list(_assets(snapshot))
    restored = []
    with storage() as (client, bucket):
        missing = [asset for asset in assets if _missing(client, bucket, asset)]
        # Validate every local input before the first write. Never reconstruct an
        # immutable archive with fresh extraction/research under its old version.
        paths = {}
        if any(asset["role"] == "package" for asset in missing):
            archive = store.archive_for_version(document_id, version_id)
            if not archive:
                raise HTTPException(409, "该版本的数据库媒体包缺失，不能原版本补传")
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as package:
                member = next((m for m in package.getmembers()
                               if m.isfile() and Path(m.name).name == snapshot["filename"]), None)
                if not member or hashlib.sha256(package.extractfile(member).read()).hexdigest() != snapshot["content_sha256"]:
                    raise HTTPException(409, "本地媒体包与该版本原件不一致，禁止补传")
            paths["package"] = archive
        paths["original"] = content
        _put_missing(client, bucket, missing, paths, snapshot, restored, store)
        if any(_missing(client, bucket, asset) for asset in assets):
            raise HTTPException(502, "补传后仍有云端资产缺失，请重试")
    _assert_current(store, snapshot)
    return {
        "document_id": document_id, "version_id": version_id,
        "filename": snapshot["filename"], "media_id": snapshot.get("media_id"),
        "media_name": next((field["value"] for field in snapshot["extraction_fields"]
                            if field.get("field") == "media_name"), None),
        "version_number": snapshot["version_number"], "restored": restored,
        "created_new_version": False, "route": snapshot["route"],
        "archive_url": f"/api/docflow/jobs/{snapshot['job_id']}/archive" if snapshot.get("archive_path") else None,
        "processed_markdown": snapshot["processed_markdown"], "extracted_fields": snapshot["extraction_fields"],
        "web_supplement_fields": snapshot["web_supplement_fields"], "supplement_json": snapshot["supplement_json"],
        "processing": {"extraction": {"status": "succeeded"}, "cloud_restore": {"status": "succeeded"},
                       "web_research": {"status": snapshot["job_web_research_status"]},
                       "tos_upload": {"status": "uploaded", "uri": snapshot.get("tos_uri")}},
    }


def _assert_current(store, snapshot):
    current = store.get_version(snapshot["document_id"], snapshot["version_id"])
    if not current or not current["is_current"] or current["record_state"] not in {"active", "processed", "pending_review"}:
        raise HTTPException(409, "补传期间文档版本或删除状态已变化，请刷新后核对")


def _put_missing(client, bucket, assets, paths, snapshot, restored, store):
    for asset in assets:
        _assert_current(store, snapshot)
        path = paths[asset["role"]]
        content = path if isinstance(path, bytes) else path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        try:
            client.put_object(
                bucket, asset["key"], content=content, forbid_overwrite=True,
                content_type="application/gzip" if asset["role"] == "package" else (mimetypes.guess_type(snapshot["filename"])[0] or "application/octet-stream"),
                content_sha256=digest,
                meta={"document_id": snapshot["document_id"], "version_id": snapshot["version_id"],
                      "content_sha256": digest},
            )
        except Exception as exc:
            if getattr(exc, "status_code", None) not in {409, 412}:
                raise
            # A concurrent writer won. Only accept exactly the intended bytes.
            head = client.head_object(bucket, asset["key"])
            if (head.meta or {}).get("content_sha256") != digest:
                raise HTTPException(409, "补传路径已被其他内容占用，禁止覆盖") from None
        restored.append(asset["role"])
