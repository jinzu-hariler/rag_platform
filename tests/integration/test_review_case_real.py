"""Approve the real IAB conflict against isolated copies of both ledgers."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3

from fastapi.testclient import TestClient
import pytest

from rag_agent.catalog import LocalDocumentCatalog


ROOT = Path(__file__).resolve().parents[2]
BEFORE = ROOT / "output/review-case-fix-2026-12-03/before"
CASE_ID = "case_39947d045d91fad38dd1ea90"
AMENDED = "doc_1a249de6be5fa46bb1a93db2bb5cfc13"
ORIGINAL = "doc_fec6a058ff2c64a8afb4d7326ff0ea37"


def backup(source, destination):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(destination)) as copied:
            original.backup(copied)


@pytest.fixture
def approval_app(tmp_path):
    if not (BEFORE / "catalog.sqlite3").is_file():
        pytest.skip("Requires the real IAB approval ledger snapshot")
    catalog_db = tmp_path / "catalog.sqlite3"
    media_db = tmp_path / "docflow.sqlite3"
    backup(BEFORE / "catalog.sqlite3", catalog_db)
    backup(BEFORE / "docflow-local.sqlite3", media_db)
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", catalog_db)
    for record in catalog.list():
        source = ROOT / "knowledge" / record.relative_path
        if source.is_file():
            target = catalog.root / record.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    values = {
        "DOCFLOW_DATABASE_URL": str(media_db),
        "DOCFLOW_OUTPUT_DIR": str(tmp_path / "output"),
        "RAG_DATABASE_URL": str(catalog_db),
        "SCREEN_CATALOG_DB": str(catalog_db),
        "RAG_SOURCE_ROOT": str(catalog.root),
        "SCREEN_REDIS_URL": "",
    }
    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        from web.screen import create_app

        # No lifespan: approvals use real stores without cloud publishing workers.
        yield create_app(catalog.root, catalog_db, tmp_path / "missing.env")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def case_details(client):
    details = [item for item in client.get("/api/reviews").json()["items"] if item["case_id"] == CASE_ID]
    assert len(details) == 2
    assert {item["new_doc_id"] for item in details} == {AMENDED}
    assert {item["old_doc_id"] for item in details} == {ORIGINAL}
    return details


@pytest.mark.parametrize("decision", ["keep_new", "keep_existing", "keep_both"])
@pytest.mark.parametrize("identifier", ["case", "task"])
def test_real_case_decisions_resolve_all_evidence_and_survive_restart(approval_app, decision, identifier):
    app = approval_app
    context = app.state.context
    catalog = context.catalog
    before = {r.doc_id: (r.version, r.content_hash) for r in catalog.list()}
    with catalog._connect() as connection:
        version_count = connection.execute("SELECT COUNT(*) FROM document_versions").fetchone()[0]
    client = TestClient(app)
    try:
        details = case_details(client)
        target = CASE_ID if identifier == "case" else details[0]["task_id"]
        response = client.post(f"/api/reviews/{target}/decision", json={"decision": decision})
        assert response.status_code == 200, response.text
        assert not any(item["case_id"] == CASE_ID for item in client.get("/api/reviews").json()["items"])
        expected_status = "dismissed" if decision == "keep_both" else "confirmed"
        assert all(context.store.get_review(item["task_id"]).status == expected_status for item in details)
        if decision == "keep_both":
            assert catalog.get(AMENDED).lifecycle == catalog.get(ORIGINAL).lifecycle == "active"
        else:
            winner, loser = (AMENDED, ORIGINAL) if decision == "keep_new" else (ORIGINAL, AMENDED)
            assert catalog.get(winner).lifecycle == "active"
            assert catalog.get(winner).metadata["maintenance_status"] == "normal"
            assert catalog.get(winner).metadata["pending_review_count"] == 0
            assert catalog.get(loser).lifecycle == "deleted"
            loser_objects = [item for item in app.state.docflow.store.list_kb_sync_objects(limit=100)
                             if item["document_id"] == loser]
            assert loser_objects and all(item["status"] == "pending_delete" for item in loser_objects)
        repeated = client.post(f"/api/reviews/{target}/decision", json={"decision": decision})
        assert repeated.status_code == 409, repeated.text
        assert "review case not found" not in repeated.text
    finally:
        client.close()

    from web.screen import create_app

    reopened = create_app(catalog.root, catalog.db_path, catalog.root / "missing.env")
    client = TestClient(reopened)
    try:
        assert not any(item["case_id"] == CASE_ID for item in client.get("/api/reviews").json()["items"])
        assert all(reopened.state.context.store.get_review(item["task_id"]).status == expected_status for item in details)
        for doc_id, identity in before.items():
            record = reopened.state.context.catalog.get(doc_id)
            assert (record.version, record.content_hash) == identity
            assert hashlib.sha256((catalog.root / record.relative_path).read_bytes()).hexdigest() == identity[1]
        with catalog._connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM document_versions").fetchone()[0] == version_count
    finally:
        client.close()


@pytest.mark.parametrize("phase", ["running", "finalizing"])
@pytest.mark.parametrize("decision", ["keep_new", "keep_existing", "keep_both"])
def test_real_case_waits_for_persisted_scan_then_can_be_approved(approval_app, phase, decision):
    context = approval_app.state.context
    client = TestClient(approval_app)
    try:
        details = case_details(client)
        # Reconstruct the persisted scan state in the user's 99% screenshot.
        run_id = context._create_scan_run(6, "full_scan")
        context._update_scan_run(run_id, status=phase, completed=6)
        record = context.catalog.get(AMENDED)
        context.catalog.update_metadata(AMENDED, {**record.metadata, "maintenance_run_id": run_id})
        assert client.get("/api/reviews").json()["items"] == []
        response = client.post(f"/api/reviews/{CASE_ID}/decision", json={"decision": decision})
        assert response.status_code == 409, response.text
        assert "扫描" in response.json()["detail"]
        assert all(context.store.get_review(item["task_id"]).status == "pending" for item in details)
        assert context.catalog.get(ORIGINAL).lifecycle == context.catalog.get(AMENDED).lifecycle == "active"
        context._update_scan_run(run_id, status="completed", completed=6)
        case_details(client)
        response = client.post(f"/api/reviews/{CASE_ID}/decision", json={"decision": decision})
        assert response.status_code == 200, response.text
    finally:
        client.close()


def test_stale_case_returns_refresh_message_without_changing_documents(approval_app):
    context = approval_app.state.context
    client = TestClient(approval_app)
    try:
        details = case_details(client)
        record = context.catalog.get(AMENDED)
        context.catalog.update_metadata(AMENDED, {**record.metadata, "maintenance_needs_scan": True})
        response = client.post(f"/api/reviews/{CASE_ID}/decision", json={"decision": "keep_new"})
        assert response.status_code == 409, response.text
        assert "刷新" in response.json()["detail"]
        assert all(context.store.get_review(item["task_id"]).status == "pending" for item in details)
        assert context.catalog.get(ORIGINAL).lifecycle == context.catalog.get(AMENDED).lifecycle == "active"
    finally:
        client.close()
