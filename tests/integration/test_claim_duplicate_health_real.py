"""Real stored articles and model-produced relations, copied into isolated SQLite.

The source is read-only. No cloud clients or extraction services are substituted.
"""
import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.maintenance import MaintenanceStore
from rag_agent.workflow import repair_claim_duplicate_labels
from web.docflow_store import DocFlowStore
from web.knowledge_sync import ArkKnowledgeSyncer
from web.screen import create_app


@pytest.fixture
def stored_articles(tmp_path):
    source = Path(os.environ.get("LOCALAPPDATA", "")) / "DocFlow/platform.sqlite3"
    if not source.is_file():
        pytest.skip("Requires the user's stored China Ping An articles and real extracted relations")
    database = tmp_path / "platform.sqlite3"
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(database) as copied:
            original.backup(copied)
    catalog = LocalDocumentCatalog(tmp_path / "no-input", database)
    store = MaintenanceStore(catalog.database)
    articles = [record for record in catalog.list(lifecycle="active")
                if "中国平安中秋" in record.name]
    if len(articles) != 2:
        pytest.skip("Requires the two user-supplied active articles")
    duplicate_claims = [claim for article in articles
                        for claim in store.list_claims(doc_id=article.doc_id)
                        if claim.version_id == f"{article.doc_id}:v{article.version}"
                        and any(relation["relation_type"] == "duplicate"
                                for relation in store.relations_for(claim.claim_id))]
    if not duplicate_claims:
        pytest.skip("Requires actual model-produced shared-fact relations")
    target = catalog.get(duplicate_claims[0].doc_id)
    # Reproduce the legacy cached state even after the live database is repaired.
    catalog.update_metadata(target.doc_id, {
        "maintenance_status": "duplicate", "maintenance_labels": ["duplicate"],
        "maintenance_gate": "blocked", "maintenance_version": target.version,
        "article_duplicate_version": None,
    }, merge=True)
    return catalog, store, articles, target, database


def preserved_rows(catalog):
    with catalog.database.connect() as connection:
        return {
            table: [dict(row) for row in connection.execute(query)]
            for table, query in {
                "document_versions": "SELECT version_id, doc_id, version, content_hash, content FROM document_versions ORDER BY version_id",
                "document_uploads": "SELECT upload_id, doc_id, version_id, filename, source_sha256, disposition FROM document_uploads ORDER BY upload_id",
                "claims": "SELECT claim_id, doc_id, version_id, quote, subject, predicate, object, lifecycle_status FROM claims ORDER BY claim_id",
                "claim_relations": "SELECT relation_id, source_claim_id, target_claim_id, relation_type, confidence, reason FROM claim_relations ORDER BY relation_id",
                "review_tasks": "SELECT task_id, claim_id, other_claim_id, proposed_relation, status, resolution FROM review_tasks ORDER BY task_id",
            }.items()
        }


def test_real_claim_duplicate_repair_preserves_evidence_and_restores_publish_eligibility(stored_articles):
    catalog, store, articles, target, database = stored_articles
    before = preserved_rows(catalog)
    syncer = ArkKnowledgeSyncer(DocFlowStore(str(database)), catalog)
    assert target.doc_id not in {item["document_id"] for item in syncer._eligible_documents()}

    assert target.doc_id in repair_claim_duplicate_labels(catalog, store)
    for article in articles:
        repaired = catalog.get(article.doc_id)
        assert repaired.metadata["maintenance_labels"] == ["normal"]
        assert repaired.metadata["maintenance_gate"] == "ready"
    assert target.doc_id in {item["document_id"] for item in syncer._eligible_documents()}
    assert preserved_rows(catalog) == before
    assert repair_claim_duplicate_labels(catalog, store) == []


@pytest.mark.parametrize("guard", ["article_duplicate", "scan_error", "unscanned", "manual_duplicate"])
def test_real_claim_duplicate_repair_keeps_existing_guards(stored_articles, guard):
    catalog, store, _, target, _ = stored_articles
    metadata = {
        "article_duplicate": {"article_duplicate_version": target.version},
        "scan_error": {"maintenance_error": "原扫描失败，需重新检查"},
        "unscanned": {"maintenance_needs_scan": True},
        "manual_duplicate": {"maintenance_manual_label": "duplicate",
                             "maintenance_manual_label_version": target.version},
    }[guard]
    catalog.update_metadata(target.doc_id, metadata, merge=True)
    assert target.doc_id not in repair_claim_duplicate_labels(catalog, store)
    assert catalog.get(target.doc_id).metadata["maintenance_gate"] == "blocked"


def test_real_startup_repair_is_visible_in_file_api_and_original_download(stored_articles, tmp_path):
    catalog, _, articles, target, database = stored_articles
    expected_originals = {
        article.doc_id: catalog.assets.read(article.metadata["knowledge_source_sha256"])
        for article in articles
    }
    app = create_app(tmp_path / "no-input", database, tmp_path / "missing.env")
    try:
        client = TestClient(app)
        assert target.doc_id in app.state.context.repaired_claim_duplicate_documents
        response = client.get("/api/files", params={"kind": "knowledge_base", "search": "中国平安中秋"})
        assert response.status_code == 200, response.text
        rows = response.json()["items"]
        assert len(rows) == 2
        assert all(row["health"] == "normal" for row in rows)
        for article in articles:
            original = client.get(f"/api/library/knowledge_base/{article.doc_id}/{article.doc_id}:v{article.version}/original")
            assert original.status_code == 200, original.text
            assert original.content == expected_originals[article.doc_id]
    finally:
        app.state.docflow_upload_executor.shutdown()
