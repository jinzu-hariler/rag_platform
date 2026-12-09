from __future__ import annotations

from pathlib import Path

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.maintenance import MaintenanceStore
from rag_agent.volcengine import KnowledgeBaseConfig, KnowledgeBaseOperationPlanner
from rag_agent.workflow import _document_labels, process_changed_documents, refresh_document_labels


class WorkflowAgent:
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        if "媒介投放趋势" not in chunk:
            return []
        object_ = "搜索" if "搜索" in chunk else "短视频"
        return [{
            "subject": "中国市场广告主",
            "predicate": "媒介投放趋势",
            "object": object_,
            "scope": {"market": "中国"},
            "market": "中国",
            "confidence": 0.96,
            "authority_level": "research",
            "quote": chunk.strip(),
        }]

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{
            "pair_id": pair["pair_id"],
            "relation": "contradicts" if pair["new"]["object"] != pair["existing"]["object"] else "duplicate",
            "confidence": 0.9,
            "reason": "同一市场、同一主题但结论不同",
        } for pair in pairs]


class UncertainWorkflowAgent(WorkflowAgent):
    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{
            "pair_id": pair["pair_id"],
            "relation": "contradicts",
            "confidence": 0.2,
            "reason": "模型不确定是否为同范围冲突",
        } for pair in pairs]


class SemanticDemoAgent(WorkflowAgent):
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        if "搜索平台" in chunk:
            object_ = "搜索平台预算占比下降"
        else:
            object_ = "短视频平台预算占比上升"
        return [{
            "subject": "中国市场广告主",
            "predicate": "媒介投放趋势",
            "object": object_,
            "scope": {"market": "中国", "objective": "效果转化"},
            "market": "中国",
            "objective": "效果转化",
            "confidence": 0.96,
            "authority_level": "research",
            "quote": chunk.strip(),
        }]

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return [{
            "pair_id": pair["pair_id"],
            "relation": "duplicate" if pair["new"]["object"] == pair["existing"]["object"] else "contradicts",
            "confidence": 0.95,
            "reason": "同一市场、目标和主题，结论相同" if pair["new"]["object"] == pair["existing"]["object"] else "同一市场、目标和主题，结论相反",
        } for pair in pairs]


class FailedWorkflowAgent:
    def extract_claims(self, chunk: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        raise RuntimeError("model endpoint returned HTTP 403: error code: 1010")

    def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
        return []


def _run(root: Path, db: Path) -> tuple[LocalDocumentCatalog, MaintenanceStore, KnowledgeBaseOperationPlanner]:
    catalog = LocalDocumentCatalog(root, db)
    store = MaintenanceStore(catalog.database)
    planner = KnowledgeBaseOperationPlanner(KnowledgeBaseConfig(
        project="demo-project",
        collection="demo-collection",
        tos_bucket="demo-bucket",
        tos_prefix="knowledge",
    ))
    return catalog, store, planner


def test_maintenance_status_uses_only_current_version_relations(tmp_path: Path) -> None:
    catalog, store, _planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    old = catalog.create("article.md", "旧版有重复关系。")
    old_claim = store._insert_claim(
        doc_id=old.doc_id,
        version_id=f"{old.doc_id}:v1",
        chunk_id="chunk_0001",
        item={
            "subject": "文章", "predicate": "包含", "object": "旧声明", "quote": "旧版有重复关系。",
            "_source_chunk": "旧版有重复关系。", "confidence": 0.95,
        },
        extracted_at="2026-11-19T00:00:00+00:00",
    )
    other = catalog.create("other.md", "另一篇文章有相同内容。")
    other_claim = store._insert_claim(
        doc_id=other.doc_id,
        version_id=f"{other.doc_id}:v1",
        chunk_id="chunk_0001",
        item={
            "subject": "文章", "predicate": "包含", "object": "旧声明", "quote": "另一篇文章有相同内容。",
            "_source_chunk": "另一篇文章有相同内容。", "confidence": 0.95,
        },
        extracted_at="2026-11-19T00:00:00+00:00",
    )
    store.add_relation(old_claim.claim_id, other_claim.claim_id, "duplicate", 0.95, "旧版本重复")

    current = catalog.update(old.doc_id, "新版内容独立，没有重复关系。")
    labels, _summaries, pending = _document_labels(
        store, current.doc_id, "modified", {**current.metadata, "version": current.version},
    )

    assert labels == ["normal"]
    assert pending == []


def test_relation_to_same_articles_old_version_does_not_mark_latest_duplicate(tmp_path: Path) -> None:
    catalog, store, _planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    first = catalog.create("article.md", "文章第一版内容。")
    old_claim = store._insert_claim(
        doc_id=first.doc_id,
        version_id=f"{first.doc_id}:v1",
        chunk_id="chunk_0001",
        item={"subject": "文章", "predicate": "说明", "object": "内容", "quote": "文章第一版内容。", "_source_chunk": "文章第一版内容。", "confidence": 0.95},
        extracted_at="2026-11-19T00:00:00+00:00",
    )
    current = catalog.update(first.doc_id, "文章第二版内容。")
    current_claim = store._insert_claim(
        doc_id=current.doc_id,
        version_id=f"{current.doc_id}:v{current.version}",
        chunk_id="chunk_0001",
        item={"subject": "文章", "predicate": "说明", "object": "内容", "quote": "文章第二版内容。", "_source_chunk": "文章第二版内容。", "confidence": 0.95},
        extracted_at="2026-11-20T00:00:00+00:00",
    )
    store.add_relation(current_claim.claim_id, old_claim.claim_id, "duplicate", 0.95, "同一篇文章的版本更新")

    labels, _summaries, pending = _document_labels(
        store, current.doc_id, "modified", {**current.metadata, "version": current.version},
    )

    assert labels == ["normal"]
    assert pending == []


def test_shared_duplicate_claim_does_not_block_independent_document(tmp_path: Path) -> None:
    catalog, store, _planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    first = catalog.create("source-a.md", "同一品牌代理关系的来源文章 A。")
    second = catalog.create("source-b.md", "同一品牌代理关系的来源文章 B。")
    claims = []
    for record in (first, second):
        claims.append(store._insert_claim(
            doc_id=record.doc_id,
            version_id=f"{record.doc_id}:v{record.version}",
            chunk_id="chunk_0001",
            item={
                "subject": "品牌", "predicate": "代理商", "object": "代理集团",
                "quote": record.name, "_source_chunk": record.name, "confidence": 0.95,
            },
            extracted_at="2026-12-09T00:00:00+00:00",
        ))
    store.add_relation(claims[0].claim_id, claims[1].claim_id, "duplicate", 0.95, "两条声明描述同一代理商")

    labels, _summaries, pending = _document_labels(
        store, second.doc_id, "upload", {**second.metadata, "version": second.version},
    )

    assert labels == ["normal"]
    assert pending == []


def test_clean_new_document_reaches_explicit_add_operation(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "article_x.md").write_text("中国市场媒介投放趋势是短视频。", encoding="utf-8")

    report = process_changed_documents(catalog, store, WorkflowAgent(), planner)

    item = report["documents"][0]
    operation = item["knowledge_base_operation"]
    assert report["knowledge_base_request_sent"] is False
    assert item["maintenance_gate"] == "ready"
    assert item["labels"] == ["normal"]
    assert operation["reached_provider_boundary"] is True
    assert operation["action"] == "add_or_replace"
    assert operation["status"] == "planned"
    assert operation["payload"]["operation"] == "add_doc_v2"
    assert operation["payload"]["doc_type"] == "markdown"
    assert operation["payload"]["uri"] == "tos://demo-bucket/knowledge/article_x.md"
    assert catalog.get(item["doc_id"]).metadata["maintenance_labels"] == ["normal"]
    assert [record.doc_id for record in catalog.list(label="normal")] == [item["doc_id"]]


def test_conflicting_new_document_is_planned_with_review_labels(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "article_y.md").write_text("中国市场媒介投放趋势是短视频。", encoding="utf-8")
    first = process_changed_documents(catalog, store, WorkflowAgent(), planner)
    assert first["documents"][0]["maintenance_gate"] == "ready"

    (catalog.root / "article_x.md").write_text("中国市场媒介投放趋势是搜索。", encoding="utf-8")
    second = process_changed_documents(catalog, store, WorkflowAgent(), planner)

    item = second["documents"][0]
    assert item["maintenance_gate"] == "pending_review"
    assert "conflict" in item["labels"]
    assert "pending_review" in item["labels"]
    assert len(item["pending_reviews"]) == 1
    assert item["pending_reviews"][0]["proposed_relation"] == "contradicts"
    assert item["knowledge_base_operation"]["action"] == "add_or_replace"
    assert "conflict" in item["knowledge_base_operation"]["labels"]
    assert item["knowledge_base_operation"]["payload"]["metadata"]["labels"] == item["labels"]
    assert "pending_review" in catalog.get(item["doc_id"]).metadata["maintenance_labels"]
    assert len(catalog.list(label="pending_review")) == 2

    task = store.pending_reviews()[0]
    resolved = store.decide_review(task.task_id, "confirm")
    claim_ids = {resolved.claim_id}
    if resolved.other_claim_id:
        claim_ids.add(resolved.other_claim_id)
    refresh_document_labels(catalog, store, store.document_ids_for_claims(claim_ids))
    assert catalog.list(label="pending_review") == []
    assert all("contested" in record.metadata["maintenance_labels"] for record in catalog.list())


def test_semantic_demo_reviews_conflict_but_not_duplicate(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "演示A.md").write_text("中国市场媒介投放趋势是短视频平台预算占比上升。", encoding="utf-8")
    first = process_changed_documents(catalog, store, SemanticDemoAgent(), planner)
    assert first["documents"][0]["labels"] == ["normal"]

    (catalog.root / "演示B.md").write_text("中国市场媒介投放趋势是搜索平台预算占比下降。", encoding="utf-8")
    second = process_changed_documents(catalog, store, SemanticDemoAgent(), planner)
    assert second["documents"][0]["labels"] == ["pending_review", "conflict"]

    (catalog.root / "演示C.md").write_text("中国市场媒介投放趋势仍是短视频平台预算占比上升。", encoding="utf-8")
    third = process_changed_documents(catalog, store, SemanticDemoAgent(), planner)
    assert third["documents"][0]["labels"] == ["normal"]
    latest = catalog.get(third["documents"][0]["doc_id"])
    assert latest.metadata["maintenance_status"] == "normal"
    assert latest.metadata["maintenance_gate"] == "ready"
    assert any(relation["relation_type"] == "duplicate"
               for claim in store.list_claims(doc_id=latest.doc_id)
               for relation in store.relations_for(claim.claim_id))
    assert {task.proposed_relation for task in store.pending_reviews()} == {"contradicts"}


def test_low_confidence_relation_is_still_sent_to_manual_review(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "article_y.md").write_text("中国市场媒介投放趋势是短视频。", encoding="utf-8")
    process_changed_documents(catalog, store, WorkflowAgent(), planner)
    (catalog.root / "article_x.md").write_text("中国市场媒介投放趋势是搜索。", encoding="utf-8")

    report = process_changed_documents(catalog, store, UncertainWorkflowAgent(), planner)

    item = report["documents"][0]
    assert item["maintenance_gate"] == "pending_review"
    assert "conflict" in item["labels"]
    assert item["pending_reviews"][0]["proposed_relation"] == "contradicts"
    assert item["pending_reviews"][0]["confidence"] == 0.2


def test_full_scan_processes_unchanged_documents_without_empty_extraction_review(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "one.md").write_text("没有结构化声明的说明。", encoding="utf-8")
    (catalog.root / "two.md").write_text("另一篇没有结构化声明的说明。", encoding="utf-8")
    catalog.reconcile()

    report = process_changed_documents(catalog, store, WorkflowAgent(), planner, force_all=True)

    assert report["mode"] == "full_scan"
    assert report["reconcile"]["processed"] == 2
    assert all(item["labels"] == ["normal"] for item in report["documents"])
    assert all(item["maintenance_gate"] == "ready" for item in report["documents"])
    assert store.pending_reviews() == []


def test_full_scan_can_limit_documents_for_a_connection_check(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    for name in ("one.md", "two.md", "three.md"):
        (catalog.root / name).write_text("没有结构化声明的说明。", encoding="utf-8")

    report = process_changed_documents(
        catalog, store, WorkflowAgent(), planner,
        force_all=True, max_documents=2,
    )

    assert report["reconcile"]["processed"] == 2
    assert len(report["documents"]) == 2


def test_saved_document_is_processed_by_next_incremental_scan(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "edited.md").write_text("中国市场媒介投放趋势是短视频。", encoding="utf-8")
    first = process_changed_documents(catalog, store, WorkflowAgent(), planner)
    assert first["reconcile"]["added"] == 1
    record = catalog.list()[0]

    updated = catalog.update(record.doc_id, "中国市场媒介投放趋势是搜索。")
    assert updated.version == 2
    second = process_changed_documents(catalog, store, WorkflowAgent(), planner)

    assert second["reconcile"]["modified"] == 1
    assert second["documents"][0]["change_type"] == "modified"
    assert catalog.get(record.doc_id).metadata["maintenance_version"] == 2


def test_manual_maintenance_scan_counts_as_modified_not_unchanged(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "manual.md").write_text("没有结构化声明的说明。", encoding="utf-8")
    first = process_changed_documents(catalog, store, WorkflowAgent(), planner)
    record = catalog.get(first["documents"][0]["doc_id"])

    catalog.update_metadata(
        record.doc_id,
        {**record.metadata, "maintenance_needs_scan": True},
    )
    second = process_changed_documents(catalog, store, WorkflowAgent(), planner)

    assert second["reconcile"]["modified"] == 1
    assert second["reconcile"]["unchanged"] == 0


def test_failed_scan_is_not_labeled_as_normal_or_pending_approval(tmp_path: Path) -> None:
    catalog, store, planner = _run(tmp_path / "original", tmp_path / "catalog.sqlite3")
    (catalog.root / "new.md").write_text("广告媒介待扫描的来源文档。", encoding="utf-8")

    report = process_changed_documents(catalog, store, FailedWorkflowAgent(), planner)

    item = report["documents"][0]
    record = catalog.get(item["doc_id"])
    assert item["labels"] == ["scan_error"]
    assert item["maintenance_gate"] == "blocked"
    assert record.metadata["maintenance_status"] == "scan_error"
    assert record.metadata["maintenance_error"].endswith("error code: 1010")
