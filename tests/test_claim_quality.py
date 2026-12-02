from pathlib import Path

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore


class MetadataAgent:
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        return [
            {
                "subject": "原文链接",
                "predicate": "是",
                "object": "https://example.com/article",
                "quote": "原文链接：https://example.com/article",
                "confidence": 0.99,
            },
            {
                "subject": "发布日期",
                "predicate": "为",
                "object": "2025-01-01",
                "quote": "发布日期：2025-01-01",
                "confidence": 0.99,
            },
            {
                "subject": "该广告",
                "predicate": "采用",
                "object": "口号",
                "quote": "该广告采用口号",
                "confidence": 0.99,
            },
        ]

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return []


def test_metadata_and_generic_claims_are_not_persisted(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "claims.sqlite3")
    record = catalog.create(
        "article.md",
        "广告行业的原文链接：https://example.com/article\n该广告采用口号",
    )
    store = MaintenanceStore(catalog.db_path)
    result = MaintenancePipeline(catalog, store, MetadataAgent()).extract_document(record.doc_id)

    assert result["fallback_review"] is True
    claims = store.list_claims(doc_id=record.doc_id)
    assert len(claims) == 1
    assert claims[0].notes.startswith("系统占位审核项：")


def test_quality_audit_reopens_version_after_retracting_dirty_claim(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "claims.sqlite3")
    record = catalog.create("article.md", "广告行业的测量标准是客户端计数。")
    store = MaintenanceStore(catalog.db_path)
    with store._connect() as connection:
        connection.execute(
            """INSERT INTO claims
            (claim_id, doc_id, version_id, source_chunk_id, quote, subject, predicate, object,
             scope_json, authority_level, extraction_confidence, lifecycle_status,
             verification_status, notes, extracted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, '{}', 'unknown', 0.9, 'active', 'unverified', '', ?)""",
            (
                "claim_dirty",
                record.doc_id,
                f"{record.doc_id}:v1",
                "chunk_0001",
                "原文链接：https://example.com/article",
                "原文链接",
                "是",
                "https://example.com/article",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO claim_extractions(version_id, claim_count, extracted_at) VALUES (?, 1, ?)",
            (f"{record.doc_id}:v1", "2026-01-01T00:00:00+00:00"),
        )

    report = store.audit_claim_quality(catalog)

    assert report["retracted"] == 1
    assert report["reprocess_versions"] == [f"{record.doc_id}:v1"]
    assert not store.has_claims(f"{record.doc_id}:v1")


def test_quality_audit_removes_same_version_relations(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "claims.sqlite3")
    record = catalog.create("article.md", "广告行业的测量标准是客户端计数。")
    store = MaintenanceStore(catalog.db_path)
    first = store._insert_claim(
        doc_id=record.doc_id,
        version_id=f"{record.doc_id}:v1",
        chunk_id="chunk_0001",
        item={
            "subject": "MRC",
            "predicate": "规定",
            "object": "客户端计数",
            "quote": "广告行业的测量标准是客户端计数。",
            "_source_chunk": "广告行业的测量标准是客户端计数。",
            "confidence": 0.99,
        },
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    second = store._insert_claim(
        doc_id=record.doc_id,
        version_id=f"{record.doc_id}:v1",
        chunk_id="chunk_0002",
        item={
            "subject": "MRC",
            "predicate": "规定",
            "object": "服务端计数",
            "quote": "广告行业的测量标准是客户端计数。",
            "_source_chunk": "广告行业的测量标准是客户端计数。",
            "confidence": 0.99,
        },
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    store.add_relation(first.claim_id, second.claim_id, "contradicts", 0.9, "同版本片段")
    store._create_review(
        task_type="relation",
        claim_id=first.claim_id,
        other_claim_id=second.claim_id,
        proposed_relation="contradicts",
        effective_at=None,
        confidence=0.9,
        reason="同版本片段",
    )

    report = store.audit_claim_quality(catalog)

    assert report["removed_same_version_reviews"] == 1
    assert report["removed_same_version_relations"] == 1
    assert store.pending_reviews() == []
    assert store.relations_for(first.claim_id) == []


def test_quality_audit_removes_high_confidence_relation_placeholder(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "claims.sqlite3")
    record = catalog.create("article.md", "广告行业的测量标准是客户端计数。")
    store = MaintenanceStore(catalog.db_path)
    claim = store._insert_claim(
        doc_id=record.doc_id,
        version_id=f"{record.doc_id}:v1",
        chunk_id="chunk_0001",
        item={
            "subject": "MRC",
            "predicate": "规定",
            "object": "客户端计数",
            "quote": "广告行业的测量标准是客户端计数。",
            "_source_chunk": "广告行业的测量标准是客户端计数。",
            "confidence": 0.99,
        },
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    store._create_review(
        task_type="claim",
        claim_id=claim.claim_id,
        other_claim_id=None,
        proposed_relation=None,
        effective_at=None,
        confidence=0.99,
        reason="关系分类置信度不足，需要人工确认",
    )

    report = store.audit_claim_quality(catalog)

    assert report["removed_stale_relation_reviews"] == 1
    assert store.pending_reviews() == []


def test_model_confidence_is_capped_without_creating_claim_review(tmp_path: Path) -> None:
    class WeakEvidenceAgent:
        def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
            return [{
                "subject": "完全未出现在引文的主体",
                "predicate": "完全未出现在引文的关系",
                "object": "完全未出现在引文的结论",
                "quote": "广告投放趋势是短视频。",
                "confidence": 0.99,
            }]

        def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return []

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "claims.sqlite3")
    record = catalog.create("广告行业测试.md", "广告投放趋势是短视频。")
    store = MaintenanceStore(catalog.db_path)

    result = MaintenancePipeline(catalog, store, WeakEvidenceAgent()).extract_document(record.doc_id)

    claim, = store.list_claims(doc_id=record.doc_id)
    assert claim.extraction_confidence < 0.65
    assert result["pending_reviews"] == 0
    assert store.pending_reviews() == []
    assert "证据校验支持度" in claim.notes
