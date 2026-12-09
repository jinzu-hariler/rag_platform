from __future__ import annotations

import json
from pathlib import Path
from threading import Event
import time

from fastapi.testclient import TestClient

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore
import web.screen as screen_module
from web.screen import ScreenContext, _ScanAgent, _document_json, create_app


def test_document_maintenance_status_preserves_duplicate_label(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    created = client.post("/api/documents", json={
        "relative_path": "重复文章.md",
        "content": "当前版本文章正文。",
    }).json()
    record = app.state.context.catalog.get(created["doc_id"])
    app.state.context.catalog.update_metadata(record.doc_id, {
        **record.metadata,
        "maintenance_status": "normal",
        "maintenance_gate": "ready",
        "maintenance_labels": ["duplicate"],
    })
    record = app.state.context.catalog.get(record.doc_id)

    result = _document_json(record)
    assert result["metadata"]["maintenance_status"] == "duplicate"
    assert result["metadata"]["maintenance_status_display"] == "重复"
    assert result["metadata"]["maintenance_labels"] == ["重复"]


def test_document_listing_returns_maintenance_status_for_each_version(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    created = client.post("/api/documents", json={
        "relative_path": "分版本状态.md",
        "content": "文章第一版。",
    }).json()
    doc_id = created["doc_id"]
    updated = client.put(f"/api/documents/{doc_id}", json={"content": "文章第二版。"}).json()
    record = app.state.context.catalog.get(doc_id)
    app.state.context.catalog.update_metadata(doc_id, {
        **record.metadata,
        "maintenance_status": "duplicate",
        "maintenance_gate": "blocked",
        "maintenance_labels": ["duplicate"],
        "maintenance_version": updated["version"],
    })

    listed = client.get("/api/documents", params={"search": "分版本状态"}).json()
    versions = {item["version"]: item for item in listed["items"][0]["versions"]}

    assert versions[2]["maintenance_status"] == "duplicate"
    assert versions[1]["maintenance_status"] == "unscanned"


def test_screen_exposes_document_crud_and_dashboard(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)

    created = client.post("/api/documents", json={
        "relative_path": "行业新闻_文章X.md",
        "content": "这是文章 X 的正文。",
    })
    assert created.status_code == 201
    document = created.json()
    assert document["category"] == "行业新闻"
    assert document["version"] == 1

    listing = client.get("/api/documents", params={"search": "文章X"})
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    doc_id = listing.json()["items"][0]["doc_id"]

    updated = client.put(f"/api/documents/{doc_id}", json={
        "content": "这是文章 X 的第二版正文。",
    })
    assert updated.status_code == 200
    assert updated.json()["version"] == 2

    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["documents_total"] == 1
    assert {item["name"] for item in dashboard.json()["categories"]} == {"行业新闻"}

    deleted = client.delete(f"/api/documents/{doc_id}")
    assert deleted.status_code == 200
    assert deleted.json()["remote_operation"]["operation"] == "delete_doc"
    assert client.get(f"/api/documents/{doc_id}").json()["lifecycle"] == "deleted"
    versions = client.get(f"/api/documents/{doc_id}/versions")
    assert versions.status_code == 200
    assert len(versions.json()["items"]) == 2
    restored = client.post(f"/api/documents/{doc_id}/restore")
    assert restored.status_code == 200
    assert restored.json()["lifecycle"] == "active"


def test_deleted_document_hides_claims_and_restore_preserves_them(tmp_path: Path) -> None:
    source = Path(__file__).resolve().parents[1] / "docs" / "声明台账是什么.md"
    content = source.read_text(encoding="utf-8")
    quote = next(line.strip() for line in content.splitlines() if line.strip() and len(line.strip()) > 12)
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    created = client.post("/api/documents", json={
        "relative_path": source.name,
        "content": content,
    })
    assert created.status_code == 201, created.text
    doc_id = created.json()["doc_id"]
    claim = client.post("/api/claims", json={
        "doc_id": doc_id,
        "version_id": f"{doc_id}:v1",
        "subject": "声明台账",
        "predicate": "说明",
        "object": "事实声明与原文的关系",
        "quote": quote,
        "reason": "使用仓库中的真实 Markdown 验证文件生命周期",
    })
    assert claim.status_code == 201, claim.text
    original_claim = claim.json()["claim"]
    preflight = app.state.context.check_upload_conflicts(doc_id)
    assert preflight["status"] == "completed"
    assert preflight["scan_run_id"] is None
    assert app.state.context.scan_state()["run_id"] is None
    assert client.get("/api/claims").json()["total"] == 1
    assert client.get("/api/dashboard").json()["claims_total"] == 1

    deleted = client.delete(f"/api/documents/{doc_id}")
    assert deleted.status_code == 200, deleted.text
    assert client.get("/api/claims").json()["total"] == 0
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["documents_total"] == 0
    assert dashboard["claims_total"] == 0

    restored = client.post(f"/api/documents/{doc_id}/restore")
    assert restored.status_code == 200, restored.text
    visible = client.get("/api/claims").json()
    assert visible["total"] == 1
    assert visible["items"][0]["claim_id"] == original_claim["claim_id"]
    assert visible["items"][0]["lifecycle_status"] == original_claim["lifecycle_status"]
    assert client.get("/api/dashboard").json()["claims_total"] == 1


def test_create_document_without_extension_defaults_to_markdown(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)

    response = client.post("/api/documents", json={
        "relative_path": "演示文章",
        "content": "这是一个没有手写扩展名的测试文档。",
    })

    assert response.status_code == 201
    assert response.json()["relative_path"] == "演示文章.md"
    assert not (tmp_path / "original").exists()
    assert app.state.context.catalog.read(response.json()["doc_id"]) == "这是一个没有手写扩展名的测试文档。"


def test_docflow_knowledge_upload_writes_canonical_markdown_and_flags_preflight_needed(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original_knowledge", tmp_path / "catalog.sqlite3")
    context = app.state.context
    queued = []
    context.queue_documents_scan = lambda doc_ids: queued.append(doc_ids) or {"mode": "document_scan_queued", "queued": 1}
    class Agent:
        calls = 0

        def complete(self, *_args, **_kwargs):
            raise AssertionError("knowledge Markdown import should use one atomic-claim request")

        def extract_claims(self, _chunk, _metadata):
            self.calls += 1
            return [{
                "subject": "新文章", "predicate": "摘要内容", "object": "广告市场变化",
                "quote": "新文章摘要。", "confidence": 0.9,
            }]

        def classify_relations(self, _pairs):
            raise AssertionError("relation classification must remain in the background scan")

    agent = Agent()
    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: agent)
    monkeypatch.setattr(
        screen_module, "_upload_knowledge_raw_tos",
        lambda _name, _content, doc_id, version: {
            "status": "uploaded", "uri": f"tos://fs-my-tos/rag-agent/versions/{doc_id}/v{version}/hash/article.md",
        },
    )
    client = TestClient(app)

    response = client.post(
        "/api/docflow/jobs",
        data={"target": "knowledge_base"},
        files={"file": ("行业新闻_新文章_26-11-19.md", "# 新文章\n\n## 核心摘要\n新文章摘要。", "text/markdown")},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["route"]["targets"] == ["knowledge_base"]
    assert not (tmp_path / "original_knowledge").exists()
    doc = context.catalog.get(payload["document_id"])
    assert context.catalog.assets.read(doc.metadata["knowledge_source_sha256"]) == "# 新文章\n\n## 核心摘要\n新文章摘要。".encode("utf-8")
    assert queued == []
    assert payload["scan"]["mode"] == "awaiting_manual_scan"
    assert client.get("/api/reviews").json()["total"] == 0
    assert payload["processing"]["extraction"]["status"] == "succeeded"
    assert payload["knowledge_base"]["fast_match_ready"] is True
    assert payload["processing"]["extraction"]["method"] == "atomic-claims:deepseek-flash"
    assert payload["processing"]["tos_upload"]["status"] == "uploading"
    assert payload["processing"]["tos_upload"]["uri"] is None
    assert payload["extracted_fields"] == [{
        "field": "摘要内容", "value": "新文章：广告市场变化", "evidence": "新文章摘要。",
        "source_section": "核心摘要", "claim_type": "fact", "source": "atomic_claim",
    }]
    assert agent.calls == 1
    assert app.state.context.catalog.get(payload["document_id"]).metadata["maintenance_status"] == "unscanned"

    duplicate = client.post(
        "/api/docflow/jobs",
        data={"target": "knowledge_base"},
        files={"file": ("行业新闻_新文章_26-11-19.md", "# 新文章\n\n## 核心摘要\n新文章摘要。", "text/markdown")},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["document_id"] == payload["document_id"]

    overwrite = client.post(
        "/api/docflow/jobs",
        data={"target": "knowledge_base", "version_of_document_id": payload["document_id"]},
        files={"file": ("行业新闻_新文章_26-11-19.md", "# 新文章\n\n## 核心摘要\n新文章摘要。", "text/markdown")},
    )
    assert overwrite.status_code == 201
    assert overwrite.json()["version_number"] == 2
    assert overwrite.json()["version_id"] == f"{payload['document_id']}:v2"
    assert app.state.context.catalog.get(payload["document_id"]).metadata["maintenance_status"] == "unscanned"


def test_async_knowledge_upload_runs_conflict_preflight_without_health_scan(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))

    class Agent:
        def extract_claims(self, chunk: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            return [{
                "subject": "品牌", "predicate": "发布", "object": "广告活动",
                "quote": "品牌发布广告活动。", "confidence": 0.9,
            }]

        def complete(self, *_args, **_kwargs):
            raise AssertionError("knowledge Markdown import should not call a preview model")

        def classify_relations(self, _pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            raise AssertionError("relation classification should be queued outside the upload request")

    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: Agent())
    app = create_app(tmp_path / "original_knowledge", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    app.state.context.queue_documents_scan = lambda doc_ids: {"mode": "document_scan_queued", "queued": len(doc_ids)}
    checks = []
    app.state.context.check_upload_conflicts = lambda doc_id: checks.append(doc_id) or {
        "status": "completed", "document_id": doc_id, "version_id": f"{doc_id}:v1",
        "pending_review_count": 0, "scan_run_id": None,
    }
    monkeypatch.setattr(
        screen_module, "_upload_knowledge_raw_tos",
        lambda _name, _content, _doc_id, _version: {
            "status": "uploaded", "uri": "tos://fs-my-tos/rag-agent/versions/doc/v1/hash/article.md",
        },
    )
    client = TestClient(app)
    response = client.post(
        "/api/docflow/jobs/async",
        data={"target": "knowledge_base"},
        files={
            "file": (
                "行业新闻_异步文章_26-11-19.md",
                "# 异步文章\n**来源**：测试来源\n**发布日期**：26-11-19\n\n## 核心摘要\n品牌发布广告活动。",
                "text/markdown",
            )
        },
    )

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    for _ in range(100):
        job = client.get(f"/api/docflow/jobs/{job_id}").json()
        if job["status"] not in {"queued", "running"}:
            break
        time.sleep(0.01)

    assert job["status"] == "completed"
    assert job["result"]["health_check"]["scan_run_id"] is None
    assert checks == [job["result"]["document_id"]]
    assert app.state.context.scan_state()["run_id"] is None
    assert job["result"]["processing"]["extraction"]["status"] == "succeeded"
    assert job["result"]["knowledge_base"]["fast_match_ready"] is True
    assert job["result"]["extracted_fields"]
    assert job["result"]["extracted_fields"][0]["evidence"] == "品牌发布广告活动。"
    assert job["result"]["scan"]["mode"] == "upload_preflight"
    assert client.get("/api/reviews").json()["total"] == 0
    assert job["result"]["processing"]["tos_upload"]["uri"] is None
    assert job["result"]["processing"]["tos_upload"]["status"] == "uploading"


def test_knowledge_tos_upload_runs_in_background_and_updates_version_metadata(tmp_path: Path, monkeypatch) -> None:
    import threading

    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    context = app.state.context
    record = context.catalog.create("后台归档.md", "# 后台归档")
    context.catalog.update_metadata(record.doc_id, {
        **record.metadata, "knowledge_raw_tos_status": "uploading",
    }, expected_version=record.version)
    started = threading.Event()
    release = threading.Event()

    def slow_upload(_name, _content, doc_id, version):
        started.set()
        assert release.wait(2)
        return {"status": "uploaded", "uri": f"tos://bucket/{doc_id}/v{version}.md", "content_sha256": "hash"}

    monkeypatch.setattr(screen_module, "_upload_knowledge_raw_tos", slow_upload)
    context._schedule_knowledge_tos_upload("后台归档.md", "# 后台归档".encode(), record.doc_id, record.version)

    assert started.wait(1)
    assert context.catalog.get(record.doc_id).metadata["knowledge_raw_tos_status"] == "uploading"
    release.set()
    for _ in range(100):
        current = context.catalog.get(record.doc_id)
        if current.metadata.get("knowledge_raw_tos_status") == "uploaded":
            break
        time.sleep(0.01)
    assert current.metadata["knowledge_raw_tos_uri"] == f"tos://bucket/{record.doc_id}/v1.md"


def test_real_cnn_markdown_claims_have_verbatim_source_evidence(tmp_path: Path) -> None:
    source_path = (
        Path(__file__).resolve().parents[1]
        / "media"
        / "行业新闻_CNN主播离职与媒体法律动态_26-10-23_502.md"
    )
    content = source_path.read_text(encoding="utf-8")
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    record = catalog.create(source_path.name, content)

    class ArticleAgent:
        def extract_claims(self, chunk, _metadata):
            quote = "Christiane Amanpour 在周一节目结尾宣布将于六月离开 CNN，称双方合作43年"
            return [{
                "subject": "Christiane Amanpour", "predicate": "宣布将于六月离开",
                "object": "CNN", "quote": quote, "confidence": 0.9,
            }]

    result = MaintenancePipeline(catalog, store, ArticleAgent()).prepare_knowledge_index(record.doc_id)
    claims = [claim for claim in store.list_claims(doc_id=record.doc_id, limit=100)
              if claim.version_id == f"{record.doc_id}:v1"]

    assert result["fast_match_ready"] is True
    assert result["claim_count"] >= 6
    assert result["coverage_ratio"] >= 0.8
    assert all(claim.quote in content for claim in claims)
    assert any(claim.subject == "Christiane Amanpour" for claim in claims)


def test_docflow_candidate_endpoint_filters_candidate_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    store = app.state.docflow.store
    calls = []
    store.list_candidates = lambda **kwargs: calls.append(kwargs) or [{"candidate_id": "candidate-test"}]

    response = TestClient(app).get("/api/docflow/candidates?candidate_id=candidate-test")

    assert response.status_code == 200
    assert response.json()["items"] == [{"candidate_id": "candidate-test"}]
    assert calls[0]["candidate_id"] == "candidate-test"


def test_knowledge_sync_status_includes_source_filename(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    record = app.state.context.catalog.create("行业新闻_测试标题.md", "测试正文")
    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": record.doc_id,
        "version_id": f"{record.doc_id}:v{record.version}",
        "object_key": f"docflow-kb/{record.doc_id}/{record.name}",
        "content_sha256": "0" * 64,
        "remote_document_id": record.doc_id,
        "status": "succeeded",
    })

    response = TestClient(app).get("/api/docflow/knowledge-sync")

    assert response.status_code == 200
    assert response.json()["objects"][0]["filename"] == "行业新闻_测试标题.md"


def test_cleared_filter_sentinels_are_treated_as_empty(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    client.post("/api/documents", json={
        "relative_path": "article.md",
        "content": "正文",
    })

    listing = client.get("/api/documents", params={
        "search": "null",
        "lifecycle": "null",
        "label": "undefined",
        "category": "null",
    })

    assert listing.status_code == 200
    assert listing.json()["total"] == 1


def test_screen_only_returns_curated_claim_and_review_fields(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    response = client.get("/api/claims")
    assert response.status_code == 200
    assert response.json()["items"] == []
    reviews = client.get("/api/reviews")
    assert reviews.status_code == 200
    assert reviews.json() == {"items": [], "total": 0}


def test_listing_and_dashboard_do_not_reconcile_the_filesystem(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    context = app.state.context

    def fail_if_reconciled() -> None:
        raise AssertionError("GET requests must not hash the source tree")

    context.catalog.reconcile = fail_if_reconciled
    client = TestClient(app)

    assert client.get("/api/documents?page=2&page_size=12").status_code == 200
    assert client.get("/api/dashboard").status_code == 200


def test_unscanned_documents_show_explicit_label(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    client.post("/api/documents", json={
        "relative_path": "new.md",
        "content": "一篇尚未扫描的文档。",
    })

    response = client.get("/api/documents").json()
    assert response["items"][0]["metadata"]["maintenance_labels"] == ["未扫描"]


def test_document_without_extractable_claim_does_not_create_manual_review(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    created = client.post("/api/documents", json={
        "relative_path": "乱写测试.md",
        "content": "蜜雪冰城甜蜜蜜，aaa bbb ccc。",
    }).json()

    class NoClaimAgent:
        def extract_claims(self, chunk, metadata):
            return []

        def classify_relations(self, pairs):
            return []

    screen_module.process_changed_documents(
        app.state.context.catalog,
        app.state.context.store,
        NoClaimAgent(),
        screen_module.KnowledgeBaseOperationPlanner(),
    )
    app.state.context.cache.clear()

    document = client.get(f"/api/documents/{created['doc_id']}").json()
    reviews = client.get("/api/reviews").json()
    claims = client.get("/api/claims").json()

    assert document["metadata"]["maintenance_labels"] == ["正常"]
    assert reviews["total"] == 0
    assert claims["total"] == 0


def test_health_does_not_expose_database_credentials(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    app.state.context.db = "postgresql://postgres:secret-password@db.example/postgres"
    app.state.context.cache.url = "redis://:secret-redis-password@cache.example/0"

    payload = TestClient(app).get("/api/health").json()

    assert payload["database"] == "sqlite"
    assert "secret-password" not in str(payload)
    assert "secret-redis-password" not in str(payload)


def test_screen_catalog_can_use_separate_development_database(tmp_path: Path, monkeypatch) -> None:
    catalog_path = tmp_path / "dev-catalog.sqlite3"
    monkeypatch.setenv("SCREEN_CATALOG_DB", str(catalog_path))
    monkeypatch.setenv("RAG_DATABASE_URL", "postgresql://user:password@db.example:5432/postgres")

    context = ScreenContext(tmp_path / "knowledge", None, None)

    assert context.catalog.database.dialect == "sqlite"
    assert context.catalog.database.location == catalog_path.resolve()


def test_counting_full_scan_candidates_does_not_relabel_documents(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    client.post("/api/documents", json={
        "relative_path": "new.md",
        "content": "一篇等待扫描的文档。",
    })
    context = app.state.context

    result = context.count_active_documents()
    record = context.catalog.list()[0]

    assert result == 1
    assert record.metadata["maintenance_status"] == "unscanned"
    assert "maintenance_scanned_at" not in record.metadata
    assert record.metadata["maintenance_labels"] == ["unscanned"]


def test_full_scan_checks_model_before_processing_documents(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    client.post("/api/documents", json={
        "relative_path": "new.md",
        "content": "一篇尚未扫描的文档。",
    })

    class UnavailableModel:
        def test_connection(self) -> None:
            raise RuntimeError("model endpoint returned HTTP 403: error code: 1010")

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: UnavailableModel()),
    )

    response = client.post("/api/process?full_scan=true")
    record = app.state.context.catalog.list()[0]

    assert response.status_code == 400
    assert "error code: 1010" in response.json()["detail"]
    assert app.state.context.scan_running is False
    assert record.metadata["maintenance_status"] == "unscanned"


def test_claim_cannot_be_sent_to_manual_verification_queue(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    record = client.post("/api/documents", json={
        "relative_path": "claim.md",
        "content": "这是原文证据。",
    }).json()
    store = app.state.context.store
    claim = store._insert_claim(
        doc_id=record["doc_id"], version_id=f"{record['doc_id']}:v1",
        chunk_id="chunk_0001",
        item={"subject": "主体", "predicate": "关系", "object": "结论", "quote": "这是原文证据。", "_source_chunk": "这是原文证据。", "confidence": 0.9},
        extracted_at="2026-01-01T00:00:00+00:00",
    )

    response = client.post(f"/api/claims/{claim.claim_id}/review", json={"reason": "请核对原文"})
    assert response.status_code == 409
    review = client.get("/api/reviews").json()
    assert review["total"] == 0
    assert store.pending_reviews() == []


def test_review_can_set_deferred_delete_label_and_show_source_article(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    record = client.post("/api/documents", json={
        "relative_path": "bb测试文件.md",
        "content": "这是待审批文章的原文。",
    }).json()
    store = app.state.context.store
    claim = store._insert_claim(
        doc_id=record["doc_id"], version_id=f"{record['doc_id']}:v1",
        chunk_id="chunk_0001",
        item={"subject": "文章", "predicate": "说明", "object": "待审批", "quote": "这是待审批文章的原文。", "_source_chunk": "这是待审批文章的原文。", "confidence": 0.2},
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    task = store.enqueue_claim_review(claim.claim_id, "置信度较低")
    current = app.state.context.catalog.get(record["doc_id"])
    app.state.context.catalog.update_metadata(record["doc_id"], {
        **current.metadata,
        "maintenance_labels": ["pending_review"],
        "maintenance_status": "pending_review",
        "maintenance_gate": "pending_review",
        "pending_review_count": 1,
    })

    assert client.get("/api/reviews").json()["total"] == 0
    assert client.get("/api/dashboard").json()["pending_reviews"] == 0
    listed = client.get("/api/documents", params={"search": "bb测试文件"}).json()["items"]
    assert listed[0]["metadata"]["maintenance_status_display"] == "正常"
    assert "待人工审批" not in listed[0]["metadata"]["maintenance_labels"]
    details = store.pending_review_details()[0]
    assert details["new_document_title"] == "bb测试文件.md"
    assert details["new_document_content"] == "这是待审批文章的原文。"

    response = client.post(f"/api/reviews/{task.task_id}/decision", json={"label": "to_delete"})
    assert response.status_code == 200
    assert app.state.context.catalog.get(record["doc_id"]).metadata["maintenance_labels"] == ["to_delete"]


def test_conflict_case_review_can_keep_new_version_and_clears_queue(tmp_path: Path, monkeypatch) -> None:
    from rag_agent.workflow import process_changed_documents

    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    client = TestClient(app)
    catalog = app.state.context.catalog
    store = app.state.context.store

    class RankingAgent:
        def extract_claims(self, chunk: str, _metadata: dict[str, object]) -> list[dict[str, object]]:
            if "Tubi位居" not in chunk:
                return []
            rank = "第一" if "Tubi位居第一" in chunk else "第二"
            quote = f"Comscore报告显示Tubi位居{rank}。"
            return [{
                "subject": "Comscore", "predicate": "报告显示 Tubi 位居", "object": rank,
                "scope": {"market": "美国"}, "market": "美国", "confidence": 0.93,
                "quote": quote,
            }]

        def classify_relations(self, pairs: list[dict[str, object]]) -> list[dict[str, object]]:
            return [{
                "pair_id": pair["pair_id"], "relation": "contradicts", "confidence": 0.55,
                "reason": "Not enough evidence to know which ranking is correct.",
            } for pair in pairs]

    record = catalog.create("行业新闻_Comscore.md", "## 核心摘要\n\nComscore报告显示Tubi位居第二。")
    process_changed_documents(catalog, store, RankingAgent())
    catalog.update(record.doc_id, "## 核心摘要\n\nComscore报告显示Tubi位居第一。")
    assert client.get("/api/reviews").json()["total"] == 0
    process_changed_documents(catalog, store, RankingAgent())
    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": record.doc_id,
        "version_id": f"{record.doc_id}:v1",
        "object_key": f"kb-small/{record.doc_id}/v1/article.md",
        "content_sha256": "old-hash",
        "remote_document_id": "remote-v1",
        "status": "succeeded",
    })

    response = client.get("/api/reviews")
    assert response.status_code == 200
    case, = response.json()["items"]
    assert case["case_type"] == "same_document_versions"
    assert case["new_version_number"] == 2
    assert case["old_version_number"] == 1
    assert case["new_document_content"].endswith("Tubi位居第一。")
    assert "Tubi位居第二" in case["old_document_content"]

    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": record.doc_id,
        "version_id": f"{record.doc_id}:v1",
        "object_key": f"kb-small/{record.doc_id}/v1/article.md",
        "content_sha256": "old-hash",
        "remote_document_id": "remote-v1",
        "status": "pending_delete",
    })
    assert client.get("/api/reviews").json()["total"] == 0
    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": record.doc_id,
        "version_id": f"{record.doc_id}:v1",
        "object_key": f"kb-small/{record.doc_id}/v1/article.md",
        "content_sha256": "old-hash",
        "remote_document_id": "remote-v1",
        "status": "succeeded",
    })

    decided = client.post(f"/api/reviews/{case['case_id']}/decision", json={"decision": "keep_new"})
    assert decided.status_code == 200, decided.text
    assert client.get("/api/reviews").json()["items"] == []
    current = catalog.get(record.doc_id)
    assert current.version == 2
    assert current.metadata["maintenance_status"] == "normal"
    assert current.metadata["resolution_status"] == "human_processed"
    sync_versions = app.state.docflow.store.list_kb_sync_objects(limit=10)
    assert sync_versions[0]["version_id"] == f"{record.doc_id}:v1"
    assert sync_versions[0]["status"] == "pending_delete"


def test_edited_markdown_conflict_appears_only_after_manual_scan_finishes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    client = TestClient(app)
    catalog = app.state.context.catalog
    archive_started = Event()
    finish_archive = Event()
    model_calls = []

    class Agent:
        def extract_claims(self, text, _metadata):
            model_calls.append("claims")
            ranking = "第一" if "Tubi 位居第一" in text else "第二"
            quote = f"Tubi 位居{ranking}"
            return [{"subject": "Tubi", "predicate": "排名", "object": ranking,
                     "quote": quote, "confidence": 0.9}]

        def review_knowledge_article(self, text, candidates):
            model_calls.append("compare")
            candidate, = candidates
            assert candidate["candidate_id"].endswith(":v1")
            assert "Tubi 位居第二" in candidate["text"]
            assert "Tubi 位居第一" in text
            return [{"candidate_id": candidate["candidate_id"], "relation": "contradicts",
                     "subject": "Tubi", "predicate": "流媒体广告曝光时间排名",
                     "new_value": "第一", "old_value": "第二",
                     "new_quote": "Tubi 位居第一", "old_quote": "Tubi 位居第二"}]

    def fake_archive(_name, _content, doc_id, version):
        if version == 3:
            archive_started.set()
            assert finish_archive.wait(5)
        return {"status": "uploaded", "uri": f"tos://test/raw/{doc_id}/v{version}/article.md"}

    def wait_for_scan(run_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = client.get("/api/scan/status").json()
            if status["run_id"] == run_id and not status["running"]:
                assert status["status"] == "completed", status
                return
            time.sleep(0.01)
        raise AssertionError(f"Scan {run_id} did not finish")

    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: Agent())
    monkeypatch.setattr(screen_module, "_docflow_text_client", lambda agent, **_: (agent, "deepseek-flash", 20))
    monkeypatch.setattr(screen_module, "_upload_knowledge_raw_tos", fake_archive)
    source = (Path(__file__).resolve().parents[1] / "media" / "行业新闻_Comscore发布广告曝光时间份额报告_26-10-21_422.md").read_text()
    files = {"file": ("Comscore.md", source, "text/markdown")}
    imported = client.post("/api/docflow/jobs", files=files).json()
    doc_id = imported["document_id"]
    assert imported["processing"]["extraction"]["status"] == "succeeded"
    assert client.get("/api/scan/status").json()["status"] == "idle"
    assert client.get("/api/reviews").json()["items"] == []

    wait_for_scan(client.post(f"/api/documents/{doc_id}/scan").json()["run_id"])
    assert model_calls == ["claims"]
    assert catalog.get(doc_id).metadata["maintenance_status"] == "normal"
    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": doc_id,
        "version_id": f"{doc_id}:v1",
        "object_key": f"kb-small/{doc_id}/v1/Comscore.md",
        "content_sha256": "version-one-hash",
        "remote_document_id": "remote-v1",
        "status": "succeeded",
    })
    overwritten = client.post("/api/docflow/jobs", data={"version_of_document_id": doc_id}, files=files).json()
    assert overwritten["version_number"] == 2
    assert overwritten["scan"]["mode"] == "awaiting_manual_scan"
    assert client.get("/api/reviews").json()["items"] == []
    edited = client.put(f"/api/documents/{doc_id}", json={"content": source.replace("Tubi 位居第二", "Tubi 位居第一")}).json()
    assert edited["version"] == 3
    assert edited["metadata"]["maintenance_status"] == "unscanned"
    assert client.get("/api/reviews").json()["items"] == []
    assert model_calls == ["claims", "claims"]

    run = client.post(f"/api/documents/{doc_id}/scan").json()
    try:
        assert archive_started.wait(5), app.state.context.scan_state()
        assert client.get("/api/scan/status").json()["phase"] == "archiving"
        assert client.get("/api/reviews").json()["items"] == []
        assert client.get("/api/dashboard").json()["pending_reviews"] == 0
    finally:
        finish_archive.set()
    wait_for_scan(run["run_id"])
    case, = client.get("/api/reviews").json()["items"]
    assert (case["new_version_number"], case["old_version_number"]) == (3, 1)
    assert (case["new_quote"], case["old_quote"]) == ("Tubi 位居第一", "Tubi 位居第二")
    assert model_calls == ["claims", "claims", "claims", "compare"]

    repeated = client.post(f"/api/documents/{doc_id}/scan").json()
    assert repeated["mode"] == "already_scanned"
    assert client.get("/api/reviews").json()["total"] == 1
    assert model_calls == ["claims", "claims", "claims", "compare"]

    client.put(f"/api/documents/{doc_id}", json={"content": source}).raise_for_status()
    assert client.get("/api/reviews").json()["items"] == []


def test_rescan_prefers_latest_pending_same_title_version_and_sends_conflict_to_review(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    client = TestClient(app)
    catalog = app.state.context.catalog
    article_title = "黑色星期五联盟营销活动执行指南"
    old_text = (
        f"# {article_title}\n\n## 核心摘要\nTubi 位居第二。\n\n"
        "## 关键要点\n- 报告统计了广告曝光时间。\n\n## 行业观察\n市场竞争持续加剧。"
    )
    incoming_text = old_text.replace("Tubi 位居第二", "Tubi 位居第一")
    peer = catalog.create("知识库文件A的新版.md", old_text, metadata={
        "ingest_source": "docflow_knowledge_base",
        "knowledge_title": article_title,
        "maintenance_status": "pending_review",
        "maintenance_labels": ["pending_review", "conflict"],
        "maintenance_gate": "pending_review",
        "maintenance_version": 1,
        "maintenance_needs_scan": False,
    })
    incoming = catalog.create("知识库文件A冲突版.md", incoming_text, metadata={
        "ingest_source": "docflow_knowledge_base",
        "knowledge_title": article_title,
        "maintenance_status": "normal",
        "maintenance_labels": ["normal"],
        "maintenance_gate": "ready",
        "maintenance_version": 1,
        "maintenance_needs_scan": False,
    })
    catalog.update_metadata(peer.doc_id, {**peer.metadata, "maintenance_needs_scan": False})
    catalog.update_metadata(incoming.doc_id, {**incoming.metadata, "maintenance_needs_scan": False})
    assert (peer.doc_id, f"{peer.doc_id}:v1") in app.state.context.comparison_candidate_version_ids()

    class Agent:
        def extract_claims(self, _chunk, _metadata):
            return []

        def review_knowledge_article(self, text, candidates):
            candidate, = candidates
            assert candidate["doc_id"] == peer.doc_id
            assert "Tubi 位居第二" in candidate["text"]
            assert "Tubi 位居第一" in text
            return [{
                "candidate_id": candidate["candidate_id"],
                "relation": "contradicts",
                "subject": "Tubi",
                "predicate": "排名",
                "new_value": "第一",
                "old_value": "第二",
                "new_quote": "Tubi 位居第一。",
                "old_quote": "Tubi 位居第二。",
            }]

    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: Agent())
    monkeypatch.setattr(screen_module, "_docflow_text_client", lambda client, **_kwargs: (client, "deepseek-flash", 20))
    monkeypatch.setattr(screen_module, "_upload_knowledge_raw_tos", lambda name, content, doc_id, version: {
        "status": "uploaded", "uri": f"tos://test/raw/{doc_id}/v{version}/{name}",
    })
    response = client.post(f"/api/documents/{incoming.doc_id}/scan")
    assert response.status_code == 200
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and app.state.context.scan_state(run_id)["running"]:
        time.sleep(0.01)

    assert app.state.context.scan_state(run_id)["status"] == "completed"
    extraction = app.state.context.scan_result["documents"][0]["extraction"]
    assert extraction.get("candidate_pairs") == 1, extraction
    record = catalog.get(incoming.doc_id)
    assert record.metadata["maintenance_status"] == "pending_review", app.state.context.scan_result
    assert record.metadata["maintenance_gate"] == "pending_review"
    cases = client.get("/api/reviews").json()["items"]
    assert len(cases) == 1, {
        "visible": cases,
        "pending": app.state.context.store.pending_review_details(),
        "candidates": app.state.context.comparison_candidate_version_ids(),
        "run": app.state.context.scan_state(run_id),
    }
    assert cases[0]["new_doc_id"] == incoming.doc_id
    assert cases[0]["old_doc_id"] == peer.doc_id


def test_same_title_fact_difference_is_sent_to_review_even_if_agent_says_duplicate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    client = TestClient(app)
    catalog = app.state.context.catalog
    title = "Comscore广告曝光时间份额报告"
    old_text = (
        f"# {title}\n\n## 核心摘要\nTubi 位居第二。\n\n"
        "## 关键要点\n- Comscore报告统计了广告曝光时间。\n\n## 行业观察\n市场竞争持续加剧。"
    )
    new_text = old_text.replace("Tubi 位居第二", "Tubi 位居第一")
    old = catalog.create("冲突版.md", old_text, metadata={
        "ingest_source": "docflow_knowledge_base",
        "knowledge_title": title,
        "maintenance_status": "pending_review",
        "maintenance_labels": ["pending_review", "conflict"],
        "maintenance_gate": "pending_review",
        "maintenance_version": 1,
        "maintenance_needs_scan": False,
    })
    app.state.docflow.store.upsert_kb_sync_object({
        "document_id": old.doc_id,
        "version_id": f"{old.doc_id}:v1",
        "object_key": f"kb-small/{old.doc_id}/v1/article.md",
        "content_sha256": "old-hash",
        "remote_document_id": "remote-old",
        "status": "succeeded",
    })
    incoming = catalog.create("新版.md", new_text, metadata={
        "ingest_source": "docflow_knowledge_base",
        "knowledge_title": title,
        "maintenance_status": "unscanned",
        "maintenance_labels": ["unscanned"],
        "maintenance_gate": "blocked",
        "maintenance_needs_scan": True,
    })
    assert (old.doc_id, f"{old.doc_id}:v1") in app.state.context.comparison_candidate_version_ids()
    assert catalog.get(old.doc_id).metadata["maintenance_gate"] == "pending_review"

    class Agent:
        def extract_claims(self, _chunk, _metadata):
            return []

        def review_knowledge_article(self, _text, candidates):
            candidate, = candidates
            assert candidate["doc_id"] == old.doc_id
            return [{"candidate_id": candidate["candidate_id"], "relation": "duplicate"}]

    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: Agent())
    monkeypatch.setattr(screen_module, "_docflow_text_client", lambda client, **_kwargs: (client, "deepseek-flash", 20))
    monkeypatch.setattr(screen_module, "_upload_knowledge_raw_tos", lambda name, content, doc_id, version: {
        "status": "uploaded", "uri": f"tos://test/raw/{doc_id}/v{version}/{name}",
    })

    response = client.post(f"/api/documents/{incoming.doc_id}/scan")
    assert response.status_code == 200
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and app.state.context.scan_state(run_id)["running"]:
        time.sleep(0.01)

    result = app.state.context.scan_result["documents"][0]
    assert result["extraction"]["candidate_pairs"] == 1, (
        f"extraction={result['extraction']!r}; old={catalog.get(old.doc_id).metadata!r}; "
        f"incoming={catalog.get(incoming.doc_id).metadata!r}"
    )
    assert result["extraction"]["pending_reviews"] == 1
    case, = client.get("/api/reviews").json()["items"]
    assert (case["new_doc_id"], case["old_doc_id"]) == (incoming.doc_id, old.doc_id)
    assert "Tubi 位居第一" in case["new_quote"]
    assert "Tubi 位居第二" in case["old_quote"]


def test_observation_only_edit_does_not_call_health_model(tmp_path: Path, monkeypatch) -> None:
    from rag_agent.workflow import process_changed_documents

    app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    catalog = app.state.context.catalog
    store = app.state.context.store
    source = "# 文章\n\n## 核心摘要\nTubi 位居第二。\n\n## 关键要点\n- Comscore 报告了广告曝光时间。\n\n## 行业观察\n旧观察。"
    record = catalog.create("文章.md", source)

    class NoModel:
        def review_knowledge_article(self, *_args):
            raise AssertionError("Observation-only edits do not create factual conflicts")

    process_changed_documents(catalog, store, NoModel(), document_ids={record.doc_id}, fast_markdown=True)
    catalog.update(record.doc_id, source.replace("旧观察。", "新观察。"))
    report = process_changed_documents(catalog, store, NoModel(), document_ids={record.doc_id}, fast_markdown=True)
    assert report["reconcile"]["failed"] == 0
    assert catalog.get(record.doc_id).metadata["maintenance_status"] == "normal"
    assert store.pending_review_details() == []


def test_document_maintenance_detail_returns_semantic_reason_and_quotes(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    first = client.post("/api/documents", json={
        "relative_path": "演示A.md",
        "content": "中国市场媒介投放趋势是短视频预算占比上升。",
    }).json()
    second = client.post("/api/documents", json={
        "relative_path": "演示B.md",
        "content": "中国市场媒介投放趋势是搜索预算占比上升。",
    }).json()
    store = app.state.context.store
    first_claim = store._insert_claim(
        doc_id=first["doc_id"], version_id=f"{first['doc_id']}:v1", chunk_id="chunk_0001",
        item={"subject": "中国市场广告主", "predicate": "媒介投放趋势", "object": "短视频预算占比上升", "quote": "中国市场媒介投放趋势是短视频预算占比上升。", "_source_chunk": "中国市场媒介投放趋势是短视频预算占比上升。", "confidence": 0.95},
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    second_claim = store._insert_claim(
        doc_id=second["doc_id"], version_id=f"{second['doc_id']}:v1", chunk_id="chunk_0001",
        item={"subject": "中国市场广告主", "predicate": "媒介投放趋势", "object": "搜索预算占比上升", "quote": "中国市场媒介投放趋势是搜索预算占比上升。", "_source_chunk": "中国市场媒介投放趋势是搜索预算占比上升。", "confidence": 0.95},
        extracted_at="2026-01-01T00:00:00+00:00",
    )
    store.add_relation(second_claim.claim_id, first_claim.claim_id, "contradicts", 0.93, "同一市场和主题，结论对象相反")
    app.state.context.catalog.update_metadata(second["doc_id"], {"maintenance_labels": ["conflict", "pending_review"]})
    app.state.context.cache.clear()

    response = client.get(f"/api/documents/{second['doc_id']}/maintenance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["document"] == "演示B.md"
    assert payload["items"][0]["label"] == "冲突"
    assert payload["items"][0]["reason"] == "同一市场和主题，结论对象相反"
    assert payload["items"][0]["related_title"] == "演示A.md"
    assert payload["items"][0]["source_quote"]
    assert payload["items"][0]["related_quote"]


def test_dashboard_reports_persistent_scan_progress(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    context = app.state.context
    run_id = context._create_scan_run(10)
    context._update_scan_run(run_id, completed=4, succeeded=3, failed=1)

    payload = TestClient(app).get("/api/dashboard").json()
    assert payload["scan"]["running"] is True
    assert payload["scan"]["completed"] == 4
    assert payload["scan"]["failed"] == 1
    assert payload["scan"]["percent"] == 40


def test_dashboard_keeps_completed_reconcile_summary_after_context_restart(tmp_path: Path) -> None:
    database = tmp_path / "catalog.sqlite3"
    first_app = create_app(tmp_path / "original", database)
    context = first_app.state.context
    run_id = context._create_scan_run(1, "incremental_scan")
    summary = {"added": 0, "modified": 1, "unchanged": 0, "missing": 0, "processed": 1}
    context._update_scan_run(run_id, completed=1, succeeded=1, status="completed", summary=summary)

    restarted_app = create_app(tmp_path / "original", database)
    payload = TestClient(restarted_app).get("/api/dashboard").json()

    assert payload["reconcile"] == summary
    assert payload["scan"]["summary"] == summary


def test_single_document_scan_only_queues_selected_document(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    first = client.post("/api/documents", json={"relative_path": "aaa测试文件.md", "content": "第一篇"}).json()
    second = client.post("/api/documents", json={"relative_path": "other.md", "content": "另一篇"}).json()

    class AvailableModel:
        pass

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: AvailableModel()),
    )
    seen: dict[str, object] = {}

    def fake_process(catalog, store, agent, planner, **kwargs):
        seen["document_ids"] = kwargs["document_ids"]
        kwargs["progress_callback"]({"doc_id": first["doc_id"]})
        return {"reconcile": {"added": 0, "modified": 1, "unchanged": 0, "missing": 0, "processed": 1}}

    monkeypatch.setattr(screen_module, "process_changed_documents", fake_process)
    response = client.post(f"/api/documents/{first['doc_id']}/scan")

    assert response.status_code == 200
    assert response.json()["mode"] == "document_scan_queued"
    assert response.json()["doc_id"] == first["doc_id"]
    for _ in range(30):
        state = client.get("/api/dashboard").json()["scan"]
        if state["status"] == "completed":
            break
        time.sleep(0.02)
    assert state["run_type"] == "document_scan"
    assert state["total"] == 1
    assert seen["document_ids"] == {first["doc_id"]}
    assert app.state.context.catalog.get(second["doc_id"]).metadata["maintenance_status"] == "unscanned"


def test_completed_document_scan_returns_immediately_without_model_call(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    record = app.state.context.catalog.create(
        "行业新闻_已完成.md",
        "# 标题\n\n## 核心摘要\n摘要。\n\n## 关键要点\n- 要点。",
    )
    catalog = app.state.context.catalog
    catalog.update_metadata(record.doc_id, {
        **record.metadata, "maintenance_status": "normal", "maintenance_version": 1,
        "maintenance_gate": "ready", "maintenance_needs_scan": False,
    })
    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient, "from_environment",
        lambda _env: (_ for _ in ()).throw(AssertionError("model call is unnecessary")),
    )
    client = TestClient(app)
    response = client.post(f"/api/documents/{record.doc_id}/scan")
    assert response.status_code == 200
    assert response.json()["mode"] == "already_scanned"
    assert app.state.context.scan_state()["status"] == "idle"
    assert catalog.get(record.doc_id).metadata["maintenance_status"] == "normal"


def test_article_review_uses_dedicated_text_client(tmp_path: Path, monkeypatch) -> None:
    generic = object()

    class TextClient:
        def review_knowledge_article(self, text, candidates):
            return [{"candidate_id": candidates[0]["candidate_id"], "relation": "none"}]

    selected = []
    monkeypatch.setattr(screen_module.OpenAICompatibleClient, "from_environment", lambda _env: generic)
    monkeypatch.setattr(screen_module, "_docflow_text_client", lambda client, **kwargs: (
        selected.append((client, kwargs["fallback_model"])) or TextClient(), "deepseek-flash", 20,
    ))
    agent = _ScanAgent(tmp_path / "missing.env")
    result = agent.review_knowledge_article("当前文章", [{"candidate_id": "v1"}])
    assert result == [{"candidate_id": "v1", "relation": "none"}]
    assert selected == [(generic, "deepseek-flash")]


def test_manual_scan_detects_modified_version_even_after_previous_scan(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    catalog = app.state.context.catalog
    record = catalog.create("文章.md", "# 文章\n\n## 核心摘要\n旧内容。")
    catalog.update_metadata(record.doc_id, {
        **record.metadata, "maintenance_status": "normal", "maintenance_version": 1,
        "maintenance_gate": "ready", "maintenance_needs_scan": False,
    })
    catalog.update(record.doc_id, "# 文章\n\n## 核心摘要\n新内容。")
    completed = Event()
    seen = {}

    def fake_process(_catalog, _store, _agent, _planner, **kwargs):
        seen["reconciliation"] = kwargs["reconciliation"]
        seen["fast_markdown"] = kwargs["fast_markdown"]
        seen["document_ids"] = kwargs["document_ids"]
        kwargs["progress_callback"]({"doc_id": record.doc_id})
        completed.set()
        return {"reconcile": {"failed": 0, "processed": 1}, "documents": []}

    monkeypatch.setattr(screen_module, "process_changed_documents", fake_process)
    response = TestClient(app).post(f"/api/documents/{record.doc_id}/scan")
    assert response.status_code == 200
    assert response.json()["queued"] == 1
    assert completed.wait(2)
    assert catalog.get(record.doc_id).version == 2
    assert seen["fast_markdown"] is True
    assert seen["document_ids"] == {record.doc_id}
    assert [item.version for item in seen["reconciliation"].unchanged] == [2]


def test_single_document_scan_persists_extraction_failure(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    document = client.post(
        "/api/documents", json={"relative_path": "timeout.md", "content": "测试正文"},
    ).json()

    class AvailableModel:
        pass

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: AvailableModel()),
    )

    def fake_process(catalog, store, agent, planner, **kwargs):
        kwargs["progress_callback"]({
            "doc_id": document["doc_id"],
            "relative_path": "timeout.md",
            "error": "invalid model response: TimeoutError",
        })
        return {"reconcile": {"added": 0, "modified": 1, "unchanged": 0, "missing": 0, "processed": 1, "failed": 1}}

    monkeypatch.setattr(screen_module, "process_changed_documents", fake_process)
    response = client.post(f"/api/documents/{document['doc_id']}/scan")

    assert response.status_code == 200
    for _ in range(30):
        scan = client.get("/api/dashboard").json()["scan"]
        if not scan["running"]:
            break
        time.sleep(0.02)
    assert scan["status"] == "failed"
    assert scan["failed"] == 1
    assert "timeout.md: invalid model response: TimeoutError" in scan["error"]


def test_successful_knowledge_scan_archives_current_version_to_raw_tos(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    context = app.state.context
    record = context.catalog.create(
        "行业新闻_知识库文章.md",
        "# 标题\n\n## 核心摘要\n广告曝光时间份额上升。",
        metadata={
            "ingest_source": "docflow_knowledge_base",
            "maintenance_needs_scan": True,
            "maintenance_labels": ["unscanned"],
            "maintenance_status": "unscanned",
            "maintenance_gate": "blocked",
        },
    )
    context.catalog.update_metadata(record.doc_id, {
        **record.metadata,
        "knowledge_raw_tos_uri": "tos://fs-my-tos/rag-agent/versions/old-v1.md",
        "knowledge_raw_tos_version_id": f"{record.doc_id}:v1",
    })
    context.catalog.update(
        record.doc_id,
        "# 标题\n\n## 核心摘要\n广告曝光时间份额达到新版本。",
        metadata=context.catalog.get(record.doc_id).metadata,
    )

    class AvailableModel:
        pass

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: AvailableModel()),
    )
    monkeypatch.setattr(screen_module, "process_changed_documents", lambda *args, **kwargs: {
        "reconcile": {"failed": 0, "processed": 1},
        "documents": [{"doc_id": record.doc_id, "extraction": {"skipped": True}}],
    })
    uploads = []
    monkeypatch.setattr(screen_module, "_upload_knowledge_raw_tos", lambda name, content, doc_id, version: (
        uploads.append((name, content, doc_id, version))
        or {"status": "uploaded", "uri": f"tos://fs-my-tos/rag-agent/versions/{doc_id}/v{version}/article.md", "content_sha256": "abc"}
    ))

    response = TestClient(app).post(f"/api/documents/{record.doc_id}/scan")
    assert response.status_code == 200
    for _ in range(50):
        if not context.scan_state()["running"]:
            break
        time.sleep(0.02)

    current = context.catalog.get(record.doc_id)
    assert current.version == 2
    assert len(uploads) == 1
    assert uploads[0][3] == 2
    assert current.metadata["knowledge_raw_tos_version_id"] == f"{record.doc_id}:v2"
    assert "/v2/" in current.metadata["knowledge_raw_tos_uri"]


def test_batch_document_scan_only_queues_selected_documents(tmp_path: Path, monkeypatch) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    first = client.post("/api/documents", json={"relative_path": "one.md", "content": "第一篇"}).json()
    second = client.post("/api/documents", json={"relative_path": "two.md", "content": "第二篇"}).json()
    third = client.post("/api/documents", json={"relative_path": "three.md", "content": "第三篇"}).json()

    class AvailableModel:
        pass

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: AvailableModel()),
    )
    seen: dict[str, object] = {}

    def fake_process(catalog, store, agent, planner, **kwargs):
        seen["document_ids"] = kwargs["document_ids"]
        for doc_id in kwargs["document_ids"]:
            kwargs["progress_callback"]({"doc_id": doc_id})
        return {"reconcile": {"added": 0, "modified": 2, "unchanged": 0, "missing": 0, "processed": 2}}

    monkeypatch.setattr(screen_module, "process_changed_documents", fake_process)
    response = client.post("/api/documents/scan", json={"document_ids": [first["doc_id"], second["doc_id"]]})

    assert response.status_code == 200
    assert response.json()["mode"] == "batch_scan_queued"
    assert response.json()["queued"] == 2
    for _ in range(30):
        state = client.get("/api/dashboard").json()["scan"]
        if state["status"] == "completed":
            break
        time.sleep(0.02)
    assert state["run_type"] == "batch_scan"
    assert state["total"] == 2
    assert seen["document_ids"] == {first["doc_id"], second["doc_id"]}
    assert app.state.context.catalog.get(third["doc_id"]).metadata["maintenance_status"] == "unscanned"


def test_startup_interrupts_finalizing_scan(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    context = app.state.context
    run_id = context._create_scan_run(10)
    context._update_scan_run(run_id, completed=10, status="finalizing")

    context._initialize_scan_runs()

    payload = TestClient(app).get("/api/dashboard").json()
    assert payload["scan"]["status"] == "interrupted"
    assert payload["scan"]["running"] is False


def test_incremental_scan_is_backgrounded_and_ignores_legacy_unscanned_rows(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    first = client.post("/api/documents", json={"relative_path": "new.md", "content": "新文章"}).json()
    second = client.post("/api/documents", json={"relative_path": "legacy.md", "content": "旧文章"}).json()
    app.state.context.catalog.update_metadata(
        second["doc_id"], {"maintenance_labels": ["unscanned"], "maintenance_status": "unscanned"}
    )

    class AvailableModel:
        pass

    monkeypatch.setattr(
        screen_module.OpenAICompatibleClient,
        "from_environment",
        classmethod(lambda cls, env_file: AvailableModel()),
    )

    def fake_process(catalog, store, agent, planner, **kwargs):
        callback = kwargs["progress_callback"]
        callback({"doc_id": first["doc_id"]})
        return {"reconcile": {"added": 0, "modified": 1, "unchanged": 1, "missing": 0, "processed": 1}}

    monkeypatch.setattr(screen_module, "process_changed_documents", fake_process)
    response = client.post("/api/process")

    assert response.status_code == 200
    assert response.json()["mode"] == "incremental_scan_queued"
    assert response.json()["queued"] == 1
    for _ in range(30):
        state = client.get("/api/dashboard").json()["scan"]
        if state["status"] == "completed":
            break
        time.sleep(0.02)
    assert state["status"] == "completed"
    assert state["total"] == 1
    assert state["completed"] == 1


def test_media_processed_markdown_uses_versioned_content_api(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    calls = []

    class Store:
        def get_version(self, document_id, version_id):
            return {
                "document_id": document_id,
                "version_id": version_id,
                "filename": "media-kit.pdf",
                "media_id": "media_test",
                "route_targets": ["media"],
                "content_sha256": "original-pdf-hash",
            }

        def current_version(self, _document_id):
            return {"version_id": "version-current"}

    class Processor:
        store = Store()

        def get_processed_markdown(self, document_id, version_id):
            calls.append(("get", document_id, version_id))
            return {"content": "# MinerU 文本\n\n原始 PDF 转写内容", "is_current": True}

        def save_processed_markdown(self, document_id, version_id, content):
            calls.append(("save", document_id, version_id, content))
            return {"document_id": document_id, "version_id": "version-v2", "version_number": 2}

    app.state.docflow = Processor()
    doc_id = "doc_media"
    version_id = "version-current"
    path = f"/api/docflow/documents/{doc_id}/versions/{version_id}/content"

    read = client.get(path)
    assert read.status_code == 200
    assert read.json()["content"] == "# MinerU 文本\n\n原始 PDF 转写内容"

    saved = client.put(path, json={"content": "# 已编辑的处理后文本"})
    assert saved.status_code == 200
    assert saved.json()["version_number"] == 2
    assert calls == [
        ("get", doc_id, version_id),
        ("get", doc_id, version_id),
        ("save", doc_id, version_id, "# 已编辑的处理后文本"),
    ]


def test_docflow_health_review_is_visible_in_manual_approval_api(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)

    class Store:
        def list_health_tasks(self, limit=100):
            assert limit == 500
            return [{
                "candidate_id": "candidate-media",
                "status": "pending_review",
                "candidate_status": "pending",
                "new_is_current": True,
                "matched_is_current": True,
                "candidate_type": "conflict",
                "score": 0.92,
                "reason": "字段相斥",
                "new_document_id": "media-new",
                "new_version_id": "version-new",
                "matched_document_id": "media-old",
                "matched_version_id": "version-old",
                "new_filename": "新媒体.pdf",
                "matched_filename": "旧媒体.pdf",
                "new_version_number": 2,
                "matched_version_number": 1,
                "decision": {
                    "reason": "同一媒体字段冲突，无法判断哪版正确",
                    "confidence": 0.72,
                    "evidence": [{
                        "field": "受众规模",
                        "new_quote": "受众规模为 100 万",
                        "old_quote": "受众规模为 80 万",
                    }],
                },
            }]

        def get_version(self, document_id, version_id):
            return {
                "document_id": document_id,
                "version_id": version_id,
                "processed_markdown": (
                    "# 新媒体\n受众规模为 100 万" if document_id == "media-new"
                    else "# 旧媒体\n受众规模为 80 万"
                ),
            }

    class Processor:
        store = Store()

        @staticmethod
        def _processed_markdown_for_snapshot(snapshot):
            return snapshot["processed_markdown"]

    app.state.docflow = Processor()
    response = client.get("/api/reviews")

    assert response.status_code == 200
    case, = response.json()["items"]
    assert case["task_type"] == "docflow_health"
    assert case["case_id"] == "candidate-media"
    assert (case["new_doc_id"], case["old_doc_id"]) == ("media-new", "media-old")
    assert case["new_quote"] == "受众规模为 100 万"
    assert "受众规模为 80 万" in case["old_document_content"]


def test_docflow_health_review_hides_failed_and_stale_tasks(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)

    def task(candidate_id, *, reason="冲突待裁定", candidate_status="pending", current=True):
        return {
            "candidate_id": candidate_id,
            "status": "pending_review",
            "candidate_status": candidate_status,
            "new_is_current": current,
            "matched_is_current": True,
            "candidate_type": "conflict",
            "new_document_id": "new",
            "new_version_id": "new-v1",
            "matched_document_id": "old",
            "matched_version_id": "old-v1",
            "reason": reason,
            "decision": {"reason": reason, "evidence": []},
        }

    class Store:
        def list_health_tasks(self, limit=100):
            return [
                task("valid"),
                task("failed", reason="健康检测失败：模型请求超时"),
                task("stale", current=0),
                task("resolved", candidate_status="confirmed"),
            ]

        def get_version(self, document_id, version_id):
            return {"document_id": document_id, "version_id": version_id, "processed_markdown": "# Article"}

    class Processor:
        store = Store()

        @staticmethod
        def _processed_markdown_for_snapshot(snapshot):
            return snapshot["processed_markdown"]

    app.state.docflow = Processor()
    response = client.get("/api/reviews")

    assert response.status_code == 200
    assert [item["case_id"] for item in response.json()["items"]] == ["valid"]


def test_docflow_record_delete_moves_record_to_pending_queue_and_hides_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    processor = app.state.docflow
    processor.tos_uploader = lambda *_args: {"status": "skipped", "uri": None}
    processor.process_bytes(b"delete via API", "delete-api.txt", target="media")
    rows, _ = processor.store.list_jobs()
    job_id = rows[0]["job_id"]

    removed = client.request("DELETE", "/api/docflow/records", json={"job_ids": [job_id]})

    assert removed.status_code == 200, removed.text
    assert client.get("/api/docflow/records").json()["total"] == 0
    queue = client.get("/api/docflow/records", params={"status": "pending_delete"}).json()
    assert queue["total"] == 1
    assert queue["items"][0]["job_id"] == job_id

    hidden = client.post("/api/docflow/records/soft-delete", json={"job_ids": [job_id]})

    assert hidden.status_code == 200, hidden.text
    assert client.get("/api/docflow/records", params={"status": "pending_delete"}).json()["total"] == 0
    terminal = client.get("/api/docflow/records", params={"status": "deleted"}).json()
    assert terminal["total"] == 1
    assert terminal["items"][0]["record_state"] == "deleted"
