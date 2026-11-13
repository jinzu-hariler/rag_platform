from __future__ import annotations

from datetime import date
from dataclasses import replace
from pathlib import Path
import shutil

import pytest

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.acceptance import run_acceptance
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore


class FakeAgent:
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        if "趋势是短视频" in chunk:
            market = "美国" if "美国" in chunk else "中国"
            quote = f"{market}市场媒介投放趋势是短视频预算占比上升。"
            return [{
                "subject": f"{market}市场广告主",
                "predicate": "媒介投放趋势",
                "object": "短视频预算占比上升",
                "scope": {"market": market},
                "market": market,
                "valid_from": "2025-01-01",
                "published_at": "2025-01-02",
                "authority_level": "research",
                "confidence": 0.95,
                "quote": quote,
            }]
        if "趋势是搜索" in chunk:
            quote = "中国市场媒介投放趋势是搜索预算占比上升。"
            return [{
                "subject": "中国市场广告主",
                "predicate": "媒介投放趋势",
                "object": "搜索预算占比上升",
                "scope": {"market": "中国"},
                "market": "中国",
                "valid_from": "2025-01-01",
                "published_at": "2025-02-02",
                "authority_level": "media",
                "confidence": 0.94,
                "quote": quote,
            }]
        if "短期活动" in chunk:
            quote = "短期活动规则仅在 2024-01-01 至 2024-01-31 有效。"
            return [{
                "subject": "短期活动",
                "predicate": "规则有效期",
                "object": "活动规则",
                "scope": {},
                "valid_from": "2024-01-01",
                "valid_to": "2024-01-31",
                "published_at": "2024-01-01",
                "authority_level": "official",
                "confidence": 0.98,
                "quote": quote,
            }]
        return []

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{
            "pair_id": pair["pair_id"],
            "relation": "duplicate" if pair["new"]["object"] == pair["existing"]["object"] else "contradicts",
            "confidence": 0.91,
            "reason": "same market, time, and predicate but mutually exclusive trend claims",
        } for pair in pairs]


def _pipeline(root: Path, db_path: Path) -> tuple[LocalDocumentCatalog, MaintenanceStore, MaintenancePipeline]:
    catalog = LocalDocumentCatalog(root, db_path)
    store = MaintenanceStore(catalog.db_path)
    return catalog, store, MaintenancePipeline(catalog, store, FakeAgent())


def test_document_versions_keep_previous_content(tmp_path: Path) -> None:
    catalog, _, _ = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "version one")
    version_one = catalog.current_version_id(record.doc_id)
    assert catalog.read_version(version_one) == "version one"

    updated = catalog.update(record.doc_id, "version two")
    version_two = catalog.current_version_id(record.doc_id)
    assert updated.version == 2
    assert version_two != version_one
    assert catalog.read_version(version_one) == "version one"
    assert catalog.read_version(version_two) == "version two"


def test_updated_document_version_is_compared_with_its_previous_claims(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    text = "中国市场媒介投放趋势是短视频预算占比上升。"
    record = catalog.create("article.md", text)
    pipeline.extract_document(record.doc_id)
    previous_claim, = store.list_claims()

    catalog.update(record.doc_id, text + "\n\n编辑附注。")
    result = pipeline.extract_document(record.doc_id)
    assert result["candidate_pairs"] == 1
    claims = store.list_claims(doc_id=record.doc_id)
    assert len(claims) == 2
    assert {claim.version_id for claim in claims} == {
        f"{record.doc_id}:v1", f"{record.doc_id}:v2"
    }
    assert {claim.lifecycle_status for claim in claims} == {"active", "historical"}
    assert not any(relation["relation_type"] == "duplicate"
                   for relation in store.relations_for(previous_claim.claim_id))


def test_same_document_versions_are_not_labeled_as_duplicate_articles(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    text = "中国市场媒介投放趋势是短视频预算占比上升。"
    record = catalog.create("article.md", text)
    pipeline.extract_document(record.doc_id)
    catalog.update(record.doc_id, text + "\n\n编辑附注。")
    result = pipeline.extract_document(record.doc_id)

    assert result["pending_reviews"] == 0
    assert store.pending_reviews() == []
    assert not any(
        relation["relation_type"] == "duplicate"
        for claim in store.list_claims(doc_id=record.doc_id, limit=100)
        for relation in store.relations_for(claim.claim_id)
    )


def test_duplicate_relation_keeps_evidence_and_enters_review_queue(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    first = catalog.create("a.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(first.doc_id)
    second = catalog.create("c.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    result = pipeline.extract_document(second.doc_id)

    assert result["pending_reviews"] == 1
    task = store.pending_reviews()[0]
    assert task.proposed_relation == "duplicate"
    details = store.pending_review_details()[0]
    assert details["reason"]
    assert details["new_quote"]
    assert details["old_quote"]


def test_nullable_scope_candidate_query_does_not_bind_null_is_null_parameters(tmp_path: Path, monkeypatch) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("a.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(record.doc_id)
    claim = store.list_claims()[0]

    class CaptureConnection:
        def __init__(self) -> None:
            self.sql = ""
            self.parameters = ()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, parameters=()):
            self.sql = sql
            self.parameters = parameters
            return self

        def fetchall(self):
            return []

    capture = CaptureConnection()
    monkeypatch.setattr(store, "_connect", lambda: capture)
    store.comparison_candidates(replace(claim, market=None, platform=None, objective=None))

    assert "? IS NULL" not in capture.sql
    assert all(value is not None for value in capture.parameters)


def test_failed_extraction_does_not_publish_partial_new_version(tmp_path: Path) -> None:
    class FailOnSecondChunk(FakeAgent):
        def __init__(self) -> None:
            self.calls = 0

        def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("simulated model timeout")
            return super().extract_claims(chunk, metadata)

    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    text = "中国市场媒介投放趋势是短视频预算占比上升。"
    record = catalog.create("article.md", text)
    pipeline.extract_document(record.doc_id)
    catalog.update(record.doc_id, text + "\n\n" + ("x" * 4500))
    failing = MaintenancePipeline(catalog, store, FailOnSecondChunk())

    with pytest.raises(RuntimeError, match="simulated model timeout"):
        failing.extract_document(record.doc_id)

    visible = store.rank_claims("媒介投放趋势")
    assert len(visible) == 1
    assert visible[0].claim.version_id == f"{record.doc_id}:v1"
    assert store.has_claims(f"{record.doc_id}:v1")
    assert not store.has_claims(f"{record.doc_id}:v2")


def test_conflict_candidates_require_review_then_become_contested(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    first = catalog.create("a.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    first_run = pipeline.extract_document(first.doc_id)
    assert first_run["created"] == 1
    assert first_run["candidate_pairs"] == 0

    second = catalog.create("b.md", "中国市场媒介投放趋势是搜索预算占比上升。")
    second_run = pipeline.extract_document(second.doc_id)
    assert second_run["created"] == 1
    assert second_run["candidate_pairs"] == 1
    assert second_run["pending_reviews"] == 1

    task, = store.pending_reviews()
    assert task.proposed_relation == "contradicts"
    details, = store.pending_review_details()
    assert details["new_quote"]
    assert details["old_quote"]
    candidate_conflicts = store.rank_claims("媒介投放趋势", intent="conflict")
    assert len(candidate_conflicts) == 2
    assert all(item.pending_review for item in candidate_conflicts)

    store.decide_review(task.task_id, "confirm")
    claims = store.list_claims()
    assert {claim.verification_status for claim in claims} == {"contested"}
    assert len(store.relations_for(claims[0].claim_id)) == 1
    assert store.pending_reviews() == []
    assert len(store.rank_claims("媒介投放趋势", intent="conflict")) == 2


def test_explicit_dated_supersession_updates_lifecycle_and_validity(tmp_path: Path) -> None:
    class SupersessionAgent:
        def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
            if "策略A" in chunk and "策略B" in chunk:
                claim_object = "策略B"
                quote = "自2025-07-01起，中国市场媒介投放趋势从策略A改为策略B，策略A不再适用。"
            else:
                claim_object = "策略A"
                quote = "中国市场媒介投放趋势是策略A。"
            return [{
                "subject": "中国市场广告主",
                "predicate": "媒介投放趋势",
                "object": claim_object,
                "scope": {"market": "中国"},
                "market": "中国",
                "valid_from": "2025-01-01" if claim_object == "策略A" else None,
                "published_at": "2025-01-01" if claim_object == "策略A" else "2025-07-01",
                "authority_level": "official",
                "confidence": 0.98,
                "quote": quote,
            }]

        def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return [{
                "pair_id": pair["pair_id"],
                "relation": "supersedes",
                "confidence": 0.96,
                "reason": "source explicitly states that strategy A no longer applies",
                "explicit_supersession": True,
                "effective_at": "2025-07-01",
            } for pair in pairs]

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    pipeline = MaintenancePipeline(catalog, store, SupersessionAgent())
    old = catalog.create("old.md", "中国市场媒介投放趋势是策略A。")
    pipeline.extract_document(old.doc_id)
    new = catalog.create(
        "new.md", "自2025-07-01起，中国市场媒介投放趋势从策略A改为策略B，策略A不再适用。"
    )
    result = pipeline.extract_document(new.doc_id)

    assert result["pending_reviews"] == 0
    old_claim = next(claim for claim in store.list_claims() if claim.doc_id == old.doc_id)
    new_claim = next(claim for claim in store.list_claims() if claim.doc_id == new.doc_id)
    assert old_claim.lifecycle_status == "superseded"
    assert old_claim.valid_to == "2025-06-30"
    assert new_claim.valid_from == "2025-07-01"
    assert [item.claim.claim_id for item in store.rank_claims(
        "媒介投放趋势", as_of=date(2025, 7, 1), market="中国"
    )] == [new_claim.claim_id]
    assert [item.claim.claim_id for item in store.rank_claims(
        "媒介投放趋势", intent="historical", as_of=date(2025, 6, 30), market="中国"
    )] == [old_claim.claim_id]


def test_current_query_filters_expired_claim_and_scope(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("event.md", "短期活动规则仅在 2024-01-01 至 2024-01-31 有效。")
    pipeline.extract_document(record.doc_id)

    assert store.rank_claims("短期活动规则", as_of=date(2024, 1, 20))
    assert store.rank_claims("短期活动规则", as_of=date(2024, 2, 1)) == []
    assert store.expire_claims(date(2024, 2, 1)) == 1
    assert store.list_claims()[0].lifecycle_status == "historical"
    assert store.rank_claims("短期活动规则", intent="historical", as_of=date(2024, 1, 20))


def test_empty_extraction_is_idempotent(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("no-claims.md", "这是一段没有事实声明的空白说明。")
    first = pipeline.extract_document(record.doc_id)
    second = pipeline.extract_document(record.doc_id)
    assert first["created"] == 1
    assert first["fallback_review"] is True
    assert first["pending_reviews"] == 1
    assert len(store.pending_reviews()) == 1
    assert second["skipped"] is True


def test_manual_review_can_verify_an_extracted_claim(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(record.doc_id)
    claim, = store.list_claims()

    task = store.enqueue_claim_review(claim.claim_id, "acceptance review")
    assert store.pending_review_details()[0]["new_quote"] == claim.quote
    store.decide_review(task.task_id, "verify")
    assert store.list_claims()[0].verification_status == "verified"


def test_deterministic_acceptance_report_covers_end_to_end_lifecycle() -> None:
    root, results = run_acceptance()
    try:
        assert len(results) == 6
        assert all(result.passed for result in results)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_deleted_source_is_not_returned_by_current_query(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(record.doc_id)
    catalog.delete(record.doc_id)
    assert store.list_claims()[0].lifecycle_status == "historical"
    assert store.rank_claims("媒介投放趋势") == []


def test_time_decay_is_soft_and_scope_mismatch_is_excluded(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    old = catalog.create("old.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(old.doc_id)
    newer = catalog.create("new.md", "美国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(newer.doc_id)

    results = store.rank_claims("短视频媒介投放趋势", as_of=date.today(), market="中国")
    assert len(results) == 1
    assert 0 < results[0].decay <= 1
    assert results[0].final_score > 0
    assert store.rank_claims("短视频媒介投放趋势", market="加拿大") == []


def test_standard_filename_date_is_used_only_as_a_decay_anchor(tmp_path: Path) -> None:
    class NoPublishedDateAgent(FakeAgent):
        def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
            claims = super().extract_claims(chunk, metadata)
            for claim in claims:
                claim.pop("published_at", None)
            return claims

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    pipeline = MaintenancePipeline(catalog, store, NoPublishedDateAgent())
    record = catalog.create(
        "trend_22-01-02_123.md", "中国市场媒介投放趋势是短视频预算占比上升。"
    )
    pipeline.extract_document(record.doc_id)
    claim, = store.list_claims()
    assert claim.published_at is None
    assert claim.decay_anchor == "2022-01-02"
    assert claim.decay_anchor_source == "filename_date"
