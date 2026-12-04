"""Real-file database storage checks. Live PDF processing is explicitly enabled."""
import hashlib
import io
import os
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.assets import AssetStore
from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.database import Database
from rag_agent.llm import load_env_file
from web.docflow import DocFlowProcessor
from web.docflow_store import DocFlowStore
from web.processing_runs import ProcessingRuns
from web.screen import create_app


ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md")
PDF = Path(r"D:\notes_fosho\媒体信息\【方案与资源推荐】爱尔兰_科技_to C_independent.ie tech_Anker Solix Proposal.pdf")


def test_real_knowledge_crud_versions_and_no_files(tmp_path):
    if not KNOWLEDGE.is_file():
        pytest.skip("Real knowledge source is unavailable")
    body = KNOWLEDGE.read_text(encoding="utf-8")
    source = tmp_path / "never-created"
    database = tmp_path / "platform.sqlite3"
    catalog = LocalDocumentCatalog(source, database)
    record = catalog.create(KNOWLEDGE.name, body)
    assert not source.exists()
    assert catalog.read(record.doc_id) == body
    catalog.update(record.doc_id, body + "\n")
    restarted = LocalDocumentCatalog(source, database)
    assert restarted.read(record.doc_id) == body + "\n"
    assert restarted.read_version(f"{record.doc_id}:v1") == body
    assert restarted.rollback(record.doc_id, 1).version == 3
    assert restarted.read(record.doc_id) == body
    restarted.soft_delete(record.doc_id)
    assert not restarted.list(lifecycle="active")
    assert restarted.restore(record.doc_id).version == 3
    assert not restarted.reconcile().missing
    assert not source.exists()


def test_real_binary_dedup_and_checksum(tmp_path):
    content = (ROOT / "tests/fixtures/tos-crud-original.txt").read_bytes()
    database = Database(tmp_path / "assets.sqlite3")
    assets = AssetStore(database)
    reference = assets.put(content)
    assert assets.put(content) == reference
    assert AssetStore(database).read(reference) == content
    with database.connect() as connection:
        assert connection.execute("SELECT count(*) AS n FROM file_assets").fetchone()["n"] == 1
        connection.execute("UPDATE file_assets SET content = ?", (b"corrupt",))
    with pytest.raises(ValueError, match="checksum"):
        assets.read(reference)


def test_database_run_restart_and_empty_api(tmp_path):
    db = tmp_path / "platform.sqlite3"
    app = create_app(tmp_path / "no-documents", db, ROOT / ".env")
    runs = ProcessingRuns(app.state.context.catalog.database)
    runs.create("completed", result={"saved": True})
    runs.update("completed", status="completed")
    runs.create("interrupted")
    restarted = create_app(tmp_path / "no-documents", db, ROOT / ".env")
    client = TestClient(restarted)
    assert client.get("/api/docflow/jobs/completed").json()["result"] == {"saved": True}
    assert client.get("/api/docflow/jobs/interrupted").json()["status"] == "failed"
    assert client.get("/api/files").json()["total"] == 0
    assert client.get("/api/docflow/records").json()["total"] == 0
    assert not (tmp_path / "no-documents").exists()


@pytest.mark.skipif(os.environ.get("DOCFLOW_DATABASE_LIVE") != "1", reason="Requires actual PDF and extraction services")
def test_real_pdf_ingest_edit_restart_download_rollback(tmp_path, monkeypatch):
    load_env_file(ROOT / ".env")
    # Real parsing and model calls; publishing is deliberately unconfigured in this isolated process.
    monkeypatch.setenv("TOS_ACCESS_KEY", "")
    monkeypatch.setenv("TOS_SECRET_KEY", "")
    db = tmp_path / "platform.sqlite3"
    output = tmp_path / "forbidden-output"
    processor = DocFlowProcessor(output_dir=output, store=DocFlowStore(str(db)))
    content = PDF.read_bytes()
    result = processor.process_bytes(content, PDF.name, target="media",
                                     media_id="acceptance:media",
                                     progress_callback=lambda event: print(event, flush=True))
    assert result["processing"]["extraction"]["status"] == "succeeded", result["processing"]
    document, version = result["document_id"], result["version_id"]
    for filename in (PDF.name, "相同媒体原件改名.pdf"):
        duplicate = processor.process_bytes(content, filename, target="media", version_of_document_id=document)
        assert duplicate["version_id"] == version and duplicate["reused_existing_version"]
        assert len(processor.store.list_versions(document)) == 1
    assert processor.read_original(hashlib.sha256(content).hexdigest()) == content

    def verify_package(version_id):
        package = processor.store.archive_for_version(document, version_id)
        with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as archive:
            member = next(m for m in archive.getmembers() if Path(m.name).name == PDF.name)
            assert archive.extractfile(member).read() == content
        return package

    original_package = verify_package(version)
    edited = processor.save_processed_markdown(document, version, result["processed_markdown"] + "\n")
    verify_package(edited["version_id"])
    rollback = processor.rollback_version(document, version)
    verify_package(rollback["version_id"])
    client = TestClient(create_app(tmp_path / "no-documents", db, ROOT / ".env"))
    response = client.get(f"/api/files/media/{document}/{version}/download")
    assert response.status_code == 200
    assert response.content == original_package
    job = processor.store.get_version(document, version)["job_id"]
    assert client.get(f"/api/docflow/jobs/{job}/archive").content == original_package
    assert len(client.get("/api/files").json()["items"][0]["versions"]) == 3
    for version_id in (version, edited["version_id"], rollback["version_id"]):
        base = f"/api/library/media/{document}/{version_id}"
        detail = client.get(base)
        assert detail.status_code == 200, detail.text
        assert detail.json()["assets"][0]["sha256"] == hashlib.sha256(content).hexdigest()
        assert detail.json()["assets"][2]["storage"] == "database"
        original = client.get(f"{base}/original?inline=true")
        assert original.content == content
        assert original.headers["content-type"] == "application/pdf"
        assert original.headers["content-disposition"].startswith("inline;")
        assert client.get(detail.json()["assets"][2]["download_url"]).content == verify_package(version_id)
    assert client.get(f"/api/library/media/{document}/missing").status_code == 404
    # Whole-file deletion, not just deletion of the displayed/current asset.
    path = f"/api/library/media/{document}"
    params = {"expected_version_id": rollback["version_id"]}
    assert client.delete(path, params={"expected_version_id": version}).status_code == 409
    deleted = client.delete(path, params=params)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["affected_versions"] == 3 and deleted.json()["cloud_deleted"] is False
    assert client.get("/api/files?kind=media").json()["total"] == 0, "Do not silently turn an old upload into the current document"
    assert len(client.get("/api/files?kind=media&deleted=true").json()["items"][0]["versions"]) == 3
    assert not processor.store.find_successful_document_by_hash(hashlib.sha256(content).hexdigest())
    assert client.get(f"/api/library/media/{document}/{version}").status_code == 404
    state = processor.store.record_state(document, rollback["version_id"])
    assert client.delete(path, params=params).json()["affected_versions"] == 0
    assert processor.store.record_state(document, rollback["version_id"]) == state
    assert client.post(path + "/restore", params={"expected_version_id": version}).status_code == 409
    restarted = TestClient(create_app(tmp_path / "no-documents", db, ROOT / ".env"))
    restored = restarted.post(path + "/restore", params=params)
    assert restored.status_code == 200, restored.text
    assert processor.store.media_publication(document) is None
    assert client.get("/api/files?deleted=true").json()["total"] == 0
    group = client.get("/api/files?kind=media").json()["items"][0]
    assert len(group["versions"]) == 3 and group["current"]["version_id"] == rollback["version_id"]
    assert all(item["record_state"] == "pending_review" for item in group["versions"])
    for version_id in (version, edited["version_id"], rollback["version_id"]):
        assert client.get(f"/api/library/media/{document}/{version_id}/original").content == content
        assert client.get(f"/api/files/media/{document}/{version_id}/download").content == verify_package(version_id)
    # Expired trash cannot be restored even before the lifecycle worker handles it.
    from datetime import datetime, timedelta, timezone
    assert client.delete(path, params=params).status_code == 200
    processor.store.set_record_state(document, rollback["version_id"], "deleted", reason=state["reason"],
                                     purge_after=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    assert client.post(path + "/restore", params=params).status_code == 409
    assert not output.exists()
    assert {p.name for p in tmp_path.iterdir()} <= {"platform.sqlite3", "platform.sqlite3-wal", "platform.sqlite3-shm"}
