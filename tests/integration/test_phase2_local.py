"""Real files and isolated SQLite, without replacing parsers or dependencies."""
import hashlib
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.document_identity import save_upload
from web.docflow_store import DocFlowStore, DocFlowStoreError
from web.screen import create_app
import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "docs/声明台账是什么.md"


def _submit_identity(arguments):
    database, number = arguments
    raw = SOURCE.read_bytes()
    catalog = LocalDocumentCatalog(ROOT / "output/no-input", database)
    saved = save_upload(catalog, f"并发原件-{number}.md", raw.decode("utf-8-sig"),
                        original_source=(f"并发原件-{number}.md", raw))
    return saved["record"].doc_id, bool(saved["reuse"])


def test_real_file_identity_is_unique_across_processes(tmp_path):
    database = str(tmp_path / "platform.sqlite3")
    catalog = LocalDocumentCatalog(tmp_path / "no-input", database)
    with ProcessPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_submit_identity, [(database, number) for number in range(6)]))
    assert len({doc for doc, _ in results}) == 1
    assert sum(not reused for _, reused in results) == 1
    document = catalog.list()[0]
    assert len(catalog.list_versions(document.doc_id)) == 1
    with catalog.database.connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM document_uploads").fetchone()["n"] == 6
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def _wait(client, accepted):
    assert accepted.status_code == 202, accepted.text
    job = accepted.json()
    deadline = time.monotonic() + 20
    while job["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(.05)
        job = client.get(f"/api/docflow/jobs/{job['job_id']}").json()
    return job


def test_failed_real_upload_can_be_found_and_retried_after_restart(tmp_path, monkeypatch):
    for key in ("OPENAI_API_KEY", "TOS_ACCESS_KEY", "TOS_SECRET_KEY", "VIKING_API_KEY"):
        monkeypatch.setenv(key, "")
    database = tmp_path / "platform.sqlite3"
    app = create_app(tmp_path / "no-input", database, tmp_path / "missing.env")
    client = TestClient(app)
    raw = SOURCE.read_bytes()
    job = _wait(client, client.post("/api/docflow/jobs/async", data={"target": "knowledge_base"},
                files={"file": (SOURCE.name, raw, "text/markdown")}))
    assert job["status"] == "failed" and job["error"]
    source = app.state.context.catalog.assets.read(job["source_asset"])
    assert source == raw
    assert hashlib.sha256(source).hexdigest() == hashlib.sha256(raw).hexdigest()
    assert len(app.state.context.catalog.list()) == 1
    restarted = create_app(tmp_path / "no-input", database, tmp_path / "missing.env")
    second_client = TestClient(restarted)
    assert second_client.get("/api/docflow/jobs").json()["items"][0]["job_id"] == job["job_id"]
    retried = _wait(second_client, second_client.post(f"/api/docflow/jobs/{job['job_id']}/retry"))
    assert retried["status"] == "failed"  # Real missing model credential remains unavailable.
    assert len(restarted.state.context.catalog.list()) == 1
    document = restarted.state.context.catalog.list()[0]
    assert document.version == 1 and document.metadata["maintenance_gate"] == "blocked"
    assert restarted.state.context.scan_state()["run_id"] is None
    app.state.docflow_upload_executor.shutdown()
    restarted.state.docflow_upload_executor.shutdown()


def test_real_withdrawal_ledger_preserves_target_and_tombstone(tmp_path):
    database = str(tmp_path / "platform.sqlite3")
    raw = SOURCE.read_bytes()
    store = DocFlowStore(database)
    target = json.dumps({"bucket": "isolated", "resource_id": "test-only"}, sort_keys=True)
    store.upsert_kb_sync_object({"document_id": "sample", "version_id": "sample:v1",
        "object_key": "isolated/sample/v1.md", "content_sha256": hashlib.sha256(raw).hexdigest(),
        "remote_document_id": "rag_agent_sample", "status": "succeeded", "target_json": target})
    store.assets.put(raw)
    with pytest.raises(DocFlowStoreError):
        store.mark_kb_sync_object_pending_delete("isolated/sample/v1.md", target_json="wrong-target")
    first = store.mark_kb_sync_object_pending_delete("isolated/sample/v1.md", target_json=target)
    assert store.mark_kb_sync_object_pending_delete("isolated/sample/v1.md", target_json=target)["withdrawal_json"] == first["withdrawal_json"]
    store.resolve_kb_sync_object_delete("isolated/sample/v1.md", deleted=True)
    store.record_kb_withdrawal_attempt("isolated/sample/v1.md", error="remote unavailable")
    recovered = DocFlowStore(database).get_kb_sync_object_by_key("isolated/sample/v1.md")
    withdrawal = json.loads(recovered["withdrawal_json"])
    assert withdrawal["target_json"] == target and withdrawal["attempts"] == 1
    assert withdrawal["tos_deleted_at"] and withdrawal["last_error"] == "remote unavailable"


def test_real_completed_withdrawal_can_be_cleared_before_target_republish(tmp_path):
    database = str(tmp_path / "platform.sqlite3")
    store = DocFlowStore(database)
    target = json.dumps({"bucket": "old-bucket", "resource_id": "retired-target"}, sort_keys=True)
    object_key = "old-prefix/sample/v1.md"
    store.upsert_kb_sync_object({
        "document_id": "sample", "version_id": "sample:v1", "object_key": object_key,
        "content_sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
        "remote_document_id": "remote-sample", "status": "succeeded", "target_json": target,
    })
    store.mark_kb_sync_object_pending_delete(object_key, target_json=target)
    store.resolve_kb_sync_object_delete(object_key, deleted=True)
    store.upsert_kb_sync_object({
        "document_id": "sample", "version_id": "sample:v1", "object_key": object_key,
        "content_sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
        "remote_document_id": "remote-sample", "status": "deleted", "target_json": target,
    })
    store.record_kb_withdrawal_attempt(object_key, completed=True)

    assert store.clear_completed_kb_withdrawal(object_key) is True
    row = DocFlowStore(database).get_kb_sync_object_by_key(object_key)
    assert row["status"] == "deleted"
    assert row["withdrawal_json"] is None


def test_separate_frontend_origin_is_exactly_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREEN_ALLOWED_ORIGINS", "http://127.0.0.1:5175")
    app = create_app(tmp_path / "no-input", tmp_path / "platform.sqlite3", tmp_path / "missing.env")
    client = TestClient(app)
    for origin, expected in (("http://127.0.0.1:5175", 200), ("https://untrusted.invalid", 403)):
        response = client.get("/api/claims", headers={"Origin": origin, "Sec-Fetch-Site": "cross-site"})
        assert response.status_code == expected
    preflight = client.options("/api/docflow/jobs/async", headers={"Origin": "http://127.0.0.1:5175",
        "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "Content-Type"})
    assert preflight.headers["access-control-allow-origin"] == "http://127.0.0.1:5175"
    app.state.docflow_upload_executor.shutdown()
