from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from rag_agent.llm import load_env_file
from web.object_naming import allocate_key


class KnowledgeSyncError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, document_missing: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.document_missing = document_missing


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_error(message: str, *secrets: str | None) -> str:
    result = message[:800]
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[redacted]")
    return result


@dataclass(frozen=True)
class KnowledgeSyncConfig:
    tos_bucket: str
    tos_prefix: str
    tos_access_key: str = field(repr=False)
    tos_secret_key: str = field(repr=False)
    tos_region: str
    tos_endpoint: str
    kb_api_key: str = field(repr=False)
    kb_endpoint: str
    project: str
    collection: str
    resource_id: str | None
    timeout: int
    poll_seconds: float

    @classmethod
    def from_environment(cls, env_file: str | Path | None = None) -> "KnowledgeSyncConfig":
        if env_file:
            load_env_file(env_file)
        bucket = os.environ.get("TOS_BUCKET", "").strip()
        access = os.environ.get("TOS_ACCESS_KEY", "").strip()
        secret = os.environ.get("TOS_SECRET_KEY", "").strip()
        api_key = (os.environ.get("VIKING_API_KEY") or os.environ.get("VIKINGDB_API_KEY") or "").strip()
        if not all((bucket, access, secret, api_key)):
            raise KnowledgeSyncError("知识库同步配置未完整设置（TOS_BUCKET、TOS 凭证、VIKING_API_KEY）")
        prefix = os.environ.get("DOCFLOW_KB_SMALL_PREFIX", "docflow-kb-small").strip("/")
        if not prefix:
            raise KnowledgeSyncError("DOCFLOW_KB_SMALL_PREFIX 不能为空")
        endpoint = os.environ.get(
            "VIKING_ENDPOINT", "https://api-knowledgebase.mlp.cn-beijing.volces.com",
        ).rstrip("/")
        if not endpoint.startswith("https://"):
            raise KnowledgeSyncError("VIKING_ENDPOINT 必须使用 HTTPS")
        return cls(
            tos_bucket=bucket,
            tos_prefix=prefix,
            tos_access_key=access,
            tos_secret_key=secret,
            tos_region=os.environ.get("TOS_REGION", "cn-beijing").replace("cn-cn-", "cn-", 1),
            tos_endpoint=os.environ.get("TOS_ENDPOINT", "tos-cn-beijing.volces.com").removeprefix("https://").removeprefix("http://").rstrip("/"),
            kb_api_key=api_key,
            kb_endpoint=endpoint,
            project=os.environ.get("VIKING_PROJECT", "FS_RAG"),
            collection=os.environ.get("VIKING_COLLECTION", "FS_RAG"),
            resource_id=os.environ.get("VIKING_RESOURCE_ID", "").strip() or None,
            timeout=max(1, min(int(os.environ.get("VIKING_TIMEOUT_SECONDS", "30")), 300)),
            poll_seconds=max(0.5, min(float(os.environ.get("DOCFLOW_KB_POLL_SECONDS", "180")), 900)),
        )


class ArkKnowledgeSyncer:
    """Publish approved current knowledge articles to the isolated Ark TOS prefix."""

    def __init__(self, store: Any, catalog: Any, config: KnowledgeSyncConfig | None = None) -> None:
        self.store = store
        self.catalog = catalog
        self.config = config

    def _config(self) -> KnowledgeSyncConfig:
        return self.config or KnowledgeSyncConfig.from_environment()

    def _tos(self, config: KnowledgeSyncConfig) -> Any:
        try:
            import tos
        except ImportError as exc:
            raise KnowledgeSyncError("未安装 TOS SDK") from exc
        return tos.TosClientV2(
            config.tos_access_key, config.tos_secret_key,
            config.tos_endpoint, config.tos_region,
        )

    @staticmethod
    def _knowledge_target(config: KnowledgeSyncConfig) -> dict[str, str]:
        if config.resource_id:
            return {"resource_id": config.resource_id}
        return {"project": config.project, "collection_name": config.collection}

    @classmethod
    def target_json(cls, config: KnowledgeSyncConfig) -> str:
        return json.dumps({"bucket": config.tos_bucket, "region": config.tos_region,
                           "prefix": config.tos_prefix, "endpoint": config.kb_endpoint,
                           **cls._knowledge_target(config)}, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _same_target_with_legacy_region(previous: str | None, current: str) -> bool:
        if not previous:
            return False
        try:
            old = json.loads(previous)
            new = json.loads(current)
        except (TypeError, json.JSONDecodeError):
            return False
        old_region = old.get("region")
        new_region = new.get("region")
        old["region"] = str(old_region or "").replace("cn-cn-", "cn-", 1)
        return old == new and old_region != new_region and old["region"] == new_region

    @staticmethod
    def _provider_doc_id(version_id: str) -> str:
        """Return a deterministic provider-safe ID, separate from local version IDs."""
        digest = hashlib.sha256(version_id.encode("utf-8")).hexdigest()[:40]
        return f"rag_agent_{digest}"

    @staticmethod
    def _validate_provider_doc_id(value: Any, *, source: str) -> str:
        doc_id = str(value or "").strip()
        if not doc_id:
            raise KnowledgeSyncError(f"Ark {source} 未返回有效 doc_id")
        if len(doc_id) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
            raise KnowledgeSyncError(
                f"Ark {source} 返回无效 doc_id（长度须为 1-128，且仅允许字母、数字、下划线、连字符）：{doc_id[:160]}"
            )
        return doc_id

    def _knowledge_request(self, config: KnowledgeSyncConfig, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            config.kb_endpoint + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.kb_api_key}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=config.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            body = {}
            try:
                body = json.loads(exc.read().decode("utf-8"))
                detail = str(body.get("message") or "")
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            # This provider reports a deleted document as HTTP 400/code 1001001,
            # not HTTP 404. Match the exact doc/info diagnostic for this ID;
            # arbitrary validation/auth errors must never trigger re-registration.
            document_missing = (
                path == "/api/knowledge/doc/info" and exc.code == 400
                and str(body.get("code")) == "1001001"
                and detail == f"doc not exist, please check your parameter doc_id: {payload.get('doc_id')}"
            )
            raise KnowledgeSyncError(_safe_error(f"知识库请求失败: {detail or type(exc).__name__} (HTTP {exc.code})", config.kb_api_key),
                                     status_code=exc.code, document_missing=document_missing) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise KnowledgeSyncError(_safe_error(f"知识库网络请求失败: {type(exc).__name__}", config.kb_api_key)) from exc
        if not isinstance(result, dict) or result.get("code") not in (None, 0, "0"):
            detail = str(result.get("message") or "知识库拒绝请求")
            diagnostic = None
            if "docId is not valid" in detail or "doc_id is not valid" in detail:
                request_doc_id = payload.get("doc_id")
                diagnostic = f"请求接口={path}，doc_id={request_doc_id or '未提供'}"
            detail = _safe_error(detail, config.kb_api_key)
            if diagnostic:
                detail = f"{detail}；{diagnostic}"
            raise KnowledgeSyncError(detail)
        return result

    def _eligible_documents(self) -> list[dict[str, Any]]:
        eligible = []
        for record in self.catalog.list(lifecycle="active"):
            metadata = dict(record.metadata or {})
            if metadata.get("ingest_source") != "docflow_knowledge_base":
                continue
            labels = set(metadata.get("maintenance_labels") or [])
            if (metadata.get("maintenance_needs_scan") or metadata.get("maintenance_gate") != "ready"
                    or metadata.get("maintenance_version") != record.version):
                continue
            if labels.intersection({"conflict", "duplicate", "to_delete", "pending_review", "scan_error", "unscanned"}):
                continue
            content = self.catalog.read(record.doc_id)
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            version_id = f"{record.doc_id}:v{record.version}"
            eligible.append({
                "document_id": record.doc_id,
                "version_id": version_id,
                "filename": record.name,
                "content": content,
                "content_sha256": digest,
            })
        return eligible

    @staticmethod
    def _response_data(response: dict[str, Any]) -> dict[str, Any]:
        value = response.get("data")
        return value if isinstance(value, dict) else {}

    def _wait_processed(self, config: KnowledgeSyncConfig, remote_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + config.poll_seconds
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self._knowledge_request(
                config, "/api/knowledge/doc/info",
                {**self._knowledge_target(config), "doc_id": remote_id},
            )
            state = self._response_data(last).get("status") or {}
            if isinstance(state, dict):
                status = state.get("process_status")
                if status in (0, "0"):
                    return last
                if status in (1, "1"):
                    raise KnowledgeSyncError(str(state.get("failed_msg") or "知识库解析失败"))
            time.sleep(2)
        raise KnowledgeSyncError("等待知识库解析超时")

    def sync(self) -> dict[str, Any]:
        run_id = "kb_sync_" + os.urandom(12).hex()
        self.store.start_kb_sync_run(run_id)
        summary = {"eligible": 0, "uploaded": 0, "registered": 0, "unchanged": 0, "removed": 0, "failed": 0, "deferred": 0}
        config: KnowledgeSyncConfig | None = None
        tos_client = None
        try:
            config = self._config()
            target_json = self.target_json(config)
            tos_client = self._tos(config)
            eligible = self._eligible_documents()
            prior_items = self.store.list_kb_sync_objects(limit=5000)
            eligible_versions = {(item["document_id"], item["version_id"]) for item in eligible}
            prior = {}
            # Explicit platform deletions are durably marked before sync. Do
            # not recreate their TOS assets while the matching target retries.
            pending_withdrawals = set()
            withdrawn_versions = set()
            deferred_versions = set()
            for item in prior_items:
                version_key = (item["document_id"], item["version_id"])
                withdrawal = json.loads(item["withdrawal_json"]) if item.get("withdrawal_json") else {}
                withdrawal_target = withdrawal.get("target_json")
                item_target = item.get("target_json")
                withdrawal_matches = (not withdrawal or withdrawal_target == target_json
                    or self._same_target_with_legacy_region(withdrawal_target, target_json))
                item_matches = (not item_target or item_target == target_json
                    or self._same_target_with_legacy_region(item_target, target_json))
                if item.get("status") == "deleted":
                    if withdrawal.get("completed_at"):
                        if withdrawal_matches and item_matches:
                            withdrawn_versions.add(version_key)
                        elif version_key in eligible_versions:
                            self.store.clear_completed_kb_withdrawal(item["object_key"])
                    continue
                if not withdrawal_matches or not item_matches:
                    if withdrawal or version_key in eligible_versions:
                        deferred_versions.add(version_key)
                    continue
                prior[version_key] = item
                if not withdrawal:
                    continue
                withdrawn_versions.add(version_key)
                try:
                    tos_client.head_object(config.tos_bucket, item["object_key"])
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 404:
                        self.store.resolve_kb_sync_object_delete(item["object_key"], deleted=True)
                        pending_withdrawals.add(version_key)
                        continue
                    raise
                if withdrawal.get("tos_deleted_at"):
                    raise KnowledgeSyncError("已删除的受管对象重新出现，请人工核对后再恢复发布")
                self.store.resolve_kb_sync_object_delete(item["object_key"], deleted=False)
                withdrawn_versions.discard(version_key)
            eligible = [document for document in eligible
                        if (document["document_id"], document["version_id"]) not in withdrawn_versions
                        and (document["document_id"], document["version_id"]) not in deferred_versions]
            summary["deferred"] = len(deferred_versions)
            summary["eligible"] = len(eligible)
            active_versions = {(item["document_id"], item["version_id"]) for item in eligible}
            # Waiting/failed new versions must not withdraw a usable old version.
            active_document_ids = {record.doc_id for record in self.catalog.list(lifecycle="active")}
            active_remote_ids: dict[str, str] = {}
            allocation_errors = []
            for document in eligible:
                version_key = (document["document_id"], document["version_id"])
                previous = prior.get(version_key)
                key = previous["object_key"] if previous else None
                remote_id = self._provider_doc_id(document["version_id"])
                previous_remote_id_valid = False
                if previous and previous.get("remote_document_id"):
                    try:
                        remote_id = self._validate_provider_doc_id(previous["remote_document_id"], source="同步账本")
                        previous_remote_id_valid = True
                    except KnowledgeSyncError:
                        # Legacy rows may contain local IDs such as ``doc_x:v4``.
                        # Reimport with a valid deterministic ID and retain an explicit failure if Ark cannot reconcile it.
                        remote_id = self._provider_doc_id(document["version_id"])
                item = {**document, "object_key": key, "remote_document_id": remote_id, "status": "uploading", "reason": None,
                        "target_json": target_json}
                reserved = False
                try:
                    exists = False
                    if previous:
                        self.store.upsert_kb_sync_object(item)
                        reserved = True
                        try:
                            head = tos_client.head_object(config.tos_bucket, key)
                            meta = head.meta or {}
                            if (meta.get("version_id", meta.get("source_version_id")) != document["version_id"]
                                    or meta.get("content_sha256") != document["content_sha256"]):
                                raise KnowledgeSyncError("已登记发布路径存在归属或哈希不一致的对象，禁止覆盖")
                            exists = True
                        except Exception as exc:
                            if getattr(exc, "status_code", None) != 404:
                                raise
                    else:
                        version = document["version_id"].rsplit(":", 1)[-1]
                        def reserve(candidate: str) -> bool:
                            item["object_key"] = candidate
                            return self.store.reserve_kb_sync_object(item)

                        key, exists = allocate_key(tos_client, config.tos_bucket, config.tos_prefix,
                                                   document["filename"], document["document_id"], version,
                                                   document["version_id"], document["content_sha256"],
                                                   reserve_key=reserve)
                        reserved = True
                    with tempfile.NamedTemporaryFile(prefix="docflow-kb-", suffix=Path(document["filename"]).suffix or ".md", delete=False) as temp:
                        temp_path = Path(temp.name)
                        temp.write(document["content"].encode("utf-8"))
                    try:
                        if not exists:
                            tos_client.put_object_from_file(
                                config.tos_bucket, key, str(temp_path),
                                forbid_overwrite=True,
                                content_type="text/markdown; charset=utf-8",
                                meta={"doc_id": remote_id, "document_id": document["document_id"], "version_id": document["version_id"],
                                      "source_version_id": document["version_id"], "content_sha256": document["content_sha256"]},
                            )
                    finally:
                        temp_path.unlink(missing_ok=True)
                    summary["uploaded"] += int(not exists)
                    remote_exists = False
                    if previous and previous_remote_id_valid:
                        try:
                            self._knowledge_request(config, "/api/knowledge/doc/info", {
                                **self._knowledge_target(config), "doc_id": remote_id,
                            })
                            remote_exists = True
                        except KnowledgeSyncError as exc:
                            if exc.status_code != 404 and not exc.document_missing:
                                raise
                    if not remote_exists:
                        add = self._knowledge_request(config, "/api/knowledge/doc/add", {
                            **self._knowledge_target(config), "doc_id": remote_id,
                            "add_type": "tos", "tos_path": f"{config.tos_bucket}/{key}",
                        })
                        response_data = self._response_data(add)
                        response_doc_id = response_data.get("doc_id") or response_data.get("docId")
                        remote_id = self._validate_provider_doc_id(response_doc_id or remote_id, source="add 响应")
                    self._wait_processed(config, remote_id)
                    latest = self.catalog.get(document["document_id"])
                    if f"{latest.doc_id}:v{latest.version}" != document["version_id"] or latest.lifecycle != "active":
                        raise KnowledgeSyncError("录入版本已变化，保留上一发布版本，等待最新版本审批")
                    if (latest.metadata.get("maintenance_gate") != "ready"
                            or latest.metadata.get("maintenance_version") != latest.version
                            or latest.metadata.get("maintenance_needs_scan") is True):
                        raise KnowledgeSyncError("云端解析期间健康门禁已变化，保留上一发布版本")
                    unchanged = (exists and remote_exists and previous.get("status") == "succeeded"
                                 and previous.get("content_sha256") == document["content_sha256"])
                    summary["unchanged" if unchanged else "registered"] += 1
                    self.store.upsert_kb_sync_object({
                        **document, "object_key": key, "remote_document_id": remote_id,
                        "status": "succeeded", "reason": None, "last_synced_at": _now(),
                        "target_json": target_json,
                    })
                    active_remote_ids[document["document_id"]] = remote_id
                except Exception as exc:
                    summary["failed"] += 1
                    reason = _safe_error(str(exc), config.kb_api_key, config.tos_secret_key)
                    if not reserved:
                        allocation_errors.append(f"{document['filename']}：{reason}")
                        continue
                    self.store.upsert_kb_sync_object({
                        **document, "object_key": key, "remote_document_id": remote_id,
                        "status": "failed", "reason": reason,
                        "last_synced_at": previous.get("last_synced_at") if previous else None,
                    })

            for version_key, item in prior.items():
                if version_key in active_versions:
                    continue
                if item.get("status") == "deleted":
                    continue
                if (version_key not in pending_withdrawals
                        and item["document_id"] in active_document_ids
                        and item["document_id"] not in active_remote_ids):
                    # Keep the last published version until its replacement is registered.
                    continue
                key = item["object_key"]
                try:
                    if (item.get("target_json") != target_json
                            and not self._same_target_with_legacy_region(item.get("target_json"), target_json)):
                        raise KnowledgeSyncError("远端撤回缺少当前目标的归属凭证，请先核准该历史发布记录")
                    if item.get("status") in {"succeeded", "registered", "uploaded", "failed", "uploading", "pending_delete"}:
                        if active_remote_ids.get(item["document_id"]) == item["remote_document_id"]:
                            raise KnowledgeSyncError(
                                "新旧版本共用同一 Ark 文档 ID，无法确认删除只影响旧版本；已保留远端对象并标记失败"
                            )
                        try:
                            self._knowledge_request(config, "/api/knowledge/doc/info", {
                                **self._knowledge_target(config), "doc_id": item["remote_document_id"],
                            })
                        except KnowledgeSyncError as exc:
                            if exc.status_code != 404 and not exc.document_missing:
                                raise
                        else:
                            self._knowledge_request(config, "/api/knowledge/doc/delete", {
                                **self._knowledge_target(config), "doc_id": item["remote_document_id"],
                            })
                            try:
                                self._knowledge_request(config, "/api/knowledge/doc/info", {
                                    **self._knowledge_target(config), "doc_id": item["remote_document_id"],
                                })
                            except KnowledgeSyncError as exc:
                                if exc.status_code != 404 and not exc.document_missing:
                                    raise
                            else:
                                raise KnowledgeSyncError("删除请求已受理，远端文档尚可查询；下次同步继续确认")
                        # Retain version assets for history and rollback. Only the
                        # managed remote index is retired here.
                    self.store.upsert_kb_sync_object({
                        **item, "status": "deleted",
                        "reason": "平台删除 TOS 对象后已撤回对应远端文档"
                        if version_key in pending_withdrawals else "来源文档不再满足知识库准入条件",
                        "last_synced_at": _now(),
                    })
                    summary["removed"] += 1
                    if version_key in pending_withdrawals:
                        self.store.record_kb_withdrawal_attempt(key, completed=True)
                except Exception as exc:
                    summary["failed"] += 1
                    if version_key in pending_withdrawals:
                        self.store.record_kb_withdrawal_attempt(key, error=_safe_error(str(exc), config.kb_api_key, config.tos_secret_key))
                    self.store.upsert_kb_sync_object({
                        **item, "status": "pending_delete" if version_key in pending_withdrawals else "failed", "reason": _safe_error(
                            f"历史版本 {item['version_id']} 远端清理失败，未标记为已删除：{exc}",
                            config.kb_api_key, config.tos_secret_key,
                        ),
                    })
            self.store.finish_kb_sync_run(run_id, status="completed" if not summary["failed"] else "partial",
                                         summary=summary, error="；".join(allocation_errors)[:800] or None)
            return {"run_id": run_id, "status": "completed" if not summary["failed"] else "partial", **summary}
        except Exception as exc:
            error = _safe_error(
                str(exc),
                config.kb_api_key if config else os.environ.get("VIKING_API_KEY"),
                config.tos_secret_key if config else os.environ.get("TOS_SECRET_KEY"),
            )
            self.store.finish_kb_sync_run(run_id, status="failed", summary=summary, error=error)
            raise KnowledgeSyncError(error) from exc
        finally:
            if tos_client is not None:
                tos_client.close()
