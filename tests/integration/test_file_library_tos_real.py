"""Opt-in lifecycle acceptance against isolated, temporary TOS keys."""
from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from rag_agent.llm import load_env_file
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig
from web.screen import create_app

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "README.md"


def test_real_tos_recycle_deletes_small_bucket_and_restore_reuploads(tmp_path):
    if os.environ.get("DOCFLOW_RUN_TOS_ACCEPTANCE") != "1":
        pytest.skip("Set DOCFLOW_RUN_TOS_ACCEPTANCE=1 to use isolated temporary TOS objects")
    if not SAMPLE.is_file():
        pytest.skip("Repository README.md is unavailable")

    load_env_file(ROOT / ".env")
    required = ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "TOS_BUCKET", "VIKING_API_KEY")
    if any(not os.environ.get(name, "").strip() for name in required):
        pytest.skip("TOS credentials are not configured")

    import tos

    prefix = os.environ.get("DOCFLOW_TEST_TOS_PREFIX", "").strip() or f"codex-acceptance-{uuid.uuid4().hex}"
    if "/" in prefix or "\\" in prefix or not prefix.startswith("codex-acceptance-"):
        pytest.fail("DOCFLOW_TEST_TOS_PREFIX must be one isolated segment beginning with codex-acceptance-")
    nonce = uuid.uuid4().hex
    raw_prefix = f"{prefix}/raw"
    small_prefix = f"{prefix}/small"
    env_names = (
        "DOCFLOW_KB_RAW_PREFIX", "DOCFLOW_KB_SMALL_PREFIX", "DOCFLOW_KB_SYNC_INTERVAL_SECONDS",
        "VIKING_RESOURCE_ID",
    )
    previous_env = {name: os.environ.get(name) for name in env_names}
    os.environ[env_names[0]] = raw_prefix
    os.environ[env_names[1]] = small_prefix
    # Keep an app-started periodic worker asleep for the isolated test window;
    # this test validates the TOS lifecycle only and never exercises Ark.
    os.environ[env_names[2]] = "3600"
    os.environ[env_names[3]] = f"acceptance-{nonce}"

    bucket = os.environ["TOS_BUCKET"].strip()
    endpoint = os.environ.get("TOS_ENDPOINT", "tos-cn-beijing.volces.com").removeprefix("https://").removeprefix("http://").rstrip("/")
    region = os.environ.get("TOS_REGION", "cn-beijing").strip()
    keys: list[str] = []
    client = None
    cloud = None
    try:
        cloud = tos.TosClientV2(
            os.environ["TOS_ACCESS_KEY"].strip(), os.environ["TOS_SECRET_KEY"].strip(), endpoint, region,
            max_retry_count=0, request_timeout=15, socket_timeout=15,
        )
        raw = SAMPLE.read_bytes()
        source_digest = hashlib.sha256(raw).hexdigest()
        app = create_app(tmp_path / "cache", tmp_path / "library.sqlite3", ROOT / ".env")
        client = TestClient(app)
        context = app.state.context
        result = context.ingest_knowledge_markdown(
            SAMPLE.name, raw.decode("utf-8-sig"), original_source=(SAMPLE.name, raw),
        )
        document_id, version_id = result["document_id"], result["version_id"]
        record = context.catalog.get(document_id)
        source_key = f"{raw_prefix}/objects/{source_digest}/{SAMPLE.name}"
        small_key = f"{small_prefix}/{document_id}/{quote(version_id, safe='')}.md"

        for key in (source_key, small_key):
            try:
                cloud.head_object(bucket, key)
            except Exception as exc:
                if getattr(exc, "status_code", None) != 404:
                    raise
            else:
                raise AssertionError("Randomized TOS acceptance key already exists")

        version_content = context.catalog.read_version(version_id).encode("utf-8")
        publication_digest = hashlib.sha256(version_content).hexdigest()
        cloud.put_object(
            bucket, source_key, content=raw, content_sha256=source_digest,
            content_type="text/markdown; charset=utf-8",
            meta={"document_id": document_id, "version_id": version_id, "content_sha256": source_digest},
        )
        keys.append(source_key)
        cloud.put_object(
            bucket, small_key, content=version_content, content_sha256=publication_digest,
            content_type="text/markdown; charset=utf-8",
            meta={"document_id": document_id, "version_id": version_id,
                  "source_version_id": version_id, "content_sha256": publication_digest},
        )
        keys.append(small_key)
        context.catalog.update_metadata(document_id, {
            "knowledge_source_filename": SAMPLE.name,
            "knowledge_source_sha256": source_digest,
            "knowledge_raw_tos_status": "uploaded",
            "knowledge_raw_tos_uri": f"tos://{bucket}/{quote(source_key, safe='/')}",
            "knowledge_raw_tos_sha256": source_digest,
            "knowledge_raw_tos_version_id": version_id,
        }, expected_version=record.version, merge=True)
        app.state.docflow.store.upsert_kb_sync_object({
            "document_id": document_id,
            "version_id": version_id,
            "object_key": small_key,
            "content_sha256": publication_digest,
            "remote_document_id": f"acceptance-{nonce}",
            "status": "succeeded",
            "target_json": ArkKnowledgeSyncer.target_json(KnowledgeSyncConfig.from_environment()),
        })

        base = f"/api/library/knowledge_base/{document_id}"
        deleted = client.delete(base, params={"expected_version_id": version_id})
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["tos_originals_deleted"] == 1
        assert deleted.json()["tos_small_bucket_documents_deleted"] == 1
        assert context.catalog.get(document_id).lifecycle == "deleted"
        for key in keys:
            try:
                cloud.head_object(bucket, key)
            except Exception as exc:
                assert getattr(exc, "status_code", None) == 404
            else:
                raise AssertionError(f"Recycle did not remove isolated TOS object: {key}")
        ledger = app.state.docflow.store.get_kb_sync_object_by_key(small_key)
        assert ledger and ledger["withdrawal_json"] and "tos_deleted_at" in ledger["withdrawal_json"]

        restored = client.post(base + "/restore", params={"expected_version_id": version_id})
        assert restored.status_code == 200, restored.text
        assert restored.json()["tos_originals_restored"] == 2
        assert restored.json()["tos_small_bucket_documents_restored"] == 1
        assert context.catalog.get(document_id).lifecycle == "active"
        assert cloud.get_object(bucket, source_key).read() == raw
        assert cloud.get_object(bucket, small_key).read() == version_content
        ledger = app.state.docflow.store.get_kb_sync_object_by_key(small_key)
        assert ledger and not ledger["withdrawal_json"]
        assert restored.json()["published"] is False
    finally:
        if client is not None:
            client.close()
        if cloud is not None:
            for key in keys:
                try:
                    cloud.delete_object(bucket, key)
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 404:
                        raise
            for key in keys:
                try:
                    cloud.head_object(bucket, key)
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 404:
                        raise
                else:
                    raise AssertionError(f"Isolated TOS acceptance object remains after cleanup: {key}")
            cloud.close()
        for name, value in previous_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
