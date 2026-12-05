"""File-library acceptance over real originals and a separate database, no cloud writes."""
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web.screen import create_app

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md")


@pytest.fixture
def library(tmp_path):
    if not SAMPLE.is_file():
        pytest.skip("User's real knowledge sample is unavailable")
    db = tmp_path / "library.sqlite3"
    app = create_app(tmp_path / "must-not-exist", db, ROOT / ".env")
    return app, TestClient(app), db


def test_real_original_history_edit_and_rollback(library, tmp_path):
    app, client, db = library
    context = app.state.context
    original = SAMPLE.read_bytes()
    body = original.decode("utf-8-sig")
    first = context.ingest_knowledge_markdown(SAMPLE.name, body, original_source=(SAMPLE.name, original))
    doc, v1 = first["document_id"], first["version_id"]
    base = f"/api/library/knowledge_base/{doc}"
    first_manifest = client.get(f"{base}/{v1}").json()
    assert first_manifest["assets"][0]["storage"] == "database"
    assert first_manifest["assets"][0]["sha256"] == hashlib.sha256(original).hexdigest()
    assert client.get(f"{base}/{v1}/original").content == original
    assert first_manifest["cloud_verified"] is False
    assert first_manifest["published_version_id"] is None
    assert first_manifest["assets"][2]["tos_uri"] is None

    # An actual second upload: the same real document with an appended paragraph.
    revised = original + "\n\n文件库版本联调：第二版。\n".encode()
    second = context.ingest_knowledge_markdown(SAMPLE.name, revised.decode("utf-8-sig"),
                                             original_source=(SAMPLE.name, revised), version_of_document_id=doc, expected_version_id=v1)
    v2 = second["version_id"]
    assert context.catalog.get(doc).metadata["knowledge_source_sha256"] == hashlib.sha256(revised).hexdigest()
    assert client.get(f"{base}/{v1}/original").content == original
    assert client.get(f"{base}/{v2}/original").content == revised
    assert client.get(f"/api/files/knowledge_base/{doc}/{v1}/compare", params={"other_version_id": v2}).json()["diff"]

    # Online edits are new text originals, never a download of the previous uploaded binary.
    edited = body + "\n在线编辑的新正文。\n"
    response = client.put(f"/api/documents/{doc}", json={"content": edited})
    assert response.status_code == 200, response.text
    v3 = f"{doc}:v3"
    assert client.get(f"{base}/{v3}/original").content == edited.encode()
    assert context.catalog.get(doc).metadata.get("knowledge_source_sha256") is None
    assert client.get(f"{base}/{v2}/original").content == revised

    restored = client.post(f"/api/documents/{doc}/rollback", json={"version": 1})
    assert restored.status_code == 200, restored.text
    v4 = f"{doc}:v4"
    assert client.get(f"{base}/{v4}/original").content == original
    detail = client.get(f"{base}/{v4}").json()
    assert detail["restored_from_version_id"] == v1
    assert detail["state"] == "unscanned"
    assert detail["published_version_id"] is None
    group = client.get("/api/files", params={"kind": "knowledge_base"}).json()["items"][0]
    assert len(group["versions"]) == 4
    assert group["current"]["version_id"] == v4
    assert [v["version_id"] for v in group["versions"] if v["is_current"]] == [v4]

    # Re-open the database to verify that navigation/downloads do not depend on process memory.
    restarted = TestClient(create_app(tmp_path / "must-not-exist", db, ROOT / ".env"))
    for ver, content in ((v1, original), (v2, revised), (v3, edited.encode()), (v4, original)):
        response = restarted.get(f"{base}/{ver}/original")
        assert response.status_code == 200
        assert response.content == content
        assert "attachment;" in response.headers["content-disposition"]
        assert response.headers["x-content-type-options"] == "nosniff"
    assert not (tmp_path / "must-not-exist").exists()
    assert not any(p.suffix in {".md", ".txt", ".tar", ".gz"} for p in tmp_path.iterdir())


def test_real_library_wrong_version_source_missing_and_integrity(library):
    app, client, _ = library
    raw = SAMPLE.read_bytes()
    result = app.state.context.ingest_knowledge_markdown(SAMPLE.name, raw.decode("utf-8-sig"),
                                                        original_source=(SAMPLE.name, raw))
    base = f"/api/library/knowledge_base/{result['document_id']}/{result['version_id']}"
    assert client.get(base, headers={"origin": "https://other.example"}).status_code == 403
    assert client.get(base.replace(result["document_id"], "not-this-document", 1)).status_code == 404
    assert client.get(f"{base}-missing/original").status_code == 404
    assert client.get("/api/library/unsupported/doc/version").status_code == 400
    digest = hashlib.sha256(raw).hexdigest()
    assets = app.state.docflow.assets
    with assets.database.connect() as connection:
        connection.execute("UPDATE file_assets SET content = ? WHERE sha256 = ?", (b"corrupt", digest))
    assert client.get(f"{base}/original").status_code == 409
    assets.delete(digest)
    assert client.get(base).json()["assets"][0]["available"] is False
    assert client.get(f"{base}/original").status_code == 404
    app.state.context.catalog.soft_delete(result["document_id"])
    assert client.get(base).status_code == 404


def test_real_file_delete_all_versions_restore_and_restart(library, tmp_path):
    app, client, db = library
    context = app.state.context
    raw = SAMPLE.read_bytes()
    first = context.ingest_knowledge_markdown(SAMPLE.name, raw.decode("utf-8-sig"), original_source=(SAMPLE.name, raw))
    revised = raw + "\n\n删除恢复联调：保留第二版真实原件。\n".encode()
    second = context.ingest_knowledge_markdown(SAMPLE.name, revised.decode("utf-8-sig"),
                 original_source=(SAMPLE.name, revised), version_of_document_id=first["document_id"], expected_version_id=first["version_id"])
    doc = first["document_id"]
    path = f"/api/library/knowledge_base/{doc}"
    assert client.delete(path, params={"expected_version_id": first["version_id"]}).status_code == 409
    assert context.catalog.get(doc).lifecycle == "active"
    params = {"expected_version_id": second["version_id"]}
    response = client.delete(path, params=params)
    assert response.status_code == 200, response.text
    assert response.json()["affected_versions"] == 2 and response.json()["cloud_deleted"] is False
    assert client.get("/api/files").json()["total"] == 0
    trash = client.get("/api/files", params={"deleted": "true"}).json()
    assert trash["total"] == 1 and trash["items"][0]["deleted"] is True
    assert len(trash["items"][0]["versions"]) == 2
    deleted_at = context.catalog.get(doc).deleted_at
    assert client.delete(path, params=params).status_code == 200
    assert context.catalog.get(doc).deleted_at == deleted_at
    for version in (first["version_id"], second["version_id"]):
        assert client.get(f"{path}/{version}").status_code == 404
    assert client.post(path + "/restore", params={"expected_version_id": first["version_id"]}).status_code == 409

    restarted = TestClient(create_app(tmp_path / "must-not-exist", db, ROOT / ".env"))
    assert restarted.get("/api/files?deleted=true").json()["total"] == 1
    restored = restarted.post(path + "/restore", params=params)
    assert restored.status_code == 200, restored.text
    assert restored.json()["published"] is False
    assert restarted.get("/api/files?deleted=true").json()["total"] == 0
    assert restarted.get("/api/files").json()["total"] == 1
    record = context.catalog.get(doc)
    assert record.version == 2 and len(context.catalog.list_versions(doc)) == 2
    assert record.metadata["maintenance_gate"] == "blocked"
    assert record.metadata["maintenance_needs_scan"] is True
    for result, original in ((first, raw), (second, revised)):
        assert restarted.get(f"{path}/{result['version_id']}/original").content == original


def test_delete_scope_origin_and_required_confirmation(library):
    app, client, _ = library
    raw = SAMPLE.read_bytes()
    first = app.state.context.ingest_knowledge_markdown(SAMPLE.name, raw.decode("utf-8-sig"), original_source=(SAMPLE.name, raw))
    # Explicitly independent intake of another genuine article, using the same display filename.
    other = next(Path(r"D:\notes_fosho\知识库文档\测试文档").glob("*.md"))
    second = app.state.context.ingest_knowledge_markdown(SAMPLE.name, other.read_text(encoding="utf-8-sig"),
               original_source=(SAMPLE.name, other.read_bytes()), independent=True)
    path = f"/api/library/knowledge_base/{first['document_id']}"
    params = {"expected_version_id": first["version_id"]}
    assert client.delete(path, params=params, headers={"origin": "https://other.example"}).status_code == 403
    assert client.delete(path).status_code == 422
    assert client.delete("/api/library/unknown/doc", params=params).status_code == 400
    assert client.delete("/api/library/knowledge_base/missing", params=params).status_code == 404
    assert client.get("/api/files").json()["total"] == 2
    assert client.delete(path, params=params).status_code == 200
    items = client.get("/api/files").json()["items"]
    assert len(items) == 1 and items[0]["document_id"] == second["document_id"]
    assert app.state.context.catalog.get(second["document_id"]).version == 1
