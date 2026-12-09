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


def test_bad_claim_date_does_not_fail_other_claims_in_single_document_scan(tmp_path: Path) -> None:
    catalog, store, _ = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")

    class Agent:
        def extract_claims(self, chunk: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            return [
                {
                    "subject": "品牌", "predicate": "發布", "object": "活動",
                    "scope": {}, "confidence": 0.9, "quote": "品牌发布广告活动。",
                },
                {
                    "subject": "错误条目", "predicate": "更新", "object": "日期",
                    "scope": {}, "confidence": 0.9, "published_at": "昨天",
                    "quote": "品牌发布广告活动。",
                },
            ] if "品牌发布广告活动。" in chunk else []

        def classify_relations(self, _pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return []

    record = catalog.create("行业新闻_单篇扫描.md", "## 核心摘要\n\n品牌发布广告活动。")
    result = MaintenancePipeline(catalog, store, Agent()).extract_document(record.doc_id)

    assert "error" not in result
    assert result["created"] == 1
    assert store.list_claims(doc_id=record.doc_id)[0].subject == "品牌"


def test_duplicate_extractions_share_one_claim_but_distinct_scope_and_time_do_not(tmp_path: Path) -> None:
    class DuplicateAgent:
        def extract_claims(self, chunk: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            rows = [
                ("美国市场广告主将预算投向短视频。", "美国", "2025-01-01"),
                ("在美国市场，广告主将预算投向短视频。", "美国", "2025-01-01"),
                ("加拿大市场广告主将预算投向短视频。", "加拿大", "2025-01-01"),
                ("美国市场广告主在2026年将预算投向短视频。", "美国", "2026-01-01"),
            ]
            return [{
                "subject": "广告主", "predicate": "媒介预算配置", "object": "短视频",
                "scope": {"market": market}, "market": market,
                "valid_from": valid_from, "confidence": 0.9, "quote": quote,
            } for quote, market, valid_from in rows if quote in chunk]

        def classify_relations(self, _pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return []

    catalog, store, _ = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    content = "\n\n".join((
        "美国市场广告主将预算投向短视频。",
        "在美国市场，广告主将预算投向短视频。",
        "加拿大市场广告主将预算投向短视频。",
        "美国市场广告主在2026年将预算投向短视频。",
    ))
    record = catalog.create("行业新闻_预算配置.md", content)
    result = MaintenancePipeline(catalog, store, DuplicateAgent()).extract_document(record.doc_id)

    claims = store.list_claims(doc_id=record.doc_id, limit=20)
    assert result["created"] == 3
    assert len(claims) == 3
    assert len({claim.claim_id for claim in claims}) == 3
    assert {claim.market for claim in claims} == {"美国", "加拿大"}
    assert {claim.valid_from for claim in claims} == {"2025-01-01", "2026-01-01"}


def test_claim_identity_ignores_quote_and_chunk_but_includes_normalized_scope(tmp_path: Path) -> None:
    catalog, store, _ = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "事实第一句。\n\n事实第二句。")
    version_id = catalog.current_version_id(record.doc_id)
    base = {
        "subject": "品牌A", "predicate": "采用策略", "object": "短视频",
        "scope": {"market": "中国", "channel": ["移动端"]},
        "market": "中国", "confidence": 0.9,
        "valid_from": "2025-01-01", "_source_chunk": "事实第一句。\n\n事实第二句。",
    }
    first = store._insert_claim(
        doc_id=record.doc_id, version_id=version_id, chunk_id="chunk_0001",
        item={**base, "quote": "事实第一句。"}, extracted_at="2026-01-01T00:00:00+00:00",
    )
    same = store._insert_claim(
        doc_id=record.doc_id, version_id=version_id, chunk_id="chunk_0002",
        item={**base, "scope": {"channel": ["移动端"], "market": "中国"}, "quote": "事实第二句。"},
        extracted_at="2026-01-01T00:00:01+00:00",
    )
    distinct = store._insert_claim(
        doc_id=record.doc_id, version_id=version_id, chunk_id="chunk_0002",
        item={**base, "scope": {"market": "中国", "channel": ["桌面端"]}, "quote": "事实第二句。"},
        extracted_at="2026-01-01T00:00:02+00:00",
    )
    distinct_value = store._insert_claim(
        doc_id=record.doc_id, version_id=version_id, chunk_id="chunk_0002",
        item={**base, "object": "1-2", "quote": "事实第二句。"},
        extracted_at="2026-01-01T00:00:03+00:00",
    )

    assert same.claim_id == first.claim_id
    assert distinct.claim_id != first.claim_id
    assert distinct_value.claim_id != first.claim_id
    assert len(store.list_claims(doc_id=record.doc_id, limit=20)) == 3


def test_existing_version_duplicates_are_merged_before_extraction_early_return(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("行业新闻_重复声明.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(record.doc_id)
    primary, = store.list_claims(doc_id=record.doc_id)
    version_id = primary.version_id
    duplicate_id = "claim_legacy_duplicate"
    with store._connect() as connection:
        row = connection.execute(
            "SELECT * FROM claims WHERE claim_id = ?", (primary.claim_id,)
        ).fetchone()
        columns = list(row.keys())
        values = dict(row)
        values.update({
            "claim_id": duplicate_id,
            "source_chunk_id": "legacy_duplicate_chunk",
            "quote": "另一个原文引句也陈述了相同预算趋势。",
            "extracted_at": "2026-01-01T00:00:00+00:00",
        })
        connection.execute(
            f"INSERT INTO claims ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            tuple(values[column] for column in columns),
        )
        for claim_id, overrides in (
            ("claim_legacy_other_scope", {
                "market": "美国", "scope_json": '{"market":"美国"}',
                "quote": "美国市场适用的预算趋势事实。",
            }),
            ("claim_legacy_other_time", {
                "valid_from": "2026-01-01", "quote": "2026年适用的预算趋势事实。",
            }),
        ):
            distinct_values = {**dict(row), "claim_id": claim_id, **overrides}
            connection.execute(
                f"INSERT INTO claims ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                tuple(distinct_values[column] for column in columns),
            )
        connection.execute(
            """INSERT INTO review_tasks
               (task_id, task_type, claim_id, other_claim_id, proposed_relation, effective_at,
                confidence, reason, status, resolution, created_at, resolved_at)
               VALUES (?, 'claim', ?, NULL, NULL, NULL, 0.8, 'legacy task', 'pending', NULL, ?, NULL)""",
            ("review_legacy_duplicate", duplicate_id, "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            """INSERT INTO claim_relations
               (relation_id, source_claim_id, target_claim_id, relation_type, confidence, reason, created_at)
               VALUES (?, ?, ?, 'supports', 0.8, 'legacy self edge', ?)""",
            ("rel_legacy_self", duplicate_id, primary.claim_id, "2026-01-01T00:00:00+00:00"),
        )

    result = pipeline.extract_document(record.doc_id)

    assert result["skipped"] is True
    visible = store.list_claims(doc_id=record.doc_id)
    assert {claim.claim_id for claim in visible} == {
        primary.claim_id, "claim_legacy_other_scope", "claim_legacy_other_time",
    }
    audit = store.list_claims(doc_id=record.doc_id, lifecycle_status="retracted", limit=10)
    merged = next(claim for claim in audit if claim.claim_id == duplicate_id)
    assert "并入" in merged.notes
    assert "另一个原文引句" in next(claim for claim in visible).notes
    tasks = store.pending_reviews()
    assert len(tasks) == 1
    assert tasks[0].claim_id == primary.claim_id
    assert tasks[0].task_id == "review_legacy_duplicate"
    with store._connect() as connection:
        assert connection.execute("SELECT 1 FROM claim_relations").fetchone() is None
        count = connection.execute(
            "SELECT claim_count FROM claim_extractions WHERE version_id = ?", (version_id,)
        ).fetchone()["claim_count"]
    assert count == 3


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


def test_duplicate_relation_is_recorded_without_manual_review(tmp_path: Path) -> None:
    catalog, store, pipeline = _pipeline(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    first = catalog.create("a.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    pipeline.extract_document(first.doc_id)
    second = catalog.create("c.md", "中国市场媒介投放趋势是短视频预算占比上升。")
    result = pipeline.extract_document(second.doc_id)

    assert result["pending_reviews"] == 0
    assert store.pending_reviews() == []
    claims = store.list_claims()
    assert any(
        relation["relation_type"] == "duplicate"
        for claim in claims for relation in store.relations_for(claim.claim_id)
    )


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
    assert first["pending_reviews"] == 0
    assert store.pending_reviews() == []
    assert second["skipped"] is True


def test_conflict_decision_keeps_one_version_and_closes_the_case(tmp_path: Path) -> None:
    class RankingAgent:
        def extract_claims(self, chunk: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            for rank in ("第一", "第二"):
                quote = f"Comscore报告显示Tubi位居{rank}。"
                if quote in chunk:
                    return [{
                        "subject": "Tubi", "predicate": "广告曝光时间份额排名", "object": rank,
                        "scope": {"market": "美国"}, "market": "美国", "confidence": 0.93,
                        "quote": quote,
                    }]
            return []

        def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return [{
                "pair_id": pair["pair_id"], "relation": "contradicts", "confidence": 0.55,
                "reason": "Not enough evidence to know which ranking is correct.",
            } for pair in pairs]

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    pipeline = MaintenancePipeline(catalog, store, RankingAgent())
    record = catalog.create("行业新闻_Comscore.md", "## 核心摘要\n\nComscore报告显示Tubi位居第二。")
    pipeline.extract_document(record.doc_id)
    catalog.update(record.doc_id, "## 核心摘要\n\nComscore报告显示Tubi位居第一。")
    result = pipeline.extract_document(record.doc_id)

    assert result["pending_reviews"] == 1
    task, = store.pending_reviews()
    assert task.reason == "检测到冲突，缺少足够信息确定哪一项正确"
    detail, = store.pending_review_details()
    assert detail["case_type"] == "same_document_versions"
    assert detail["new_version_id"] != detail["old_version_id"]

    decided = store.decide_review(detail["case_id"], "keep_new")
    claims = store.list_claims(doc_id=record.doc_id, limit=20)
    newest = next(claim for claim in claims if claim.version_id.endswith(":v2"))
    previous = next(claim for claim in claims if claim.version_id.endswith(":v1"))
    assert decided.status == "confirmed"
    assert newest.verification_status == "verified"
    assert newest.lifecycle_status == "active"
    assert previous.lifecycle_status == "historical"
    assert store.pending_reviews() == []
    metadata = catalog.get(record.doc_id).metadata
    assert metadata["maintenance_manual_label"] == "manually_handled"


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
    assert store.list_claims() == []
    assert store.list_claims(include_deleted_documents=True)[0].lifecycle_status == "active"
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


def test_knowledge_markdown_persists_claims_and_uses_bm25_before_full_text_review(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    title = "Comscore广告曝光时间份额报告"
    old_text = (
        f"# {title}\n\n## 核心摘要\nTubi 位居第二。\n\n"
        "## 关键要点\n- Comscore统计广告曝光时间份额。\n\n## 行业观察\n" + "旧版背景信息。" * 900
    )
    new_text = old_text.replace("Tubi 位居第二", "Tubi 位居第一").replace("旧版背景信息", "新版背景信息")
    old = catalog.create("old.md", old_text, metadata={
        "knowledge_title": title,
        "maintenance_version": 1,
        "maintenance_gate": "ready",
        "maintenance_needs_scan": False,
    })
    current = catalog.create("new.md", new_text, metadata={
        "knowledge_title": title,
        "maintenance_needs_scan": True,
    })

    class ArticleAgent:
        def extract_claims(self, source: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            rank = "第一" if "Tubi 位居第一" in source else "第二"
            quote = f"Tubi 位居{rank}。"
            return [{
                "subject": "Tubi", "predicate": "排名", "object": rank,
                "quote": quote, "confidence": 0.9,
            }]

        def review_knowledge_article(self, source: str, candidates: list[dict[str, object]]) -> list[dict[str, object]]:
            candidate, = candidates
            assert source.endswith("新版背景信息。" * 900)
            assert str(candidate["text"]).endswith("旧版背景信息。" * 900)
            return [{
                "candidate_id": candidate["candidate_id"], "relation": "contradicts",
                "subject": "Tubi", "predicate": "排名", "new_value": "第一", "old_value": "第二",
                "new_quote": "Tubi 位居第一。", "old_quote": "Tubi 位居第二。",
            }]

    pipeline = MaintenancePipeline(
        catalog, store, ArticleAgent(),
        candidate_version_ids={(old.doc_id, f"{old.doc_id}:v1")},
    )
    result = pipeline.extract_document(current.doc_id, fast_markdown=True)

    assert result["candidate_pairs"] == 1
    assert result["pending_reviews"] == 1
    claims = [claim for claim in store.list_claims(doc_id=current.doc_id) if claim.version_id == f"{current.doc_id}:v1"]
    assert any(claim.subject == "Tubi" and claim.object == "第一" for claim in claims)
    assert store.has_knowledge_fast_match_fields(f"{current.doc_id}:v1")
    matches = store.rank_knowledge_fast_match_fields(
        {"title": title, "summary": "Tubi 位居第一", "key_points": "Comscore统计广告曝光时间份额", "claim_terms": "Tubi 排名 第一"},
        candidate_version_ids={(old.doc_id, f"{old.doc_id}:v1")},
    )
    assert matches[0]["version_id"] == f"{old.doc_id}:v1"


def test_prepare_knowledge_index_is_idempotent(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    source = (
        "# 行业报告\n\n## 核心摘要\nTubi 位居第二。\n\n"
        "## 关键要点\n- Comscore统计广告曝光时间。\n\n## 行业观察\n市场变化持续。"
    )
    record = catalog.create("行业报告.md", source)

    class ArticleAgent:
        calls = 0

        def extract_claims(self, text: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            self.calls += 1
            return [{
                "subject": "Tubi", "predicate": "排名", "object": "第二",
                "quote": "Tubi 位居第二。", "confidence": 0.9,
            }]

    agent = ArticleAgent()
    pipeline = MaintenancePipeline(catalog, store, agent)
    first = pipeline.prepare_knowledge_index(record.doc_id)
    with store._connect() as connection:
        first_updated_at = connection.execute(
            "SELECT updated_at FROM knowledge_fast_match_fields WHERE version_id = ?",
            (first["version_id"],),
        ).fetchone()["updated_at"]
    second = pipeline.prepare_knowledge_index(record.doc_id)
    with store._connect() as connection:
        rows = connection.execute(
            "SELECT COUNT(*) AS count, updated_at FROM knowledge_fast_match_fields WHERE version_id = ?",
            (first["version_id"],),
        ).fetchone()

    assert first["prepared"] is True
    assert second["prepared"] is False
    assert agent.calls == 1
    assert first["claim_count"] == second["claim_count"] == 2
    assert first["coverage_ratio"] == second["coverage_ratio"] == 1.0
    assert rows["count"] == 1
    assert rows["updated_at"] == first_updated_at
    assert store.rank_claims("短视频媒介投放趋势", market="加拿大") == []


def test_knowledge_claim_extraction_splits_long_article_before_model_calls(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    first = "Tubi 位居第二。"
    second = "Comscore 报告发布。"
    source = (
        "# 行业报告\n\n## 核心摘要\n" + first + "\n\n"
        "## 关键要点\n" + ("背景资料。" * 1100) + "\n" + second
        + "\n\n## 行业观察\n市场变化持续。"
    )
    record = catalog.create("长篇行业报告.md", source)

    class ArticleAgent:
        calls: list[str] = []

        def extract_claims(self, text: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            self.calls.append(text)
            if first in text:
                return [{"subject": "Tubi", "predicate": "排名", "object": "第二", "quote": first}]
            if second in text:
                return [{"subject": "Comscore", "predicate": "报告", "object": "发布", "quote": second}]
            return []

    agent = ArticleAgent()
    pipeline = MaintenancePipeline(catalog, store, agent)
    result = pipeline.prepare_knowledge_index(record.doc_id)
    claims = store.list_claims(doc_id=record.doc_id, limit=20)

    assert len(agent.calls) > 1
    assert all(len(chunk) <= 4000 for chunk in agent.calls)
    assert result["claim_count"] == 3
    assert result["coverage_ratio"] == 1.0
    assert {first, second}.issubset({claim.quote for claim in claims})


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


def test_fixed_format_knowledge_metadata_and_claim_kind_are_persisted(tmp_path: Path) -> None:
    class FixedFormatAgent(FakeAgent):
        def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
            quote = "这类创意可能提升户外广告的街头话题性。"
            if quote not in chunk:
                return []
            return [{
                "subject": "跨广告牌创意",
                "predicate": "可能提升",
                "object": "户外广告的街头话题性",
                "scope": {"market": "英国", "description": "行业观察"},
                "market": "英国",
                "published_at": "2026-10-23",
                "source_section": "行业观察",
                "claim_type": "opinion",
                "authority_level": "opinion",
                "confidence": 0.8,
                "quote": quote,
            }]

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    pipeline = MaintenancePipeline(catalog, store, FixedFormatAgent())
    content = """# 行业新闻_某品牌伦敦户外广告_26-10-23
**来源**：行业媒体
**发布日期**：26-10-23
**原文链接**：https://example.test/article

## 核心摘要
某品牌在伦敦推出户外广告活动。

## 关键要点
- 某品牌在伦敦推出户外广告活动。

## 行业观察
这类创意可能提升户外广告的街头话题性。
"""
    record = catalog.create("行业新闻_某品牌伦敦户外广告_26-10-23.md", content)

    pipeline.extract_document(record.doc_id)

    current = catalog.get(record.doc_id)
    assert current.metadata["knowledge_title"] == "行业新闻_某品牌伦敦户外广告_26-10-23"
    assert current.metadata["knowledge_category"] == "行业新闻"
    assert current.metadata["knowledge_source"] == "行业媒体"
    assert current.metadata["knowledge_published_at"] == "2026-10-23"
    assert current.metadata["knowledge_source_url"] == "https://example.test/article"
    claim, = store.list_claims(doc_id=record.doc_id)
    assert claim.source_section == "行业观察"
    assert claim.claim_type == "opinion"
