from __future__ import annotations

from types import SimpleNamespace

from web.docflow_store import DocFlowStore
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig
from rag_agent.catalog import LocalDocumentCatalog


def test_explicit_same_content_overwrite_creates_an_immutable_version(tmp_path):
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    first = catalog.create("article.md", "# Article\n")
    second = catalog.update(first.doc_id, "# Article\n", force_version=True)

    assert second.version == 2
    assert catalog.read_version(f"{first.doc_id}:v1") == "# Article\n"
    assert catalog.read_version(f"{first.doc_id}:v2") == "# Article\n"


class Catalog:
    def __init__(self):
        self.records = []
        self.contents = {}

    def list(self, *, lifecycle):
        assert lifecycle == "active"
        return self.records

    def read(self, doc_id):
        return self.contents[doc_id]


class Tos:
    def __init__(self):
        self.uploads = []
        self.deletes = []

    def put_object_from_file(self, bucket, key, path, **kwargs):
        self.uploads.append((bucket, key, kwargs))

    def delete_object(self, bucket, key):
        self.deletes.append((bucket, key))


def test_sync_ledger_keeps_multiple_versions_and_migrates_legacy_row(tmp_path):
    database = str(tmp_path / "docflow.sqlite3")
    store = DocFlowStore(database)
    with store._connect() as connection:
        connection.execute(
            """INSERT INTO docflow_kb_sync_objects(
                document_id, version_id, object_key, content_sha256, remote_document_id,
                status, reason, last_synced_at, updated_at
            ) VALUES ('doc', 'doc:v3', 'small/doc/v3/article.md', 'hash3', 'remote3',
                      'succeeded', NULL, '2026-11-19T00:00:00+00:00', '2026-11-19T00:00:00+00:00')"""
        )

    migrated = DocFlowStore(database)
    migrated.upsert_kb_sync_object({
        "document_id": "doc", "version_id": "doc:v5", "object_key": "small/doc/v5/article.md",
        "content_sha256": "hash5", "remote_document_id": "remote5", "status": "tos_only",
    })
    items = migrated.list_kb_sync_objects(limit=20)
    assert {(item["version_id"], item["status"]) for item in items} == {
        ("doc:v3", "succeeded"), ("doc:v5", "tos_only"),
    }


def test_tos_delete_outbox_is_durable_and_restores_state_on_failed_delete(tmp_path):
    store = DocFlowStore(str(tmp_path / "docflow.sqlite3"))
    store.upsert_kb_sync_object({
        "document_id": "doc", "version_id": "doc:v1", "object_key": "kb/doc/v1.md",
        "content_sha256": "hash", "remote_document_id": "remote", "status": "succeeded",
    })

    pending = store.mark_kb_sync_object_pending_delete("kb/doc/v1.md")
    assert pending["status"] == "pending_delete"
    recovered = DocFlowStore(str(tmp_path / "docflow.sqlite3"))
    assert recovered.list_kb_sync_objects()[0]["status"] == "pending_delete"

    restored = recovered.resolve_kb_sync_object_delete("kb/doc/v1.md", deleted=False)
    assert restored["status"] == "succeeded"
    marked_again = recovered.mark_kb_sync_object_pending_delete("kb/doc/v1.md")
    assert marked_again["status"] == "pending_delete"
    confirmed = recovered.resolve_kb_sync_object_delete("kb/doc/v1.md", deleted=True)
    assert confirmed["status"] == "pending_delete"


def test_sync_registers_current_version_then_removes_old_version(tmp_path):
    store = DocFlowStore(str(tmp_path / "docflow.sqlite3"))
    catalog = Catalog()
    catalog.contents["doc"] = "old version"
    catalog.records = [SimpleNamespace(
        doc_id="doc", name="article.md", version=3,
        metadata={"ingest_source": "docflow_knowledge_base", "maintenance_gate": "ready", "maintenance_labels": []},
    )]
    tos = Tos()
    config = KnowledgeSyncConfig(
        tos_bucket="bucket", tos_prefix="kb-small", tos_access_key="access", tos_secret_key="secret",
        tos_region="cn-beijing", tos_endpoint="tos-cn-beijing.volces.com", kb_api_key="api",
        kb_endpoint="https://example.invalid", project="p", collection="c", resource_id=None,
        timeout=5, poll_seconds=1,
    )

    class Syncer(ArkKnowledgeSyncer):
        def _tos(self, _config):
            return tos

        def _knowledge_request(self, _config, path, payload):
            calls.append((path, payload))
            if path.endswith("/add"):
                return {"code": 0, "data": {"doc_id": f"remote-{payload['tos_path'].split('/')[-2]}"}}
            return {"code": 0, "data": {"status": {"process_status": 0}}}

    calls = []
    syncer = Syncer(store, catalog, config)
    syncer.sync()
    catalog.contents["doc"] = "updated version"
    catalog.records[0] = SimpleNamespace(**{**vars(catalog.records[0]), "version": 5})
    assert store.mark_kb_sync_versions_pending_delete("doc", "doc:v5") == 1
    result = syncer.sync()

    versions = {item["version_id"]: item for item in store.list_kb_sync_objects(limit=20)}
    assert result["registered"] == 1
    assert result["removed"] == 1
    assert versions["doc:v3"]["status"] == "deleted"
    assert versions["doc:v5"]["status"] == "succeeded"
    assert any(path.endswith("/delete") and payload["doc_id"] == "remote-doc_v3" for path, payload in calls)
    assert any(key.endswith("/doc_v3/article.md") for _, key, _ in tos.uploads)
    assert any(key.endswith("/doc_v3/article.md") for _, key in tos.deletes)
