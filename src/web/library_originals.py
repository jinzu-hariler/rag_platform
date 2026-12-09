"""Lifecycle operations for source originals mirrored to TOS by the file library."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import threading
from dataclasses import dataclass, replace
from contextlib import contextmanager
from urllib.parse import quote, unquote, urlsplit


class LibraryOriginalError(RuntimeError):
    pass


@dataclass(frozen=True)
class OriginalObject:
    uri: str
    bucket: str
    key: str
    sha256: str
    content: bytes
    content_type: str | None = None
    meta: dict | None = None
    role: str = "original"


_LOCKS_GUARD = threading.Lock()
_DOCUMENT_LOCKS: dict[tuple[str, str], threading.RLock] = {}


@contextmanager
def document_original_lock(kind: str, document_id: str):
    identity = (kind, document_id)
    with _LOCKS_GUARD:
        lock = _DOCUMENT_LOCKS.setdefault(identity, threading.RLock())
    with lock:
        yield


def _is_missing(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 404


def _client():
    names = ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET")
    values = {name: os.environ.get(name, "").strip() for name in names}
    if any(not value for value in values.values()):
        raise LibraryOriginalError("TOS 凭据或桶名未配置，文件库操作未执行")
    try:
        import tos
    except ImportError as exc:
        raise LibraryOriginalError("未安装 TOS SDK，文件库操作未执行") from exc
    endpoint = os.environ.get("TOS_ENDPOINT", "tos-cn-beijing.volces.com").removeprefix("https://").removeprefix("http://").rstrip("/")
    region = os.environ.get("TOS_REGION", "cn-beijing").strip()
    try:
        client = tos.TosClientV2(
            values["TOS_ACCESS_KEY"], values["TOS_SECRET_KEY"], endpoint, region,
            max_retry_count=0, request_timeout=15, socket_timeout=15,
        )
    except Exception as exc:
        raise LibraryOriginalError(f"无法连接 TOS：{exc}") from exc
    return client, values["TOS_BUCKET"]


def _head(client, bucket: str, key: str):
    try:
        return client.head_object(bucket, key)
    except Exception as exc:
        if _is_missing(exc):
            return None
        raise


def _read_matching(client, item: OriginalObject) -> bytes | None:
    head = _head(client, item.bucket, item.key)
    if head is None:
        return None
    response = client.get_object(item.bucket, item.key, if_match=head.etag)
    content = response.read()
    current = _head(client, item.bucket, item.key)
    if current is None or current.etag != head.etag:
        raise LibraryOriginalError(f"TOS 原件在核验期间发生变化：{item.key}")
    if hashlib.sha256(content).hexdigest() != item.sha256:
        raise LibraryOriginalError(f"TOS 原件与本地版本校验值不一致，拒绝处置：{item.key}")
    return content


def _put_matching(client, item: OriginalObject) -> bool:
    existing = _read_matching(client, item)
    if existing is not None:
        return False
    try:
        client.put_object(
            item.bucket, item.key, content=item.content, forbid_overwrite=True,
            content_type=item.content_type,
            content_sha256=item.sha256,
            meta=item.meta or {"content_sha256": item.sha256, "restored_by": "docflow-library"},
        )
    except Exception as exc:
        # A concurrent restore may have created the exact object after HEAD.
        try:
            concurrent = _read_matching(client, item)
        except Exception:
            raise LibraryOriginalError(f"恢复 TOS 原件失败：{item.key}；{exc}") from exc
        if concurrent is None:
            raise LibraryOriginalError(f"恢复 TOS 原件失败：{item.key}；{exc}") from exc
        return False
    try:
        restored = _read_matching(client, item)
    except Exception as exc:
        raise LibraryOriginalError(f"TOS 原件上传后校验失败：{item.key}；{exc}") from exc
    if restored is None:
        raise LibraryOriginalError(f"TOS 原件上传后仍不可读取：{item.key}")
    return True


def restore_original_objects(items: list[OriginalObject]) -> list[OriginalObject]:
    if not items:
        return []
    client, bucket = _client()
    restored: list[OriginalObject] = []
    try:
        for item in items:
            if item.bucket != bucket:
                raise LibraryOriginalError("原件不属于当前配置的 TOS 桶，拒绝恢复")
            if _put_matching(client, item):
                restored.append(item)
    except LibraryOriginalError:
        raise
    except Exception as exc:
        raise LibraryOriginalError(f"恢复 TOS 原件失败：{exc}") from exc
    finally:
        client.close()
    return restored


def restore_originals(items: list[OriginalObject]) -> int:
    return len(restore_original_objects(items))


def delete_originals(items: list[OriginalObject]) -> tuple[int, list[OriginalObject]]:
    """Delete exact managed objects, restoring any already removed if a later one fails."""
    if not items:
        return 0, []
    client, bucket = _client()
    deleted: list[OriginalObject] = []
    try:
        import tos
        for item in items:
            if item.bucket != bucket:
                raise LibraryOriginalError("原件不属于当前配置的 TOS 桶，拒绝删除")
            head = _head(client, item.bucket, item.key)
            content = _read_matching(client, item)
            if content is None:
                continue
            result = client.delete_object(
                item.bucket, item.key,
                generic_input=tos.models2.GenericInput(request_headers={"If-Match": head.etag}),
            )
            status = getattr(result, "status_code", None)
            if status is not None and not 200 <= int(status) < 300:
                raise LibraryOriginalError(f"TOS 删除返回 HTTP {status}：{item.key}")
            if _head(client, item.bucket, item.key) is not None:
                raise LibraryOriginalError(f"TOS 删除后对象仍存在：{item.key}")
            deleted.append(replace(item, content_type=head.content_type, meta=dict(head.meta or {})))
    except Exception as exc:
        rollback_error = None
        for item in reversed(deleted):
            try:
                _put_matching(client, item)
            except Exception as restore_exc:
                rollback_error = restore_exc
                break
        message = f"删除 TOS 原件失败；文件仍留在原状态：{exc}"
        if rollback_error:
            message += f"；部分原件补偿恢复失败：{rollback_error}"
        raise LibraryOriginalError(message) from exc
    finally:
        client.close()
    return len(deleted), deleted


def _canonical_uri(uri: str, expected_bucket: str, prefix: str) -> tuple[str, str]:
    parsed = urlsplit(uri)
    key = unquote(parsed.path.lstrip("/"))
    if parsed.scheme != "tos" or parsed.netloc != expected_bucket or not key.startswith(f"{prefix}/"):
        raise LibraryOriginalError("原件 TOS 路径与当前桶／原件前缀不匹配，拒绝处置")
    return key, f"tos://{expected_bucket}/{quote(key, safe='/')}"


def _library_versions(request, kind: str, document_id: str) -> list[dict]:
    if kind == "knowledge_base":
        return request.app.state.context.catalog.list_versions(document_id)
    if kind == "media":
        return request.app.state.docflow.store.list_versions(document_id)
    raise LibraryOriginalError("未知文件类型")


def _references_active_document(request, kind: str, uri: str, document_id: str,
                                target_versions: set[tuple[str, str]]) -> bool:
    if kind == "knowledge_base":
        catalog = request.app.state.context.catalog
        for record in catalog.list(lifecycle="active"):
            if record.doc_id == document_id:
                continue
            for version in catalog.list_versions(record.doc_id):
                metadata = version.get("metadata", {})
                if (metadata.get("knowledge_raw_tos_uri") == uri
                        and metadata.get("knowledge_raw_tos_version_id") in {None, version["version_id"]}):
                    return True
        return False
    store = request.app.state.docflow.store
    return store.object_reference_count(uri, excluding=target_versions, active_only=True) > 0


def collect_originals(request, kind: str, document_id: str, *, restoring: bool = False) -> tuple[list[OriginalObject], int]:
    """Resolve only platform-managed source originals, using DB assets for recovery."""
    versions = _library_versions(request, kind, document_id)
    configured_bucket = os.environ.get("TOS_BUCKET", "").strip()
    if kind == "knowledge_base":
        prefix = os.environ.get("DOCFLOW_KB_RAW_PREFIX", "rag-agent").strip("/")
    else:
        base_prefix = os.environ.get("TOS_PREFIX", "docflow").strip("/")
        prefix = f"{base_prefix}/objects" if base_prefix else "objects"
    objects: dict[str, OriginalObject] = {}
    target_versions = {(document_id, str(item["version_id"])) for item in versions}
    for version in versions:
        if kind == "knowledge_base":
            metadata = version.get("metadata", {})
            uri = metadata.get("knowledge_raw_tos_uri")
            if not uri or metadata.get("knowledge_raw_tos_version_id") not in {None, version["version_id"]}:
                continue
            source_digest = metadata.get("knowledge_source_sha256")
            filename = metadata.get("knowledge_source_filename") or metadata.get("knowledge_filename") or version.get("filename")
            try:
                content = (request.app.state.context.catalog.assets.read(source_digest) if source_digest
                           else request.app.state.context.catalog.read_version(version["version_id"]).encode("utf-8"))
            except (FileNotFoundError, KeyError) as exc:
                raise LibraryOriginalError(f"本地数据库缺少可恢复的原件：{version['version_id']}") from exc
            expected = metadata.get("knowledge_raw_tos_sha256") or hashlib.sha256(content).hexdigest()
            digest = str(expected)
        else:
            uri = version.get("tos_uri")
            if not uri:
                continue
            digest = str(version.get("content_sha256") or "")
            filename = version.get("filename")
            try:
                content = request.app.state.docflow.assets.read(digest)
            except (FileNotFoundError, KeyError) as exc:
                raise LibraryOriginalError(f"本地数据库缺少可恢复的原件：{version['version_id']}") from exc
        actual = hashlib.sha256(content).hexdigest()
        if not digest or actual != digest:
            raise LibraryOriginalError(f"本地原件与文件版本校验值不一致：{version['version_id']}")
        key, normalized_uri = _canonical_uri(str(uri), configured_bucket, prefix)
        current = objects.get(normalized_uri)
        if current and current.sha256 != digest:
            raise LibraryOriginalError(f"同一 TOS 路径关联了不同内容，拒绝处置：{key}")
        objects[normalized_uri] = OriginalObject(
            normalized_uri, configured_bucket, key, digest, content,
            content_type=mimetypes.guess_type(str(filename or ""))[0] or "application/octet-stream",
            meta={"document_id": document_id, "version_id": str(version["version_id"]),
                  "content_sha256": digest},
        )

    if kind == "knowledge_base":
        store = request.app.state.docflow.store
        sync_rows = store.list_kb_sync_objects(limit=5000)
        if len(sync_rows) >= 5000:
            raise LibraryOriginalError("知识库发布台账达到安全核对上限，拒绝处置 TOS 小桶对象")
        small_prefix = os.environ.get("DOCFLOW_KB_SMALL_PREFIX", "docflow-kb-small").strip("/")
        configured_region = os.environ.get("TOS_REGION", "cn-beijing").strip().replace("cn-cn-", "cn-", 1)
        for row in sync_rows:
            if row.get("document_id") != document_id:
                continue
            withdrawal_json = row.get("withdrawal_json")
            # On restore, only restore publications whose recycle operation left
            # a durable withdrawal marker. Older, independently retired versions
            # must not be recreated as a side effect.
            if restoring:
                if not withdrawal_json:
                    continue
            elif row.get("status") == "deleted":
                continue
            elif withdrawal_json:
                raise LibraryOriginalError("知识库小桶对象已有待撤回任务，请先完成该任务再移入回收站")

            version_id = str(row.get("version_id") or "")
            key = str(row.get("object_key") or "")
            if not version_id or not key or not small_prefix or not key.startswith(f"{small_prefix}/"):
                raise LibraryOriginalError("知识库发布台账路径不在配置的小桶前缀内，拒绝处置")
            try:
                target = json.loads(row.get("target_json") or "")
            except (TypeError, json.JSONDecodeError) as exc:
                raise LibraryOriginalError("知识库发布台账缺少有效的目标归属，拒绝处置小桶对象") from exc
            if (not isinstance(target, dict) or target.get("bucket") != configured_bucket
                    or target.get("prefix") != small_prefix
                    or target.get("region") != configured_region):
                raise LibraryOriginalError("知识库发布台账与当前 TOS 桶、区域或小桶前缀不一致，拒绝处置")
            if "\\" in key or any(part in {"", ".", ".."} for part in key.split("/")):
                raise LibraryOriginalError("知识库发布台账包含不安全的 TOS 路径，拒绝处置")
            try:
                content = request.app.state.context.catalog.read_version(version_id).encode("utf-8")
            except (FileNotFoundError, KeyError) as exc:
                raise LibraryOriginalError(f"本地数据库缺少知识库小桶对象的恢复内容：{version_id}") from exc
            digest = hashlib.sha256(content).hexdigest()
            if digest != str(row.get("content_sha256") or ""):
                raise LibraryOriginalError(f"知识库小桶对象与本地版本校验值不一致：{version_id}")
            uri = f"tos://{configured_bucket}/{quote(key, safe='/')}"
            publication = OriginalObject(
                uri, configured_bucket, key, digest, content,
                content_type="text/markdown; charset=utf-8",
                meta={"doc_id": row.get("remote_document_id") or version_id,
                      "document_id": document_id, "version_id": version_id,
                      "source_version_id": version_id, "content_sha256": digest},
                role="kb_sync_publication",
            )
            existing = objects.get(uri)
            if existing and (existing.sha256 != digest or existing.role != publication.role):
                raise LibraryOriginalError(f"同一 TOS 路径被不同用途或内容引用，拒绝处置：{key}")
            objects[uri] = publication

    removable: list[OriginalObject] = []
    shared = 0
    for item in objects.values():
        if item.role == "kb_sync_publication":
            removable.append(item)
            continue
        if _references_active_document(request, kind, item.uri, document_id, target_versions):
            shared += 1
        else:
            removable.append(item)
    return removable, shared
