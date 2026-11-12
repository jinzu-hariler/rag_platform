from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

import web.screen as screen_module
from web.screen import create_app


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


def test_health_does_not_expose_database_credentials(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    app.state.context.db = "postgresql://postgres:secret-password@db.example/postgres"
    app.state.context.cache.url = "redis://:secret-redis-password@cache.example/0"

    payload = TestClient(app).get("/api/health").json()

    assert payload["database"] == "sqlite"
    assert "secret-password" not in str(payload)
    assert "secret-redis-password" not in str(payload)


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


def test_claim_can_be_sent_to_manual_verification_queue(tmp_path: Path) -> None:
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
    assert response.status_code == 200
    assert response.json()["claim_id"] == claim.claim_id
    review = client.get("/api/reviews").json()
    assert review["total"] == 1
    assert review["items"][0]["task_type"] == "claim"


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

    details = client.get("/api/reviews").json()["items"][0]
    assert details["new_document_title"] == "bb测试文件.md"
    assert details["new_document_content"] == "这是待审批文章的原文。"

    response = client.post(f"/api/reviews/{task.task_id}/decision", json={"label": "to_delete"})
    assert response.status_code == 200
    assert app.state.context.catalog.get(record["doc_id"]).metadata["maintenance_labels"] == ["to_delete"]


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


def test_startup_interrupts_finalizing_scan(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    context = app.state.context
    run_id = context._create_scan_run(10)
    context._update_scan_run(run_id, completed=10, status="finalizing")

    context._initialize_scan_runs()

    payload = TestClient(app).get("/api/dashboard").json()
    assert payload["scan"]["status"] == "interrupted"
    assert payload["scan"]["running"] is False
