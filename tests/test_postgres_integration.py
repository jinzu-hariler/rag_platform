from __future__ import annotations

import os

import pytest

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.database import Database
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore


class SampleAgent:
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        if "集成测试" not in chunk:
            return []
        quote = chunk.strip()
        return [{
            "subject": "集成测试",
            "predicate": "媒介投放策略",
            "object": "短视频",
            "scope": {},
            "market": "测试市场",
            "confidence": 0.99,
            "authority_level": "primary",
            "quote": quote,
        }]

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return []


@pytest.mark.skipif(not os.environ.get("RAG_TEST_DATABASE_URL"), reason="PostgreSQL test URL not configured")
def test_postgres_document_versions_and_claim_ledger(tmp_path) -> None:
    database = Database(os.environ["RAG_TEST_DATABASE_URL"])
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", database.location)
    record = catalog.create("integration-test.md", "集成测试的媒介投放策略是短视频。")
    store = MaintenanceStore(database)

    try:
        pipeline = MaintenancePipeline(catalog, store, SampleAgent())
        first_result = pipeline.extract_document(record.doc_id)
        assert first_result["created"] == 1
        claim, = store.list_claims(doc_id=record.doc_id)
        assert claim.extraction_complete is True
        assert store.rank_claims("媒介投放策略", market="测试市场")[0].claim.claim_id == claim.claim_id

        catalog.update(record.doc_id, "更新后的集成测试媒介投放策略是短视频。")
        updated_result = pipeline.extract_document(record.doc_id)
        assert updated_result["created"] == 1
        claims = store.list_claims(doc_id=record.doc_id)
        assert {item.lifecycle_status for item in claims} == {"active", "historical"}
    finally:
        with database.connect() as connection:
            connection.execute(
                "DELETE FROM review_tasks WHERE claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?)",
                (record.doc_id,),
            )
            connection.execute(
                "DELETE FROM claim_relations WHERE source_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?) OR target_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ?)",
                (record.doc_id, record.doc_id),
            )
            connection.execute("DELETE FROM claim_extractions WHERE version_id IN (SELECT version_id FROM document_versions WHERE doc_id = ?)", (record.doc_id,))
            connection.execute("DELETE FROM claims WHERE doc_id = ?", (record.doc_id,))
            connection.execute("DELETE FROM document_versions WHERE doc_id = ?", (record.doc_id,))
            connection.execute("DELETE FROM documents WHERE doc_id = ?", (record.doc_id,))
