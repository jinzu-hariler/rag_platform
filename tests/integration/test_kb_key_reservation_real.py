"""Real user articles, SQLite ledgers, and opt-in real cloud publishing. No mocks."""
import hashlib
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.llm import load_env_file
from web.docflow_store import DocFlowStore
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
from web.object_naming import publication_key


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def runtime_copy(tmp_path):
    source = Path(os.environ["LOCALAPPDATA"]) / "DocFlow/platform.sqlite3"
    if not source.is_file():
        pytest.skip("Requires the real runtime articles and publication history")
    database = tmp_path / "platform.sqlite3"
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(database) as copied:
            original.backup(copied)
    catalog = LocalDocumentCatalog(tmp_path / "no-input", database)
    store = DocFlowStore(str(database))
    syncer = ArkKnowledgeSyncer(store, catalog)
    candidates = syncer._eligible_documents()
    for document in candidates:
        key = publication_key("docflow-kb-small", document["filename"], document["document_id"],
                              document["version_id"].rsplit(":", 1)[-1])
        owner = store.get_kb_sync_object_by_key(key)
        if owner and owner["document_id"] != document["document_id"] and owner["status"] == "deleted":
            return catalog, store, document, owner
    pytest.skip("Requires a real reuploaded file whose readable path belongs to deleted history")


def uploading(document, key):
    return {**document, "object_key": key, "remote_document_id":
            ArkKnowledgeSyncer._provider_doc_id(document["version_id"]), "status": "uploading"}


def test_real_deleted_history_reproduces_error_and_is_preserved(runtime_copy):
    _, store, document, old = runtime_copy
    item = uploading(document, old["object_key"])
    with pytest.raises(sqlite3.IntegrityError, match="object_key"):
        store.upsert_kb_sync_object(item)
    assert store.reserve_kb_sync_object(item) is False
    assert store.get_kb_sync_object_by_key(old["object_key"]) == old
    key = publication_key("docflow-kb-small", document["filename"], document["document_id"], "v1", collision=True)
    item["object_key"] = key
    assert store.reserve_kb_sync_object(item) is True
    restarted = DocFlowStore(store.database_url)
    assert restarted.reserve_kb_sync_object(item) is True
    assert restarted.get_kb_sync_object_by_key(key)["document_id"] == document["document_id"]
    assert restarted.get_kb_sync_object_by_key(old["object_key"]) == old


def test_real_database_reservation_is_atomic(tmp_path):
    store = DocFlowStore(str(tmp_path / "platform.sqlite3"))
    raw = (ROOT / "docs/声明台账是什么.md").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    def claim(number):
        return store.reserve_kb_sync_object({"document_id": f"doc_{number}", "version_id": f"doc_{number}:v1",
            "object_key": "isolated/same-name/v1/article.md", "content_sha256": digest,
            "remote_document_id": f"reserved_{number}", "status": "uploading"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, range(8)))
    assert results.count(True) == 1
    assert results.count(False) == 7
    assert len(store.list_kb_sync_objects()) == 1


@pytest.mark.skipif(os.environ.get("KB_SYNC_WRITE_ACCEPTANCE") != "1", reason="Explicit isolated real-cloud acceptance")
def test_real_sync_deleted_path_collision_and_retry(runtime_copy, tmp_path):
    original_catalog, _, document, _ = runtime_copy
    load_env_file(ROOT / ".env")
    config = replace(KnowledgeSyncConfig.from_environment(),
                     tos_prefix=f"docflow-kb-small/_acceptance-key-reservation/{uuid.uuid4().hex}")
    database = tmp_path / "cloud-test.sqlite3"
    catalog = LocalDocumentCatalog(tmp_path / "cloud-input", database)
    source = original_catalog.get(document["document_id"])
    record = catalog.create(source.name, original_catalog.read(source.doc_id))
    catalog.update_metadata(record.doc_id, {**source.metadata, "maintenance_version": record.version,
        "maintenance_needs_scan": False}, merge=True)
    store = DocFlowStore(str(database))
    syncer = ArkKnowledgeSyncer(store, catalog, config)
    new = syncer._eligible_documents()[0]
    plain = publication_key(config.tos_prefix, record.name, record.doc_id, "v1")
    old = {**uploading(new, plain), "document_id": "deleted_previous_identity",
           "version_id": "deleted_previous_identity:v1", "remote_document_id": "deleted_previous_identity",
           "status": "deleted", "target_json": syncer.target_json(config)}
    store.upsert_kb_sync_object(old)
    old = store.get_kb_sync_object_by_key(plain)
    remote_id = syncer._provider_doc_id(new["version_id"])
    expected_key = publication_key(config.tos_prefix, record.name, record.doc_id, "v1", collision=True)
    cloud = syncer._tos(config)
    try:
        # The plain path is absent in real TOS but remains reserved in real SQLite.
        with pytest.raises(Exception) as missing:
            cloud.head_object(config.tos_bucket, plain)
        assert getattr(missing.value, "status_code", None) == 404
        result = syncer.sync()
        assert result["registered"] == 1 and result["failed"] == 0, result
        row = store.get_kb_sync_object_by_key(expected_key)
        assert row["status"] == "succeeded"
        assert cloud.get_object(config.tos_bucket, expected_key).read().decode("utf-8") == new["content"]
        assert store.get_kb_sync_object_by_key(plain) == old
        repeated = ArkKnowledgeSyncer(DocFlowStore(str(database)), catalog, config).sync()
        assert repeated["unchanged"] == 1 and repeated["uploaded"] == repeated["failed"] == 0, repeated
        assert store.get_kb_sync_object_by_key(plain) == old
    finally:
        # Only the random test identity and path are eligible for cleanup.
        try:
            syncer._knowledge_request(config, "/api/knowledge/doc/info",
                                     {**syncer._knowledge_target(config), "doc_id": remote_id})
        except KnowledgeSyncError as exc:
            if exc.status_code != 404 and not exc.document_missing:
                raise
        else:
            syncer._knowledge_request(config, "/api/knowledge/doc/delete",
                                     {**syncer._knowledge_target(config), "doc_id": remote_id})
        finally:
            cloud.delete_object(config.tos_bucket, expected_key)
            cloud.close()
