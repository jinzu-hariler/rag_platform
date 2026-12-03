"""Health regression checks using the four real IAB uploads and copied ledgers.

No network or model mocks. The API test uses an isolated database without
starting the application's cloud publishing workers.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time

import pytest

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.document_match import compare_bodies, document_body
from rag_agent.knowledge_health import HEALTH_SCAN_REVISION, needs_health_scan
from rag_agent.llm import OpenAICompatibleClient
from rag_agent.maintenance import MaintenanceStore, _fixed_format_article_metadata
from rag_agent.workflow import process_changed_documents


ROOT = Path(__file__).resolve().parents[2]
BEFORE = ROOT / "output/knowledge-health-fix-2026-12-03/before"
ORIGINAL = "doc_fec6a058ff2c64a8afb4d7326ff0ea37"
RENAMED = "doc_154cf0cec142a0c22af3aa7b9d5e7847"
COPY = "doc_834a0833fe0363b133e4582fae0007da"
AMENDED = "doc_1a249de6be5fa46bb1a93db2bb5cfc13"
TARGETS = {ORIGINAL, RENAMED, COPY, AMENDED}


def backup(source, destination):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(destination)) as copied:
            original.backup(copied)


@pytest.fixture
def ledger(tmp_path):
    if not (BEFORE / "catalog.sqlite3").is_file():
        pytest.skip("Requires the real pre-fix IAB ledger snapshot")
    db = tmp_path / "catalog.sqlite3"
    backup(BEFORE / "catalog.sqlite3", db)
    root = tmp_path / "knowledge"
    catalog = LocalDocumentCatalog(root, db)
    store = MaintenanceStore(db)
    for record in catalog.list():
        if record.doc_id in TARGETS:
            shutil.copy2(ROOT / "knowledge" / record.relative_path, root / record.relative_path)
    # Limit each experiment to the real file family being repaired.
    with catalog._connect() as connection:
        connection.execute(
            "UPDATE documents SET lifecycle = 'missing' WHERE doc_id NOT IN (?, ?, ?, ?)",
            tuple(TARGETS),
        )
    assert {record.doc_id for record in catalog.list(lifecycle="active")} == TARGETS
    return catalog, store


def scan(ledger, *, fast):
    catalog, store = ledger
    return process_changed_documents(
        catalog, store, OpenAICompatibleClient.from_environment(ROOT / ".env"),
        document_ids=TARGETS, fast_markdown=fast, reconcile_relations=False,
        candidate_version_ids={(r.doc_id, f"{r.doc_id}:v{r.version}") for r in catalog.list(lifecycle="active")},
    )


def assert_health(catalog, store):
    records = {doc_id: catalog.get(doc_id) for doc_id in TARGETS}
    assert records[RENAMED].metadata["maintenance_status"] == "duplicate"
    assert records[COPY].metadata["maintenance_status"] == "duplicate"
    assert records[ORIGINAL].metadata["maintenance_status"] == "pending_review"
    assert records[AMENDED].metadata["maintenance_status"] == "pending_review"
    assert all(record.metadata["maintenance_gate"] != "ready" for record in records.values())
    assert all(record.metadata["maintenance_health_revision"] == HEALTH_SCAN_REVISION for record in records.values())
    reviews = store.pending_review_details(limit=100)
    assert len(reviews) == 1
    assert {reviews[0]["new_doc_id"], reviews[0]["old_doc_id"]} == {ORIGINAL, AMENDED}
    for record in records.values():
        assert record.metadata["body_match_evidence"]
    return reviews


def test_real_wrapped_markdown_is_compared_without_changing_originals(ledger):
    catalog, _ = ledger
    record = catalog.get(ORIGINAL)
    raw = catalog.read(record.doc_id)
    parsed = json.loads(raw)
    assert document_body(raw) == parsed["markdown"]
    assert document_body(parsed["markdown"]) == parsed["markdown"]
    assert compare_bodies(raw, parsed["markdown"])["relation"] == "content_duplicate"
    amended = catalog.read(AMENDED)
    match = compare_bodies(raw, amended)
    assert match["relation"] == "similar" and match["numeric_difference"]
    metadata = _fixed_format_article_metadata(raw, record.name, record.relative_path)
    assert metadata["knowledge_summary"] and metadata["knowledge_source_url"]
    assert metadata["knowledge_published_at"] == "2026-09-22"
    assert hashlib.sha256((catalog.root / record.relative_path).read_bytes()).hexdigest() == record.content_hash


@pytest.mark.parametrize("fast", [True, False], ids=["article", "generic-cached"])
def test_preextraction_including_zero_claims_does_not_skip_health(ledger, fast):
    catalog, store = ledger
    before = {r.doc_id: (r.version, r.content_hash, catalog.read(r.doc_id)) for r in catalog.list(lifecycle="active")}
    with store._connect() as connection:
        assert connection.execute(
            "SELECT claim_count FROM claim_extractions WHERE version_id = ?",
            (f"{COPY}:v1",),
        ).fetchone()["claim_count"] == 0
    result = scan(ledger, fast=fast)
    assert not any(item["extraction"].get("error") for item in result["documents"])
    reviews = assert_health(catalog, store)
    again = scan(ledger, fast=fast)
    assert not any(item["extraction"].get("error") for item in again["documents"])
    assert {review["task_id"] for review in assert_health(catalog, store)} == {review["task_id"] for review in reviews}
    assert before == {r.doc_id: (r.version, r.content_hash, catalog.read(r.doc_id)) for r in catalog.list(lifecycle="active")}


def test_incremental_scan_includes_legacy_normal_records(ledger):
    catalog, store = ledger
    result = process_changed_documents(
        catalog, store, OpenAICompatibleClient.from_environment(ROOT / ".env"),
        fast_markdown=True, reconcile_relations=False,
        candidate_version_ids={(r.doc_id, f"{r.doc_id}:v{r.version}") for r in catalog.list(lifecycle="active")},
    )
    assert {item["doc_id"] for item in result["documents"]} == TARGETS
    assert not any(item["extraction"].get("error") for item in result["documents"])
    assert_health(catalog, store)


def test_real_family_against_existing_library(ledger):
    catalog, store = ledger
    with catalog._connect() as connection:
        connection.execute("UPDATE documents SET lifecycle = 'active'")
    result = scan(ledger, fast=True)
    assert not any(item["extraction"].get("error") for item in result["documents"]), result
    assert_health(catalog, store)


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopened"])
def test_old_normal_versions_can_be_rescanned_through_real_api(ledger, tmp_path, reopen):
    from fastapi.testclient import TestClient

    catalog, _ = ledger
    assert all(needs_health_scan(catalog.get(doc_id)) for doc_id in TARGETS)
    media_db = tmp_path / "docflow.sqlite3"
    backup(BEFORE / "docflow-local.sqlite3", media_db)
    values = {
        "DOCFLOW_DATABASE_URL": str(media_db),
        "DOCFLOW_OUTPUT_DIR": str(tmp_path / "output"),
        "RAG_DATABASE_URL": str(catalog.db_path),
        "SCREEN_CATALOG_DB": str(catalog.db_path),
        "RAG_SOURCE_ROOT": str(catalog.root),
    }
    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        from web.screen import create_app

        app = create_app(catalog.root, catalog.db_path, ROOT / ".env")
        client = TestClient(app)
        try:
            response = client.post("/api/documents/scan", json={"document_ids": sorted(TARGETS)})
            assert response.status_code == 200, response.text
            assert response.json()["queued"] == 4
            deadline = time.monotonic() + 120
            while True:
                status = client.get("/api/scan/status").json()
                if not status["running"] or time.monotonic() > deadline:
                    break
                time.sleep(.1)
            assert not status["running"], status
            assert status["status"] == "completed", status
            if reopen:
                client.close()
                app = create_app(catalog.root, catalog.db_path, ROOT / ".env")
                client = TestClient(app)
                assert app.state.context.claim_quality_audit["retracted"] == 0
                assert all(not needs_health_scan(app.state.context.catalog.get(doc_id)) for doc_id in TARGETS)
            assert_health(app.state.context.catalog, app.state.context.store)
            for doc_id in TARGETS:
                response = client.get(f"/api/documents/{doc_id}")
                assert response.status_code == 200
            review_response = client.get("/api/reviews")
            assert review_response.status_code == 200
            reviews = [item for item in review_response.json()["items"] if item.get("new_doc_id") in TARGETS]
            assert len(reviews) == 1, review_response.json()
            listed = client.get("/api/documents?page_size=100&lifecycle=active").json()["items"]
            statuses = {item["doc_id"]: item["metadata"]["maintenance_status"] for item in listed}
            assert statuses[RENAMED] == statuses[COPY] == "duplicate"
            assert statuses[ORIGINAL] == statuses[AMENDED] == "pending_review"
            files = client.get("/api/files?kind=knowledge_base&page_size=100").json()["items"]
            assert {item["document_id"]: item["health"] for item in files} == statuses
        finally:
            client.close()
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
