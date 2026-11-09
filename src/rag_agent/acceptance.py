from __future__ import annotations

import tempfile
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .catalog import LocalDocumentCatalog
from .maintenance import MaintenancePipeline, MaintenanceStore


class AcceptanceAgent:
    """Deterministic agent used to verify maintenance rules without an LLM call."""

    def __init__(self, run_id: str) -> None:
        self.strategy_predicate = f"投放策略验收策略{run_id}"
        self.trend_predicate = f"媒介投放趋势验收趋势{run_id}"
        self.event_predicate = f"活动规则验收事件{run_id}"
        self.deleted_predicate = f"生命周期验收删除{run_id}"

    def extract_claims(self, chunk: str, metadata: dict[str, Any]) -> list[dict[str, Any]]:
        text = chunk.strip()
        if "策略A" in text and "策略B" not in text:
            return [self._claim(
                text, "中国市场广告主", self.strategy_predicate, "策略A", "中国",
                valid_from="2025-01-01", published_at="2025-01-01",
            )]
        if "策略B" in text:
            return [self._claim(
                text, "中国市场广告主", self.strategy_predicate, "策略B", "中国",
                published_at="2025-07-01",
            )]
        if "中国市场" in text and "短视频" in text:
            return [self._claim(text, "中国市场广告主", self.trend_predicate, "短视频", "中国")]
        if "中国市场" in text and "搜索" in text:
            return [self._claim(text, "中国市场广告主", self.trend_predicate, "搜索", "中国")]
        if "美国市场" in text and "短视频" in text:
            return [self._claim(text, "美国市场广告主", self.trend_predicate, "短视频", "美国")]
        if "短期活动规则" in text:
            return [self._claim(
                text, "短期活动", self.event_predicate, "活动规则", None,
                valid_from="2024-01-01", valid_to="2024-01-31",
            )]
        if "待删除文档" in text:
            return [self._claim(text, "待删除文档", self.deleted_predicate, "存在", None)]
        return []

    def classify_relations(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for pair in pairs:
            new = pair["new"]
            old = pair["existing"]
            if new["predicate"] != old["predicate"]:
                results.append({"pair_id": pair["pair_id"], "relation": "none", "confidence": 0.99})
            elif new["object"] == "策略B" and old["object"] == "策略A":
                results.append({
                    "pair_id": pair["pair_id"],
                    "relation": "supersedes",
                    "confidence": 0.99,
                    "reason": "新文档明确把策略A替换为策略B",
                    "explicit_supersession": True,
                    "effective_at": "2025-07-01",
                })
            elif new.get("market") == old.get("market") == "中国" and new["object"] != old["object"]:
                results.append({
                    "pair_id": pair["pair_id"],
                    "relation": "contradicts",
                    "confidence": 0.95,
                    "reason": "同一市场和主题的互斥结论",
                })
            elif new["object"] == old["object"] and new.get("market") == old.get("market"):
                results.append({
                    "pair_id": pair["pair_id"],
                    "relation": "duplicate",
                    "confidence": 0.95,
                    "reason": "同一范围的重复表达",
                })
            else:
                results.append({"pair_id": pair["pair_id"], "relation": "none", "confidence": 0.99})
        return results

    @staticmethod
    def _claim(
        quote: str,
        subject: str,
        predicate: str,
        object_: str,
        market: str | None,
        *,
        valid_from: str | None = None,
        valid_to: str | None = None,
        published_at: str | None = None,
    ) -> dict[str, Any]:
        return {
            "subject": subject,
            "predicate": predicate,
            "object": object_,
            "scope": {"market": market} if market else {},
            "market": market,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "published_at": published_at,
            "authority_level": "official",
            "confidence": 0.99,
            "quote": quote,
        }


@dataclass(frozen=True)
class AcceptanceResult:
    name: str
    passed: bool
    evidence: str


def run_acceptance(database_location: str | Path | None = None) -> tuple[Path, list[AcceptanceResult]]:
    """Run deterministic black-box scenarios and return the fixture root and report."""

    root = Path(tempfile.mkdtemp(prefix="rag-agent-acceptance-"))
    location: str | Path = database_location or root / "acceptance.sqlite3"
    catalog = LocalDocumentCatalog(root, location)
    store = MaintenanceStore(catalog.database)
    run_id = uuid.uuid4().hex[:10]
    agent = AcceptanceAgent(run_id)
    pipeline = MaintenancePipeline(catalog, store, agent)
    results: list[AcceptanceResult] = []
    fixture_doc_ids: list[str] = []

    def cleanup_external_fixture() -> None:
        if database_location is None or not fixture_doc_ids:
            return
        with catalog._connect() as connection:
            placeholders = ", ".join("?" for _ in fixture_doc_ids)
            connection.execute(
                f"DELETE FROM review_tasks WHERE claim_id IN (SELECT claim_id FROM claims WHERE doc_id IN ({placeholders}))",
                fixture_doc_ids,
            )
            connection.execute(
                f"DELETE FROM claim_relations WHERE source_claim_id IN (SELECT claim_id FROM claims WHERE doc_id IN ({placeholders})) "
                f"OR target_claim_id IN (SELECT claim_id FROM claims WHERE doc_id IN ({placeholders}))",
                [*fixture_doc_ids, *fixture_doc_ids],
            )
            connection.execute(
                f"DELETE FROM claim_extractions WHERE version_id IN (SELECT version_id FROM document_versions WHERE doc_id IN ({placeholders}))",
                fixture_doc_ids,
            )
            connection.execute(
                f"DELETE FROM claims WHERE doc_id IN ({placeholders})", fixture_doc_ids
            )
            connection.execute(
                f"DELETE FROM document_versions WHERE doc_id IN ({placeholders})", fixture_doc_ids
            )
            connection.execute(
                f"DELETE FROM documents WHERE doc_id IN ({placeholders})", fixture_doc_ids
            )

    def ranked_for(query: str, predicate: str, **kwargs: Any) -> list[Any]:
        return [
            item for item in store.rank_claims(query, limit=100, **kwargs)
            if item.claim.predicate == predicate
        ]

    def check(name: str, condition: bool, evidence: str) -> None:
        results.append(AcceptanceResult(name, condition, evidence))
        if not condition:
            cleanup_external_fixture()
            raise AssertionError(f"{name}: {evidence}")

    article = catalog.create(f"{run_id}_01_article.md", "中国市场媒介投放趋势是策略A。")
    fixture_doc_ids.append(article.doc_id)
    pipeline.extract_document(article.doc_id)
    catalog.update(
        article.doc_id,
        "自2025-07-01起，中国市场媒介投放趋势从策略A改为策略B，策略A不再适用。",
    )
    pipeline.extract_document(article.doc_id)
    article_claims = store.list_claims(doc_id=article.doc_id)
    current = ranked_for("投放策略", agent.strategy_predicate, as_of=date(2025, 7, 1), market="中国")
    historical = ranked_for(
        "投放策略", agent.strategy_predicate, intent="historical", as_of=date(2025, 6, 30), market="中国"
    )
    old_claim = next(claim for claim in article_claims if claim.object == "策略A")
    new_claim = next(claim for claim in article_claims if claim.object == "策略B")
    check(
        "新旧版本取舍",
        old_claim.lifecycle_status == "superseded"
        and old_claim.valid_to == "2025-06-30"
        and new_claim.lifecycle_status == "active"
        and current[0].claim.claim_id == new_claim.claim_id
        and historical[0].claim.claim_id == old_claim.claim_id,
        f"current={current[0].claim.object if current else None}, "
        f"historical={historical[0].claim.object if historical else None}, "
        f"old_status={old_claim.lifecycle_status}, old_valid_to={old_claim.valid_to}",
    )

    cn_a = catalog.create(f"{run_id}_02_cn_a.md", "中国市场媒介投放趋势是短视频。")
    fixture_doc_ids.append(cn_a.doc_id)
    pipeline.extract_document(cn_a.doc_id)
    cn_b = catalog.create(f"{run_id}_03_cn_b.md", "中国市场媒介投放趋势是搜索。")
    fixture_doc_ids.append(cn_b.doc_id)
    pipeline.extract_document(cn_b.doc_id)
    fixture_claim_ids = {
        claim.claim_id
        for doc_id in (article.doc_id, cn_a.doc_id, cn_b.doc_id)
        for claim in store.list_claims(doc_id=doc_id)
    }
    pending = [task for task in store.pending_reviews() if task.claim_id in fixture_claim_ids]
    check("冲突进入审核", len(pending) == 1 and pending[0].proposed_relation == "contradicts",
          f"pending={len(pending)}, relation={pending[0].proposed_relation if pending else None}")
    store.decide_review(pending[0].task_id, "confirm")
    conflict_claims = ranked_for(
        "媒介投放趋势", agent.trend_predicate, intent="conflict", market="中国"
    )
    check("确认冲突保留双方", len(conflict_claims) == 2
          and all(item.claim.verification_status == "contested" for item in conflict_claims),
          f"objects={[item.claim.object for item in conflict_claims]}, "
          f"statuses={[item.claim.verification_status for item in conflict_claims]}")

    us = catalog.create(f"{run_id}_04_us.md", "美国市场媒介投放趋势是短视频。")
    fixture_doc_ids.append(us.doc_id)
    pipeline.extract_document(us.doc_id)
    us_claim = store.list_claims(doc_id=us.doc_id)[0]
    scoped = ranked_for("媒介投放趋势", agent.trend_predicate, market="美国")
    check("不同范围不误判冲突", us_claim.verification_status == "unverified"
          and len(scoped) == 1 and scoped[0].claim.market == "美国",
          f"market={scoped[0].claim.market if scoped else None}, "
          f"pending_reviews={len([task for task in store.pending_reviews() if task.claim_id in fixture_claim_ids])}")

    event = catalog.create(f"{run_id}_05_event.md", "短期活动规则仅在 2024-01-01 至 2024-01-31 有效。")
    fixture_doc_ids.append(event.doc_id)
    pipeline.extract_document(event.doc_id)
    before = ranked_for("活动规则", agent.event_predicate, as_of=date(2024, 1, 15))
    after = ranked_for("活动规则", agent.event_predicate, as_of=date(2024, 2, 1))
    expired = store.expire_claims(date(2024, 2, 1))
    event_claim = store.list_claims(doc_id=event.doc_id)[0]
    check("有效期和自动过期", len(before) == 1 and not after
          and event_claim.lifecycle_status == "historical" and expired >= 1,
          f"before={len(before)}, after={len(after)}, event_status={event_claim.lifecycle_status}, expired={expired}")

    deleted = catalog.create(f"{run_id}_06_deleted.md", "待删除文档仍然存在。")
    fixture_doc_ids.append(deleted.doc_id)
    pipeline.extract_document(deleted.doc_id)
    catalog.delete(deleted.doc_id)
    check("删除后不参与当前检索", not ranked_for("待删除文档", agent.deleted_predicate),
          f"current_hits={len(ranked_for('待删除文档', agent.deleted_predicate))}")

    cleanup_external_fixture()
    return root, results


def format_report(root: Path, results: list[AcceptanceResult]) -> str:
    lines = ["RAG Agent 维护层验收报告", f"fixture_root={root}"]
    for result in results:
        lines.append(f"[{'PASS' if result.passed else 'FAIL'}] {result.name}: {result.evidence}")
    passed = sum(result.passed for result in results)
    lines.append(f"summary={passed}/{len(results)} passed")
    return "\n".join(lines)
