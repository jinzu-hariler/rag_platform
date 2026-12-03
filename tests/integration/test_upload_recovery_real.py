"""Real-file/real-cloud regression: copied ledgers, no mock parsers or transports."""
import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from rag_agent.llm import load_env_file
from web.docflow import DocFlowDuplicateError, DocFlowProcessor
from web.docflow_store import DocFlowStore
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
from web.tos_storage import storage
from web.upload_recovery import restore_cloud_assets

ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = "doc_9d32668ba3b40aa68c347e5d558f6c8d"
VERSION = "version_b7e0fe6005a0429d6fb75d4afd019968"


def backup(source, target):
    with sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True) as original, sqlite3.connect(target) as copied:
        original.backup(copied)


def wait_remote_deleted(syncer, config, remote_id):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            syncer._knowledge_request(config, "/api/knowledge/doc/info", {**syncer._knowledge_target(config), "doc_id": remote_id})
        except KnowledgeSyncError as exc:
            if exc.status_code == 404 or exc.document_missing:
                return
            raise
        time.sleep(1)
    pytest.fail("真实火山文档删除后 45 秒仍可读取，保留实际失败信息")


@pytest.fixture
def sample(tmp_path):
    load_env_file(ROOT / ".env")
    database = tmp_path / "docflow.sqlite3"
    backup(ROOT / "output/docflow-local.sqlite3", database)
    store = DocFlowStore(str(database))
    snapshot = store.get_version(DOCUMENT, VERSION)
    source = Path(r"D:\notes_fosho\媒体信息") / snapshot["filename"]
    content = source.read_bytes()
    assert hashlib.sha256(content).hexdigest() == snapshot["content_sha256"]
    archive = tmp_path / "output" / "version.tar.gz"
    archive.parent.mkdir()
    shutil.copyfile(snapshot["archive_path"], archive)
    prefix = "docflow-recovery-acceptance/" + uuid.uuid4().hex
    keys = [prefix + "/original.pdf", prefix + "/package.tar.gz"]
    with sqlite3.connect(database) as connection:
        # Live UI acceptance may already have reimported these bytes under a
        # different document ID. Isolate this case in the COPY, not in the app DB.
        connection.execute("UPDATE docflow_record_states SET status='deleted' WHERE document_id IN "
                           "(SELECT document_id FROM docflow_documents WHERE content_sha256=? AND document_id<>?)",
                           (snapshot["content_sha256"], DOCUMENT))
        connection.execute("UPDATE docflow_jobs SET archive_path=? WHERE document_id=? AND version_id=?", (str(archive), DOCUMENT, VERSION))
        connection.execute("UPDATE docflow_documents SET tos_uri=?,media_package_uri=? WHERE document_id=? AND version_id=?",
                           (f"tos://{os.environ['TOS_BUCKET']}/{keys[0]}", f"tos://{os.environ['TOS_BUCKET']}/{keys[1]}", DOCUMENT, VERSION))
    processor = DocFlowProcessor(output_dir=archive.parent, store=store)
    return processor, content, keys, database


@pytest.mark.parametrize("state,reason", [
    ("deleted", "用户执行软删除；TOS 原件保留 15 天以供恢复"),
    ("deleted", "用户从录入记录中删除"),
    ("deleted", "任意历史原因"), ("deleted", None), ("purged", None),
])
def test_deleted_upload_does_not_block_or_destroy_history(sample, state, reason):
    processor, content, _, _ = sample
    before = processor.store.list_versions(DOCUMENT)
    processor.store.set_record_state(DOCUMENT, VERSION, state, reason=reason)
    processor.check_duplicate_content(content)
    assert processor.store.get_version(DOCUMENT, VERSION)["record_state"] == state
    assert len(processor.store.list_versions(DOCUMENT)) == len(before)


def test_deleted_head_does_not_resurrect_active_history(sample):
    processor, content, _, _ = sample
    store = processor.store
    snapshot = store.get_version(DOCUMENT, VERSION)
    store.set_record_state(DOCUMENT, VERSION, "active")
    next_version = "version_" + uuid.uuid4().hex
    store.create_restored_version(snapshot, version_id=next_version, job_id=uuid.uuid4().hex,
                                 archive_path=snapshot["archive_path"], created_at="2026-12-03T00:00:00+00:00",
                                 expected_current_version_id=VERSION)
    store.set_record_state(DOCUMENT, next_version, "deleted", reason="删除当前文件")
    processor.check_duplicate_content(content)
    assert len(store.list_versions(DOCUMENT)) == 2


def test_restore_never_reclassifies_real_permission_errors_as_missing(sample):
    processor, content, _, _ = sample
    processor.store.set_record_state(DOCUMENT, VERSION, "active")
    secret = os.environ["TOS_SECRET_KEY"]
    try:
        # A real rejected signature, not a substituted SDK or fabricated response.
        os.environ["TOS_SECRET_KEY"] = "invalid-signature-recovery-acceptance"
        with pytest.raises(HTTPException) as failure:
            processor.check_duplicate_content(content)
        assert failure.value.status_code == 403
    finally:
        os.environ["TOS_SECRET_KEY"] = secret


@pytest.mark.skipif(os.environ.get("TOS_WRITE_ACCEPTANCE") != "1", reason="Scoped real cloud writes")
def test_missing_assets_restore_same_version_and_retry(sample, tmp_path):
    processor, content, keys, database = sample
    store = processor.store
    store.set_record_state(DOCUMENT, VERSION, "active", reason="真实缺失场景")
    count = len(store.list_versions(DOCUMENT))
    with storage() as (cloud, bucket):
        try:
            with pytest.raises(DocFlowDuplicateError) as missing:
                processor.check_duplicate_content(content)
            assert missing.value.code == "cloud_assets_missing"
            with pytest.raises(HTTPException) as changed:
                restore_cloud_assets(processor, DOCUMENT, VERSION, content + b"\n")
            assert changed.value.status_code == 422
            restored = restore_cloud_assets(processor, DOCUMENT, VERSION, content)
            assert set(restored["restored"]) == {"original", "package"}
            assert not restored["created_new_version"]
            assert cloud.get_object(bucket, keys[0]).read() == content
            archive = store.archive_for_version(DOCUMENT, VERSION)
            assert cloud.get_object(bucket, keys[1]).read() == archive.read_bytes()
            assert restore_cloud_assets(processor, DOCUMENT, VERSION, content)["restored"] == []
            assert len(store.list_versions(DOCUMENT)) == count
            assert store.get_version(DOCUMENT, VERSION)["record_state"] == "active"
            with pytest.raises(DocFlowDuplicateError) as duplicate:
                processor.check_duplicate_content(content)
            assert duplicate.value.code == "duplicate_content"
            cloud.delete_object(bucket, keys[0])
            assert restore_cloud_assets(processor, DOCUMENT, VERSION, content)["restored"] == ["original"]
            cloud.delete_object(bucket, keys[1])
            assert restore_cloud_assets(processor, DOCUMENT, VERSION, content)["restored"] == ["package"]
            store.set_record_state(DOCUMENT, VERSION, "deleted", reason="真实删除场景")
            with pytest.raises(HTTPException) as deleted:
                restore_cloud_assets(processor, DOCUMENT, VERSION, content)
            assert deleted.value.status_code == 409
        finally:
            for key in keys:
                assert key.startswith("docflow-recovery-acceptance/")
                cloud.delete_object(bucket, key)


@pytest.mark.skipif(os.environ.get("TOS_WRITE_ACCEPTANCE") != "1", reason="Scoped real cloud writes")
def test_restore_api_and_missing_local_package_are_safe(sample, tmp_path):
    processor, content, keys, database = sample
    # Only copied state is opened by this app. No background lifespan workers.
    saved = {name: os.environ.get(name) for name in ("DOCFLOW_DATABASE_URL", "RAG_DATABASE_URL", "SCREEN_CATALOG_DB", "DOCFLOW_OUTPUT_DIR", "RAG_SOURCE_ROOT")}
    os.environ.update(DOCFLOW_DATABASE_URL=str(database), RAG_DATABASE_URL=str(tmp_path / "catalog.sqlite3"),
                      SCREEN_CATALOG_DB=str(tmp_path / "catalog.sqlite3"), DOCFLOW_OUTPUT_DIR=str(processor.output_dir),
                      RAG_SOURCE_ROOT=str(tmp_path / "knowledge"))
    try:
        from web.screen import create_app
        app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3", ROOT / ".env")
        store = app.state.docflow.store
        store.set_record_state(DOCUMENT, VERSION, "active")
    finally:
        # Build the client outside lifespan to keep the real background sync off.
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    client = TestClient(app, raise_server_exceptions=False)
    endpoint = f"/api/docflow/documents/{DOCUMENT}/versions/{VERSION}/restore-cloud"
    with storage() as (cloud, bucket):
        try:
            files = {"file": ("real.pdf", content, "application/pdf")}
            assert client.post(endpoint, files=files, headers={"Origin": "https://untrusted.invalid"}).status_code == 403
            detected = client.post("/api/docflow/jobs/async", files=files, data={"target": "media"})
            assert detected.status_code == 409 and detected.json()["detail"]["code"] == "cloud_assets_missing"
            # A real unavailable local file must fail before restoring the original.
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE docflow_jobs SET archive_path=? WHERE document_id=? AND version_id=?", (str(tmp_path / "absent.tar.gz"), DOCUMENT, VERSION))
            failed = client.post(endpoint, files=files)
            assert failed.status_code == 409, failed.text
            assert not cloud.list_objects_type2(bucket, prefix=keys[0].rsplit("/", 1)[0] + "/").contents
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE docflow_jobs SET archive_path=? WHERE document_id=? AND version_id=?", (str(processor.output_dir / "version.tar.gz"), DOCUMENT, VERSION))
            result = client.post(endpoint, files=files)
            assert result.status_code == 200 and result.json()["created_new_version"] is False, result.text
            assert client.post(endpoint, files=files).json()["restored"] == []
        finally:
            client.close()
            for key in keys:
                cloud.delete_object(bucket, key)


@pytest.mark.skipif(os.environ.get("TOS_WRITE_ACCEPTANCE") != "1", reason="Scoped real cloud writes")
def test_knowledge_sync_repairs_deleted_remote_assets(tmp_path):
    from rag_agent.catalog import LocalDocumentCatalog
    load_env_file(ROOT / ".env")
    # Reuse a real parsed/approved historic article and its actual stored body,
    # not a manufactured LLM result. Publish it under a test-only identity.
    with sqlite3.connect(f"file:{(ROOT / 'catalog.sqlite3').as_posix()}?mode=ro", uri=True) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "document_versions" in tables
        rows = connection.execute("SELECT * FROM document_versions").fetchall()
        columns = [row[1] for row in connection.execute("PRAGMA table_info(document_versions)")]
    historic = [dict(zip(columns, row)) for row in rows]
    approved = next(row for row in historic if json.loads(row["metadata_json"]).get("maintenance_gate") == "ready")
    metadata = json.loads(approved["metadata_json"])
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    body = approved["content"]
    assert body.strip() and hashlib.sha256(body.encode("utf-8")).hexdigest() == approved["content_hash"]
    record = catalog.create("恢复验收-真实知识文档.md", body, metadata={**metadata, "ingest_source": "docflow_knowledge_base",
                            "maintenance_version": 1, "maintenance_needs_scan": False})
    catalog.update_metadata(record.doc_id, {**metadata, "ingest_source": "docflow_knowledge_base",
                            "maintenance_version": 1, "maintenance_needs_scan": False}, expected_version=1)
    store = DocFlowStore(str(tmp_path / "sync.sqlite3"))
    config = replace(KnowledgeSyncConfig.from_environment(), tos_prefix="docflow-kb-small/_recovery-acceptance/" + uuid.uuid4().hex)
    syncer = ArkKnowledgeSyncer(store, catalog, config)
    remote_id = syncer._provider_doc_id(f"{record.doc_id}:v1")
    cloud = syncer._tos(config)
    key = None
    try:
        result = syncer.sync()
        assert result["registered"] == 1 and not result["failed"], result
        key = store.list_kb_sync_objects()[0]["object_key"]
        assert syncer.sync()["unchanged"] == 1
        # TOS missing only, while Ark still contains its parsed index.
        cloud.delete_object(config.tos_bucket, key)
        result = syncer.sync()
        assert result["uploaded"] == 1 and not result["failed"], result
        assert cloud.get_object(config.tos_bucket, key).read().decode("utf-8") == body
        # Ark document missing only, with intact TOS and a locally 'succeeded' row.
        syncer._knowledge_request(config, "/api/knowledge/doc/delete", {**syncer._knowledge_target(config), "doc_id": remote_id})
        wait_remote_deleted(syncer, config, remote_id)
        result = syncer.sync()
        assert result["registered"] == 1 and result["uploaded"] == result["failed"] == 0, (result, store.list_kb_sync_objects())
        cloud.delete_object(config.tos_bucket, key)
        syncer._knowledge_request(config, "/api/knowledge/doc/delete", {**syncer._knowledge_target(config), "doc_id": remote_id})
        wait_remote_deleted(syncer, config, remote_id)
        result = syncer.sync()
        assert result["uploaded"] == result["registered"] == 1 and result["failed"] == 0, result
        assert catalog.get(record.doc_id).version == 1
        assert len(catalog.list_versions(record.doc_id)) == 1
        assert syncer.sync()["unchanged"] == 1
        # Retiring an already manually removed index is also idempotent.
        syncer._knowledge_request(config, "/api/knowledge/doc/delete", {**syncer._knowledge_target(config), "doc_id": remote_id})
        wait_remote_deleted(syncer, config, remote_id)
        catalog.delete(record.doc_id)
        result = syncer.sync()
        assert result["removed"] == 1 and result["failed"] == 0, (result, [row["reason"] for row in store.list_kb_sync_objects()])
    finally:
        try:
            syncer._knowledge_request(config, "/api/knowledge/doc/delete", {**syncer._knowledge_target(config), "doc_id": remote_id})
        except Exception:
            pass
        if key:
            cloud.delete_object(config.tos_bucket, key)
        cloud.close()
