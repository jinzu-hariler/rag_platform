"""Retire only the recorded cloud indices of a recycled knowledge document."""
from __future__ import annotations

import json
from dataclasses import replace

from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError


def retire_publications(store, linked: list[dict], all_objects: list[dict]) -> None:
    pending = [item for item in linked if item.get("status") != "deleted"]
    if not pending:
        return
    targets = {}
    for item in pending:
        try:
            target = json.loads(item.get("target_json") or "null")
        except (TypeError, ValueError) as exc:
            raise KnowledgeSyncError("发布历史缺少有效的知识库目标，无法核实云端索引；已保留本地文件") from exc
        if not isinstance(target, dict) or not (target.get("resource_id") or
                (target.get("project") and target.get("collection_name"))):
            raise KnowledgeSyncError("发布历史缺少知识库目标，无法核实云端索引；已保留本地文件")
        targets[item['object_key']] = target
    current = KnowledgeSyncConfig.from_environment()
    client = ArkKnowledgeSyncer(store, None, current)
    for item in pending:
        target = targets[item['object_key']]
        if target.get("endpoint") != current.kb_endpoint:
            raise KnowledgeSyncError("历史知识库 API 地址与当前配置不同，请恢复原服务配置后重试；已保留本地文件")
        config = replace(current, resource_id=target.get("resource_id"),
                         project=target.get("project", current.project),
                         collection=target.get("collection_name", current.collection))
        remote_id = client._validate_provider_doc_id(item.get("remote_document_id"), source="发布历史")
        if any(other.get("document_id") != item["document_id"]
               and other.get("remote_document_id") == remote_id
               and other.get("target_json") == item.get("target_json")
               and other.get("status") != "deleted" for other in all_objects):
            raise KnowledgeSyncError("该云端索引仍被其他文档引用，已保留索引与本地文件")
        payload = {**client._knowledge_target(config), "doc_id": remote_id}
        label = config.resource_id or f"{config.project}/{config.collection}"
        try:
            try:
                client._knowledge_request(config, "/api/knowledge/doc/info", payload)
            except KnowledgeSyncError as exc:
                if not (exc.status_code == 404 or exc.document_missing):
                    raise
            else:
                client._knowledge_request(config, "/api/knowledge/doc/delete", payload)
                try:
                    client._knowledge_request(config, "/api/knowledge/doc/info", payload)
                except KnowledgeSyncError as exc:
                    if not (exc.status_code == 404 or exc.document_missing):
                        raise
                else:
                    raise KnowledgeSyncError("撤回已提交，云端索引尚未消失，请稍后重试永久删除")
        except KnowledgeSyncError as exc:
            if item.get("withdrawal_json"):
                store.record_kb_withdrawal_attempt(item["object_key"], error=str(exc))
            guidance = ("请配置可访问该知识库的 API Key 后重试"
                        if exc.status_code in {401, 403} or "auth" in str(exc).lower()
                        else "请根据上述原因处理后重试")
            raise KnowledgeSyncError(
                f"无法核实历史知识库 {label} 的索引：{exc}；{guidance}，本地文件已保留"
            ) from exc
        store.upsert_kb_sync_object({**item, "status": "deleted", "reason": "回收站永久删除前已确认远端索引撤回"})
        if item.get("withdrawal_json"):
            store.record_kb_withdrawal_attempt(item["object_key"], completed=True)
