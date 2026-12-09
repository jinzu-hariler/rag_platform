"""Direct, bucket-scoped TOS operations, independent of Ark knowledge sync."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
TEXT_SUFFIXES = {".txt", ".md", ".json", ".csv", ".log", ".yaml", ".yml"}


def same_origin(request: Request) -> None:
    """Do not let another website use a local user's cloud credentials."""
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "allowed_origins", ())
    if origin in allowed:
        return
    if (origin and origin != str(request.base_url).rstrip("/")) or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "仅允许从本平台页面访问 TOS")


def object_key(key: str) -> str:
    if not key or len(key.encode("utf-8")) > 1024 or any(ord(char) < 32 for char in key):
        raise HTTPException(400, "对象路径不能为空、包含控制字符或超过 1024 字节")
    return key


def connection_info() -> dict:
    return {
        "bucket": os.environ.get("TOS_BUCKET", "").strip(),
        "region": os.environ.get("TOS_REGION", "cn-beijing").strip(),
        "endpoint": os.environ.get("TOS_ENDPOINT", "tos-cn-beijing.volces.com").removeprefix("https://").rstrip("/"),
        "configured": all(os.environ.get(name, "").strip() for name in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET")),
    }


@contextmanager
def storage():
    info = connection_info()
    if not info["configured"]:
        raise HTTPException(503, "运行中的服务未加载完整 TOS 配置，请检查启动服务所用的 .env 并重启")
    import tos

    client = tos.TosClientV2(
        os.environ["TOS_ACCESS_KEY"].strip(), os.environ["TOS_SECRET_KEY"].strip(),
        info["endpoint"], info["region"], max_retry_count=0, request_timeout=15, socket_timeout=15,
    )
    try:
        yield client, info["bucket"]
    except HTTPException:
        raise
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        request_id = getattr(exc, "request_id", "")
        messages = {
            403: "火山云拒绝访问，请检查专用 IAM 用户的桶/对象权限",
            404: "桶或文件不存在，请刷新文件列表",
            409: "同名文件已存在，请使用替换操作或更换对象路径",
            412: "文件已被其他操作修改，请刷新后重试",
        }
        message = messages.get(status, "TOS 请求失败，请检查网络、区域和服务地址")
        if request_id:
            message += f"（Request ID: {request_id}）"
        raise HTTPException(status if status in messages else 502, message) from None
    finally:
        client.close()


def file_info(item) -> dict:
    return {
        "key": item.key, "size": item.size, "etag": item.etag,
        "last_modified": item.last_modified.isoformat() if item.last_modified else None,
        "uri": f"tos://{os.environ['TOS_BUCKET'].strip()}/{quote(item.key, safe='/')}",
    }


router = APIRouter(prefix="/api/tos", tags=["TOS"], dependencies=[Depends(same_origin)])


@router.get("/objects")
def list_objects(prefix: str = "", continuation_token: str | None = None,
                 limit: int = Query(100, ge=1, le=1000), directory: bool = False) -> dict:
    if directory and prefix and not prefix.endswith("/"):
        raise HTTPException(400, "目录路径必须以 / 结尾")
    info = connection_info()
    try:
        with storage() as (client, bucket):
            result = client.list_objects_type2(
                bucket, prefix=prefix, delimiter="/" if directory else None,
                continuation_token=continuation_token, max_keys=limit, list_only_once=True,
            )
            return {
                **info, "connected": True, "prefix": prefix,
                "items": [file_info(item) for item in result.contents if not directory or item.key != prefix],
                "folders": [{"key": item.prefix, "name": item.prefix[len(prefix):].rstrip("/")}
                            for item in result.common_prefixes],
                "next_token": result.next_continuation_token if result.is_truncated else None,
                "request_id": result.request_id, "error": None,
            }
    except HTTPException as exc:
        return {**info, "connected": False, "items": [], "folders": [], "next_token": None, "error": exc.detail}


@router.get("/object")
def download_object(key: str) -> StreamingResponse:
    key = object_key(key)
    # Keep the client alive for the entire response, including interrupted downloads.
    manager = storage()
    client, bucket = manager.__enter__()
    try:
        result = client.get_object(bucket, key)
    except Exception:
        import sys
        manager.__exit__(*sys.exc_info())
        raise

    def chunks():
        try:
            for chunk in result:
                yield chunk
        finally:
            manager.__exit__(None, None, None)

    return StreamingResponse(chunks(), media_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(PurePosixPath(key).name, safe='')}",
        "Content-Length": str(result.content_length), "ETag": result.etag,
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/object/content")
def read_text(key: str) -> dict:
    key = object_key(key)
    if PurePosixPath(key).suffix.lower() not in TEXT_SUFFIXES:
        raise HTTPException(415, "该格式不能在线编辑，请下载查看，修改后使用替换文件")
    with storage() as (client, bucket):
        head = client.head_object(bucket, key)
        if head.content_length > MAX_TEXT_BYTES:
            raise HTTPException(413, "在线文本编辑限制为 1 MB，请使用下载和替换文件")
        result = client.get_object(bucket, key, if_match=head.etag)
        try:
            content = result.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(415, "在线编辑仅支持 UTF-8 文本，请下载后替换文件") from None
        return {"key": key, "content": content, "etag": result.etag, "request_id": result.request_id}


@router.post("/objects", status_code=201)
def upload_object(file: UploadFile = File(...), key: str = Form(...)) -> dict:
    key = object_key(key)
    content = file.file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "单个文件不能超过 20 MB")
    with storage() as (client, bucket):
        # Some bucket modes accept a new version despite forbid_overwrite.
        # Check existence explicitly before attempting any create operation.
        try:
            client.head_object(bucket, key)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
        else:
            raise HTTPException(409, "同名文件已存在，请使用替换操作或更换对象路径")
        result = client.put_object(bucket, key, content=content, content_type=file.content_type or "application/octet-stream", forbid_overwrite=True)
        return {"key": key, "size": len(content), "etag": result.etag, "request_id": result.request_id}


@router.put("/object")
def replace_object(key: str, etag: str = Form(...), file: UploadFile = File(...)) -> dict:
    key = object_key(key)
    if not etag.strip():
        raise HTTPException(400, "缺少文件版本 ETag，请刷新后重试")
    content = file.file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "单个文件不能超过 20 MB")
    with storage() as (client, bucket):
        head = client.head_object(bucket, key)
        if head.etag.strip('"') != etag.strip('"'):
            raise HTTPException(412, "文件已被其他操作修改，请刷新后重试")
        # if_match prevents silently overwriting a concurrently changed object.
        result = client.put_object(bucket, key, content=content, content_type=file.content_type or head.content_type,
                                   meta=head.meta, if_match=etag)
        return {"key": key, "size": len(content), "etag": result.etag, "request_id": result.request_id}


@router.delete("/object")
def delete_object(request: Request, key: str, etag: str = Query(min_length=1)) -> dict:
    key = object_key(key)
    store = getattr(getattr(request.app.state, "docflow", None), "store", None)
    from .knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
    from .docflow_store import DocFlowStoreError

    tracked = None

    def mark_deletion():
        if not store:
            return None
        # Unmanaged objects need no knowledge credential. Managed objects must
        # carry a verified, matching publication target before removal.
        if not any(item["object_key"] == key for item in store.list_kb_sync_objects(limit=5000)):
            return None
        try:
            target = ArkKnowledgeSyncer.target_json(KnowledgeSyncConfig.from_environment())
            return store.mark_kb_sync_object_pending_delete(key, target_json=target)
        except (KnowledgeSyncError, DocFlowStoreError) as exc:
            raise HTTPException(409, str(exc)) from exc
    with storage() as (client, bucket):
        try:
            head = client.head_object(bucket, key)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                tracked = mark_deletion()
            if tracked and getattr(exc, "status_code", None) == 404:
                store.resolve_kb_sync_object_delete(key, deleted=True)
                request.app.state.context.cache.clear()
                return {
                    "key": key, "deleted": True, "request_id": None,
                    "knowledge_withdrawal": "pending",
                }
            if tracked:
                store.resolve_kb_sync_object_delete(key, deleted=False)
            raise
        if head.etag.strip('"') != etag.strip('"'):
            if tracked:
                store.resolve_kb_sync_object_delete(key, deleted=False)
            raise HTTPException(412, "文件已被其他操作修改，请刷新后重试")
        tracked = mark_deletion()
        try:
            result = client.delete_object(bucket, key)
        except Exception:
            # Keep the durable marker. Sync verifies object existence before
            # withdrawing Ark, resolving ambiguous cloud responses safely.
            raise
    withdrawal = store.resolve_kb_sync_object_delete(key, deleted=True) if tracked else None
    if withdrawal:
        request.app.state.context.cache.clear()
    return {
        "key": key, "deleted": True, "request_id": result.request_id,
        "knowledge_withdrawal": "pending" if withdrawal else "unmanaged",
    }
