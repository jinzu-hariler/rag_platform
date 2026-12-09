from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import pytest

from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError


class Catalog:
    def __init__(self):
        self.records = [
            SimpleNamespace(doc_id="doc_ready", name="article.md", version=2, metadata={
                "ingest_source": "docflow_knowledge_base", "maintenance_gate": "ready",
                "maintenance_labels": [],
            }),
            SimpleNamespace(doc_id="doc_review", name="review.md", version=1, metadata={
                "ingest_source": "docflow_knowledge_base", "maintenance_gate": "review",
                "maintenance_labels": [],
            }),
            SimpleNamespace(doc_id="media_doc", name="media.md", version=1, metadata={
                "ingest_source": "docflow_media", "maintenance_gate": "ready",
                "maintenance_labels": [],
            }),
        ]
        for record in self.records:
            record.lifecycle = "active"
            record.metadata["maintenance_version"] = record.version

    def list(self, *, lifecycle):
        assert lifecycle == "active"
        return self.records

    def read(self, doc_id):
        return {"doc_ready": "# Ready article\n"}[doc_id]

    def get(self, doc_id):
        return next(item for item in self.records if item.doc_id == doc_id)


class Store:
    def __init__(self):
        self.objects = {}
        self.runs = []

    def start_kb_sync_run(self, run_id):
        self.runs.append({"run_id": run_id, "status": "running"})

    def finish_kb_sync_run(self, run_id, *, status, summary, error=None):
        self.runs[-1].update(status=status, summary=summary, error=error)

    def list_kb_sync_objects(self, *, limit):
        return list(self.objects.values())[:limit]

    def upsert_kb_sync_object(self, item):
        self.objects[item["document_id"]] = dict(item)

    def reserve_kb_sync_object(self, item):
        if any(row["object_key"] == item["object_key"]
               and (row["document_id"], row["version_id"]) != (item["document_id"], item["version_id"])
               for row in self.objects.values()):
            return False
        self.upsert_kb_sync_object(item)
        return True

    def mark_kb_sync_object_pending_delete(self, object_key):
        for document_id, item in self.objects.items():
            if item["object_key"] == object_key:
                item["status"] = "pending_delete"
                item["reason"] = "TOS 对象已删除，等待撤回知识库索引"
                item["withdrawal_json"] = json.dumps({"target_json": item["target_json"]})
                return dict(item)
        return None

    def resolve_kb_sync_object_delete(self, object_key, *, deleted):
        for document_id, item in self.objects.items():
            if item["object_key"] == object_key:
                item["status"] = "pending_delete" if deleted else "succeeded"
                return dict(item)
        return None

    def record_kb_withdrawal_attempt(self, object_key, *, error=None, completed=False):
        for item in self.objects.values():
            if item["object_key"] == object_key and item.get("withdrawal_json"):
                withdrawal = json.loads(item["withdrawal_json"])
                withdrawal["attempts"] = withdrawal.get("attempts", 0) + 1
                withdrawal["last_error"] = error
                if completed:
                    withdrawal["completed_at"] = "test-completed"
                item["withdrawal_json"] = json.dumps(withdrawal)
                return

    def clear_completed_kb_withdrawal(self, object_key):
        for item in self.objects.values():
            if item["object_key"] == object_key and item.get("status") == "deleted":
                withdrawal = json.loads(item.get("withdrawal_json") or "{}")
                if withdrawal.get("completed_at"):
                    item["withdrawal_json"] = None
                    return True
        return False


class Tos:
    def __init__(self):
        self.uploads = []
        self.deletes = []
        self.objects = set()

    def put_object_from_file(self, bucket, key, path, **kwargs):
        self.uploads.append((bucket, key, kwargs))
        self.objects.add(key)

    def head_object(self, bucket, key):
        if key not in self.objects:
            error = RuntimeError("not found")
            error.status_code = 404
            raise error
        return SimpleNamespace(meta={
            "version_id": "doc_ready:v2",
            "content_sha256": hashlib.sha256("# Ready article\n".encode()).hexdigest(),
        })

    def list_objects_type2(self, bucket, **kwargs):
        prefix = kwargs["prefix"]
        return SimpleNamespace(
            contents=[SimpleNamespace(key=key) for key in sorted(self.objects) if key.startswith(prefix)],
            is_truncated=False,
        )

    def delete_object(self, bucket, key):
        self.deletes.append((bucket, key))
        self.objects.discard(key)

    def close(self):
        pass


def test_sync_isolates_ready_knowledge_and_is_idempotent(tmp_path):
    store = Store()
    catalog = Catalog()
    tos = Tos()
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id=None, timeout=5, poll_seconds=1,
    )

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/add"):
                return {"code": 0, "data": {"doc_id": "remote-1"}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    calls = []
    syncer = Syncer(store, catalog, config)
    first = syncer.sync()
    second = syncer.sync()

    assert first["registered"] == 1
    assert second["unchanged"] == 1
    assert len(tos.uploads) == 1
    assert [path for path, _ in calls].count("/api/knowledge/doc/add") == 1
    assert store.objects["doc_ready"]["remote_document_id"] == "remote-1"
    assert store.objects["doc_ready"]["content_sha256"] == hashlib.sha256("# Ready article\n".encode()).hexdigest()
    assert all("doc_review" not in str(payload) and "media_doc" not in str(payload) for _, payload in calls)
    add_payload = next(payload for path, payload in calls if path.endswith("/add"))
    assert add_payload["doc_id"].startswith("rag_agent_")
    assert ":" not in add_payload["doc_id"]
    info_payload = next(payload for path, payload in calls if path.endswith("/info"))
    assert info_payload["doc_id"] == store.objects["doc_ready"]["remote_document_id"]


def test_sync_records_missing_configuration_as_failed_run():
    store = Store()
    syncer = ArkKnowledgeSyncer(store, Catalog(), config=None)
    syncer._config = lambda: (_ for _ in ()).throw(RuntimeError("missing credentials"))

    try:
        syncer.sync()
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected configuration failure")

    assert store.runs[0]["status"] == "failed"
    assert "missing credentials" in store.runs[0]["error"]


def test_tos_region_corrects_duplicated_cn_prefix(monkeypatch):
    monkeypatch.setenv("TOS_BUCKET", "bucket")
    monkeypatch.setenv("TOS_ACCESS_KEY", "access")
    monkeypatch.setenv("TOS_SECRET_KEY", "secret")
    monkeypatch.setenv("VIKING_API_KEY", "api")
    monkeypatch.setenv("TOS_REGION", "cn-cn-guangzhou")
    monkeypatch.setenv("TOS_ENDPOINT", "tos-cn-guangzhou.volces.com")

    assert KnowledgeSyncConfig.from_environment().tos_region == "cn-guangzhou"


def test_legacy_mistyped_region_is_the_only_allowed_target_migration():
    old = json.dumps({"bucket": "mediaai", "region": "cn-cn-guangzhou", "prefix": "docflow-kb-small",
                      "endpoint": "https://api-knowledgebase.mlp.cn-beijing.volces.com",
                      "resource_id": "kb-example"}, sort_keys=True)
    corrected = json.dumps({"bucket": "mediaai", "region": "cn-guangzhou", "prefix": "docflow-kb-small",
                            "endpoint": "https://api-knowledgebase.mlp.cn-beijing.volces.com",
                            "resource_id": "kb-example"}, sort_keys=True)
    changed_bucket = json.dumps({"bucket": "other", "region": "cn-guangzhou", "prefix": "docflow-kb-small",
                                 "endpoint": "https://api-knowledgebase.mlp.cn-beijing.volces.com",
                                 "resource_id": "kb-example"}, sort_keys=True)

    assert ArkKnowledgeSyncer._same_target_with_legacy_region(old, corrected)
    assert not ArkKnowledgeSyncer._same_target_with_legacy_region(old, changed_bucket)


@pytest.mark.parametrize(
    ("ledger_id", "ledger_status"),
    [("doc_ready:v2", "succeeded"), ("remote-existing", "failed")],
)
def test_same_content_retries_untrusted_or_failed_ledger_records(tmp_path, ledger_id, ledger_status):
    store = Store()
    catalog = Catalog()
    tos = Tos()
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id=None, timeout=5, poll_seconds=1,
    )
    store.objects["doc_ready"] = {
        "document_id": "doc_ready",
        "version_id": "doc_ready:v2",
        "object_key": "kb-small/doc_ready/doc_ready_v2/article.md",
        "content_sha256": hashlib.sha256("# Ready article\n".encode()).hexdigest(),
        "remote_document_id": ledger_id,
        "status": ledger_status,
        "reason": "prior attempt",
    }
    tos.objects.add("kb-small/doc_ready/doc_ready_v2/article.md")
    calls = []

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/add"):
                return {"code": 0, "data": {}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    result = Syncer(store, catalog, config).sync()

    assert result["registered"] == 1
    assert result["unchanged"] == 0
    assert len(tos.uploads) == 0  # Verified immutable version asset is reused.
    assert [path for path, _ in calls].count("/api/knowledge/doc/add") == int(ledger_status == "succeeded")
    assert store.objects["doc_ready"]["status"] == "succeeded"
    if ledger_status == "succeeded":
        assert store.objects["doc_ready"]["remote_document_id"].startswith("rag_agent_")
    else:
        assert store.objects["doc_ready"]["remote_document_id"] == ledger_id


def test_platform_marked_tos_deletion_withdraws_remote_document_without_reupload():
    store = Store()
    catalog = Catalog()
    tos = Tos()
    object_key = "kb-small/doc_ready/doc_ready_v2/article.md"
    remote_id = "rag_agent_" + "a" * 32
    store.objects["doc_ready"] = {
        "document_id": "doc_ready", "version_id": "doc_ready:v2",
        "object_key": object_key,
        "content_sha256": hashlib.sha256("# Ready article\n".encode()).hexdigest(),
        "remote_document_id": remote_id, "status": "succeeded", "reason": None,
    }
    tos.objects.add(object_key)
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id=None, timeout=5, poll_seconds=1,
    )
    calls = []

    class Syncer(ArkKnowledgeSyncer):
        remote_deleted = False
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/delete"):
                self.remote_deleted = True
            if path.endswith("/info") and self.remote_deleted:
                raise KnowledgeSyncError("not found", status_code=404)
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    syncer = Syncer(store, catalog, config)
    first = syncer.sync()
    assert first["removed"] == 0 and first["unchanged"] == 1
    tos.objects.remove(object_key)
    store.mark_kb_sync_object_pending_delete(object_key)

    result = syncer.sync()

    assert result["removed"] == 1 and result["failed"] == 0
    assert not tos.uploads
    assert store.objects["doc_ready"]["status"] == "deleted"
    assert ("/api/knowledge/doc/delete", {"project": "p", "collection_name": "c", "doc_id": remote_id}) in calls
    assert store.objects["doc_ready"]["reason"] == "平台删除 TOS 对象后已撤回对应远端文档"

    third = syncer.sync()
    assert third["removed"] == 0 and third["failed"] == 0
    assert not tos.uploads


def test_old_target_withdrawal_is_deferred_without_blocking_current_target():
    store = Store()
    catalog = Catalog()
    tos = Tos()
    old_target = json.dumps({"bucket": "old-bucket", "region": "cn-guangzhou",
                             "prefix": "kb-small", "resource_id": "old-resource"}, sort_keys=True)
    current_config = KnowledgeSyncConfig(
        tos_bucket="new-bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id="new-resource", timeout=5, poll_seconds=1,
    )
    store.objects["doc_review"] = {
        "document_id": "doc_review", "version_id": "doc_review:v1",
        "object_key": "kb-small/doc_review/v1/article.md",
        "content_sha256": "old-content", "remote_document_id": "old-remote-id",
        "status": "pending_delete", "target_json": old_target,
        "withdrawal_json": json.dumps({"target_json": old_target, "attempts": 2}),
    }
    calls = []

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/add"):
                return {"code": 0, "data": {"doc_id": "current-target-doc"}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    result = Syncer(store, catalog, current_config).sync()

    assert result["status"] == "completed"
    assert result["deferred"] == 1
    assert result["eligible"] == result["registered"] == 1
    assert store.objects["doc_review"]["status"] == "pending_delete"
    assert store.objects["doc_review"]["target_json"] == old_target
    assert store.objects["doc_review"]["withdrawal_json"]
    assert store.objects["doc_ready"]["target_json"] == ArkKnowledgeSyncer.target_json(current_config)
    assert any(path.endswith("/add") for path, _ in calls)


def test_completed_old_target_withdrawal_does_not_block_republish():
    store = Store()
    catalog = Catalog()
    tos = Tos()
    old_target = json.dumps({"bucket": "old-bucket", "resource_id": "old-resource"}, sort_keys=True)
    config = KnowledgeSyncConfig(
        tos_bucket="new-bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p", collection="c",
        resource_id=None, timeout=5, poll_seconds=1,
    )
    store.objects["doc_ready"] = {
        "document_id": "doc_ready", "version_id": "doc_ready:v2",
        "object_key": "kb-small/doc_ready/v2/article.md",
        "content_sha256": hashlib.sha256("# Ready article\n".encode()).hexdigest(),
        "remote_document_id": "old-remote-id", "status": "deleted", "target_json": old_target,
        "withdrawal_json": json.dumps({"target_json": old_target, "completed_at": "2026-12-08T00:00:00Z"}),
    }

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            if path.endswith("/add"):
                return {"code": 0, "data": {"doc_id": "new-target-doc"}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    result = Syncer(store, catalog, config).sync()

    assert result["status"] == "completed"
    assert result["deferred"] == 0
    assert result["registered"] == 1
    assert store.objects["doc_ready"]["status"] == "succeeded"
    assert store.objects["doc_ready"].get("withdrawal_json") is None


def test_sync_config_loads_deployment_env_without_exposing_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TOS_ACCESS_KEY=test-ak\n"
        "TOS_SECRET_KEY=test-sk\n"
        "TOS_BUCKET=test-bucket\n"
        "TOS_ENDPOINT=https://tos-cn-beijing.volces.com/\n"
        "VIKING_API_KEY=test-viking\n"
        "VIKING_ENDPOINT=https://kb.example.test/\n"
        "VIKING_PROJECT=test-project\n"
        "VIKING_COLLECTION=test-collection\n"
        "VIKING_TIMEOUT_SECONDS=9999\n"
        "DOCFLOW_KB_POLL_SECONDS=0.1\n",
        encoding="utf-8",
    )
    for key in (
        "TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET", "VIKING_API_KEY",
        "VIKING_ENDPOINT", "VIKING_PROJECT", "VIKING_COLLECTION",
        "VIKING_TIMEOUT_SECONDS", "DOCFLOW_KB_POLL_SECONDS",
        "TOS_ENDPOINT", "TOS_REGION", "VIKING_RESOURCE_ID",
    ):
        monkeypatch.delenv(key, raising=False)

    config = KnowledgeSyncConfig.from_environment(env_file)

    assert config.tos_bucket == "test-bucket"
    assert config.tos_endpoint == "tos-cn-beijing.volces.com"
    assert config.kb_endpoint == "https://kb.example.test"
    assert config.project == "test-project"
    assert config.collection == "test-collection"
    assert config.timeout == 300
    assert config.poll_seconds == 0.5
    assert "test-sk" not in repr(config)


def test_sync_config_rejects_non_https_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TOS_ACCESS_KEY=a\nTOS_SECRET_KEY=b\nTOS_BUCKET=c\n"
        "VIKING_API_KEY=d\nVIKING_ENDPOINT=http://kb.example.test\n",
        encoding="utf-8",
    )
    for key in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET", "VIKING_API_KEY", "VIKING_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(KnowledgeSyncError, match="HTTPS"):
        KnowledgeSyncConfig.from_environment(env_file)


def test_provider_doc_id_is_deterministic_and_validates_provider_responses():
    version_id = "doc_0123456789abcdef:v4"
    expected = ArkKnowledgeSyncer._provider_doc_id(version_id)

    assert ArkKnowledgeSyncer._provider_doc_id(version_id) == expected
    assert len(expected) <= 128
    assert all(character.isalnum() or character in "_-" for character in expected)
    assert ArkKnowledgeSyncer._validate_provider_doc_id("rag_agent_smoke_001", source="test") == "rag_agent_smoke_001"
    with pytest.raises(KnowledgeSyncError, match="无效 doc_id"):
        ArkKnowledgeSyncer._validate_provider_doc_id("doc_012:v4", source="add 响应")


def test_missing_add_response_id_uses_provider_safe_id_for_info(tmp_path):
    store = Store()
    catalog = Catalog()
    tos = Tos()
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id=None, timeout=5, poll_seconds=1,
    )
    calls = []

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/add"):
                return {"code": 0, "data": {}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    Syncer(store, catalog, config).sync()
    add_path, add_payload = next(item for item in calls if item[0].endswith("/add"))
    info_path, info_payload = next(item for item in calls if item[0].endswith("/info"))
    assert add_path.endswith("/add") and info_path.endswith("/info")
    assert add_payload["doc_id"] == info_payload["doc_id"]
    assert add_payload["doc_id"] == store.objects["doc_ready"]["remote_document_id"]


def test_docid_validation_error_includes_endpoint_and_submitted_id():
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access",
        tos_secret_key="secret", tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com",
        kb_api_key="api", kb_endpoint="https://example.invalid", project="p",
        collection="c", resource_id=None, timeout=5, poll_seconds=1,
    )

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"code": 1001, "message": "docId is not valid"}).encode()

    with patch("web.knowledge_sync.urllib.request.urlopen", return_value=Response()):
        with pytest.raises(KnowledgeSyncError, match=r"接口=/api/knowledge/doc/info，doc_id=rag_agent_smoke_001"):
            ArkKnowledgeSyncer(Store(), Catalog(), config)._knowledge_request(
                config, "/api/knowledge/doc/info", {"doc_id": "rag_agent_smoke_001"},
            )
