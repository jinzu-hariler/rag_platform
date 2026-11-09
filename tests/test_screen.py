from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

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


def test_screen_only_returns_curated_claim_and_review_fields(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3")
    client = TestClient(app)
    response = client.get("/api/claims")
    assert response.status_code == 200
    assert response.json()["items"] == []
    reviews = client.get("/api/reviews")
    assert reviews.status_code == 200
    assert reviews.json() == {"items": [], "total": 0}
