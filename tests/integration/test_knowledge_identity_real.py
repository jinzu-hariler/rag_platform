"""Version identity acceptance with the user's actual conflicting IAB documents.

No substitute parsers or cloud clients. Default checks use genuine stored originals
without external writes. The opt-in case calls the real extraction service through
the upload API, then performs the real health scan in the isolated database.
"""
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.document_identity import content_fingerprint
from rag_agent.document_identity import IdentityChoiceRequired
from rag_agent.knowledge_health import recall_body_reviews
from rag_agent.workflow import process_changed_documents
from web.screen import _ScanAgent, create_app

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = Path(r"D:\notes_fosho\知识库文档\测试文档")
OTHER = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md")
PEACE_MOON = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\中文品牌案例_中国平安中秋《同一片月光》项目_26-10-13_43.md")
PEACE_MOON_REWRITE = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\中文品牌案例_中国平安中秋项目以月光传递平安_26-10-13_43.md")


@pytest.fixture
def identity(tmp_path, monkeypatch):
    originals = list(SAMPLES.glob("*26-09-22 - 副本.md"))
    revisions = list(SAMPLES.glob("*测试版本v2.0.md"))
    samples = originals + revisions
    if len(originals) != 1 or len(revisions) != 1:
        pytest.skip("Requires the user's two actual conflicting test files")
    app = create_app(tmp_path / "no-source-folder", tmp_path / "platform.sqlite3", ROOT / ".env")
    monkeypatch.setenv("TOS_ACCESS_KEY", "")
    monkeypatch.setenv("TOS_SECRET_KEY", "")
    return app, TestClient(app), samples


def test_all_five_real_files_stay_in_two_explicit_families(identity):
    app, client, _ = identity
    families = [sorted(SAMPLES.glob("=*.md")), sorted(SAMPLES.glob("知识库流程梳理*.md"))]
    assert [len(group) for group in families] == [3, 2], "Update the real five-file acceptance set explicitly"
    documents = []
    for sources in families:
        first = ingest(app, sources[0])
        documents.append(first["document_id"])
        for source in sources[1:]:
            response = upload(client, source, asynchronous=True, version_of_document_id=first["document_id"])
            assert response.status_code == 409, response.text
            candidates = response.json()["detail"]["candidates"]
            assert {item["document_id"] for item in candidates} == {first["document_id"]}
            head = app.state.context.catalog.current_version_id(first["document_id"])
            ingest(app, source, version_of_document_id=first["document_id"], expected_version_id=head)
    assert len(set(documents)) == 2
    assert [len(app.state.context.catalog.list_versions(doc)) for doc in documents] == [3, 2]
    assert client.get("/api/files").json()["total"] == 2
    # A stale page supplying an old target must not silently append an unrelated file.
    other = families[1][0]
    catalog = app.state.context.catalog
    catalog.soft_delete(documents[1])
    response = upload(client, other, asynchronous=True, version_of_document_id=documents[0])
    assert response.status_code == 409
    assert not next(item for item in response.json()["detail"]["candidates"] if item["document_id"] == documents[0])["can_append"]
    response = upload(client, other, asynchronous=True, version_of_document_id=documents[0],
                      expected_version_id=catalog.current_version_id(documents[0]))
    assert response.status_code == 400 and "修订关系" in response.text
    assert len(catalog.list_versions(documents[0])) == 3


def test_media_rejects_knowledge_target_before_queuing(identity):
    app, client, (source, _) = identity
    knowledge = ingest(app, source)
    pdf = next(SAMPLES.glob("*Proposal.pdf"))
    for suffix in ("", "/async"):
        response = client.post("/api/docflow/jobs" + suffix,
            files={"file": (pdf.name, pdf.read_bytes(), "application/pdf")},
            data={"target": "media", "version_of_document_id": knowledge["document_id"]})
        assert response.status_code == 400 and "不是可用的媒体文档" in response.text


def test_repair_real_mixed_history_preserves_bytes_and_old_downloads(identity):
    from rag_agent.identity_repair import split_mixed_chain
    app, client, (source, revised) = identity
    first = ingest(app, source)
    doc = first["document_id"]
    catalog = app.state.context.catalog
    sources = [source, revised, SAMPLES / "知识库流程梳理.md", SAMPLES / "知识库流程梳理 - 副本.md"]
    for source in sources[1:]:
        raw = source.read_bytes()
        catalog.assets.put(raw)
        record = catalog.get(doc)
        metadata = {**record.metadata, "knowledge_source_filename": source.name,
                    "knowledge_filename": source.name, "knowledge_source_sha256": hashlib.sha256(raw).hexdigest()}
        catalog.update(doc, raw.decode("utf-8-sig"), metadata=metadata, preserve_source=True)
    before = [(row["version_id"], catalog.read_version(row["version_id"])) for row in catalog.list_versions(doc)]
    planned = split_mixed_chain(catalog.database.location, doc, 3)
    assert len(catalog.list_versions(doc)) == 4  # A plan is read-only.
    repaired = split_mixed_chain(catalog.database.location, doc, 3, apply=True)
    assert planned == repaired
    assert client.get("/api/files").json()["total"] == 2
    assert len(catalog.list_versions(doc)) == 2
    new_doc = repaired["new_document_id"]
    assert len(catalog.list_versions(new_doc)) == 2
    assert catalog.get(new_doc).metadata["parent_version_id"] == f"{new_doc}:v1"
    assert catalog.get(doc).version == 4  # Stable published suffix IDs are not renumbered.
    for old_version, body in before:
        base = f"/api/library/knowledge_base/{doc}/{old_version}"
        response = client.get(base)
        assert response.status_code == 200, response.text
        assert client.get(base + "/text").content == body.encode()
        expected = sources[int(old_version.rsplit('v', 1)[1]) - 1].read_bytes()
        assert client.get(base + "/original").content == expected
    with catalog.database.connect() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert catalog.get(new_doc).metadata["maintenance_gate"] == "blocked"
    assert catalog.get(doc).metadata["maintenance_gate"] == "blocked"


def ingest(app, source, **kwargs):
    raw = source.read_bytes()
    return app.state.context.ingest_knowledge_markdown(source.name, raw.decode("utf-8-sig"),
                                                       original_source=(source.name, raw), **kwargs)


def upload(client, source, *, filename=None, asynchronous=False, **fields):
    return client.post("/api/docflow/jobs" + ("/async" if asynchronous else ""),
                       files={"file": (filename or source.name, source.read_bytes(), "text/markdown")},
                       data={"target": "knowledge_base", **fields})


def wait_upload(client, response):
    assert response.status_code in {201, 202}, response.text
    job = response.json()
    until = time.monotonic() + 90
    while job["status"] in {"queued", "running"} and time.monotonic() < until:
        time.sleep(.2)
        job = client.get(f"/api/docflow/jobs/{job['job_id']}").json()
    assert job["status"] == "completed", job
    return job["result"]


def test_exact_and_renamed_uploads_reuse_without_resetting_health(identity):
    app, client, (source, _) = identity
    first = ingest(app, source)
    catalog = app.state.context.catalog
    record = catalog.get(first["document_id"])
    approved = {**record.metadata, "maintenance_gate": "ready", "maintenance_status": "normal"}
    catalog.update_metadata(record.doc_id, approved)
    for filename, fields in ((source.name, {}), ("改名但内容相同.md", {}),
                             (source.name, {"version_of_document_id": record.doc_id})):
        response = upload(client, source, filename=filename, asynchronous=True, **fields)
        reused = wait_upload(client, response)
        assert reused["version_id"] == first["version_id"]
        assert reused["created_new_version"] is False
        assert reused["reused_existing_version"] is True
        assert catalog.get(record.doc_id).metadata == approved
    assert len(catalog.list_versions(record.doc_id)) == 1
    with catalog.database.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM document_uploads").fetchone()["n"] == 4
    assert client.get("/api/files").json()["total"] == 1


def test_reupload_after_soft_delete_restores_same_document_and_rechecks(identity):
    app, client, (source, _) = identity
    first = ingest(app, source)
    catalog = app.state.context.catalog
    catalog.soft_delete(first["document_id"], expected_version_id=first["version_id"])

    response = upload(client, source, asynchronous=True)
    restored = wait_upload(client, response)

    record = catalog.get(first["document_id"])
    assert restored["document_id"] == first["document_id"]
    assert restored["version_id"] == first["version_id"]
    assert restored["reused_existing_version"] is True
    assert record.lifecycle == "active"
    assert record.metadata["maintenance_needs_scan"] is True
    assert record.metadata["maintenance_gate"] == "blocked"
    assert len(catalog.list_versions(first["document_id"])) == 1
    assert client.get("/api/files").json()["total"] == 1


def test_real_same_source_article_can_be_kept_independent(tmp_path, monkeypatch):
    if not PEACE_MOON.is_file() or not PEACE_MOON_REWRITE.is_file():
        pytest.skip("Requires the two actual China Ping An articles supplied by the user")
    app = create_app(tmp_path / "no-source-folder", tmp_path / "platform.sqlite3", ROOT / ".env")
    monkeypatch.setenv("TOS_ACCESS_KEY", "")
    monkeypatch.setenv("TOS_SECRET_KEY", "")
    client = TestClient(app)
    first = ingest(app, PEACE_MOON)
    response = upload(client, PEACE_MOON_REWRITE)
    assert response.status_code == 409, response.text
    candidate = next(
        item for item in response.json()["detail"]["candidates"]
        if item["document_id"] == first["document_id"]
    )
    assert candidate["can_append"] is False
    assert "核心摘要" in candidate["diff"] or "关键要点" in candidate["diff"]

    independent = upload(client, PEACE_MOON_REWRITE, knowledge_as_independent="true")
    assert independent.status_code == 201, independent.text
    assert independent.json()["document_id"] != first["document_id"]
    assert len(app.state.context.catalog.list()) == 2


def test_different_name_conflict_is_revision_candidate_and_confirmed_parent(identity):
    app, client, (original, revised) = identity
    first = ingest(app, original)
    doc = first["document_id"]
    response = upload(client, revised, asynchronous=True, version_of_document_id=doc)
    assert response.status_code == 409, response.text
    candidate = response.json()["detail"]["candidates"][0]
    assert candidate["document_id"] == doc
    assert candidate["score"] > .9
    assert "文章标题一致" in candidate["reasons"]
    assert "引用同一原文链接" in candidate["reasons"]
    assert "2026 年 9 月 22 日" in candidate["diff"]
    assert "2026 年 12 月 22 日" in candidate["diff"]
    assert len(app.state.context.catalog.list_versions(doc)) == 1
    second = ingest(app, revised, version_of_document_id=doc, expected_version_id=first["version_id"])
    assert second["version_number"] == 2 and second["document_id"] == doc
    catalog = app.state.context.catalog
    assert catalog.get(doc).metadata["parent_version_id"] == first["version_id"]
    assert catalog.get(doc).metadata["maintenance_gate"] == "blocked"
    for result, source in ((first, original), (second, revised)):
        base = f"/api/library/knowledge_base/{doc}/{result['version_id']}"
        manifest = client.get(base).json()
        assert manifest["assets"][0]["filename"] == source.name
        assert client.get(base + "/original").content == source.read_bytes()
    assert recall_body_reviews(catalog, app.state.context.store, catalog.get(doc), catalog.read(doc)) == 1
    reviews = app.state.context.store.pending_review_details(limit=100)
    assert len(reviews) == 1
    assert reviews[0]["new_doc_id"] == reviews[0]["old_doc_id"] == doc
    assert reviews[0]["new_version_id"] != reviews[0]["old_version_id"]
    # Re-upload of an old version is NOT an implicit rollback.
    reused = upload(client, original).json()
    assert reused["version_id"] == first["version_id"] and reused["is_current"] is False
    assert catalog.get(doc).version == 2
    assert upload(client, original, version_of_document_id=doc, expected_version_id=first["version_id"]).status_code == 409


def test_same_filename_does_not_force_unrelated_documents_together(identity):
    app, client, (source, _) = identity
    if not OTHER.is_file():
        pytest.skip("Requires actual independent SChain article")
    first = ingest(app, source)
    other = OTHER.read_bytes()
    response = upload(client, OTHER, filename=source.name, asynchronous=True)
    assert response.status_code == 409
    assert not response.json()["detail"]["candidates"][0]["can_append"]
    second = app.state.context.ingest_knowledge_markdown(source.name, other.decode("utf-8-sig"),
                            original_source=(source.name, other), independent=True)
    assert second["document_id"] != first["document_id"]
    assert second["version_number"] == 1
    assert client.get("/api/files").json()["total"] == 2


def test_legacy_duplicate_versions_are_marked_not_deleted(identity):
    app, client, (source, _) = identity
    first = ingest(app, source)
    catalog = app.state.context.catalog
    raw = source.read_bytes().decode("utf-8-sig")
    # Reproduce the old defect through its actual forced-version storage path.
    for _ in range(2):
        record = catalog.get(first["document_id"])
        catalog.update(record.doc_id, raw, metadata=record.metadata, force_version=True, preserve_source=True)
    reused = upload(client, source).json()
    assert reused["version_number"] == 3 and reused["reused_existing_version"]
    group = client.get("/api/files").json()["items"][0]
    assert len(group["versions"]) == 3 and group["distinct_content_count"] == 1
    assert [item["duplicate_of_version_number"] for item in group["versions"]] == [1, 1, None]
    assert len(catalog.list_versions(record.doc_id)) == 3


def test_concurrent_renamed_duplicates_create_only_one_version(identity):
    app, _, (source, _) = identity
    raw = source.read_bytes()
    def submit(number):
        name = f"并发上传-{number}.md"
        return app.state.context.ingest_knowledge_markdown(name, raw.decode("utf-8-sig"), original_source=(name, raw))
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, range(3)))
    assert len({item["version_id"] for item in results}) == 1
    assert len(app.state.context.catalog.list(lifecycle="active")) == 1
    assert sum(item["created_new_version"] for item in results) == 1


@pytest.mark.parametrize("independent", [False, True], ids=["append-version", "independent-document"])
def test_async_race_keeps_identity_choice_and_resumes_from_database(identity, independent):
    from rag_agent.document_identity import _INTAKE_LOCK
    from web.processing_runs import ProcessingRuns

    app, client, (source, revised) = identity
    # Hold the real intake lock until the second upload passed the HTTP preflight.
    # Seed the first real document before allowing the worker to recheck identity.
    with _INTAKE_LOCK:
        response = upload(client, revised, asynchronous=True)
        assert response.status_code == 202, response.text
        first = ingest(app, source)
    job_id = response.json()["job_id"]
    until = time.monotonic() + 20
    while time.monotonic() < until:
        job = client.get(f"/api/docflow/jobs/{job_id}").json()
        if job["status"] not in {"queued", "running"}:
            break
        time.sleep(.05)
    assert job["status"] == "waiting_identity", job
    assert job["error"] is None
    candidate = next(item for item in job["identity_choice"]["candidates"]
                     if item["document_id"] == first["document_id"])
    assert candidate["diff"] and candidate["can_append"]
    assert app.state.context.catalog.assets.read(job["source_asset"]) == revised.read_bytes()
    assert len(app.state.context.catalog.list()) == 1
    # Reopening the durable task store preserves the pending decision.
    assert ProcessingRuns(app.state.context.catalog.database).get(job_id) == job
    decision = ({"independent": True} if independent else
                {"document_id": first["document_id"], "expected_version_id": first["version_id"]})
    invalid = client.post(f"/api/docflow/jobs/{job_id}/resolve", json={})
    assert invalid.status_code == 400
    if os.environ.get("DOCFLOW_IDENTITY_LIVE") != "1":
        return
    continued = client.post(f"/api/docflow/jobs/{job_id}/resolve", json=decision)
    result = wait_upload(client, continued)
    assert (result["document_id"] != first["document_id"]) == independent
    assert result["version_number"] == (1 if independent else 2)
    assert result["processing"]["extraction"]["status"] == "succeeded"
    assert client.get(f"/api/docflow/jobs/{job_id}").json()["status"] == "continued"
    repeated = client.post(f"/api/docflow/jobs/{job_id}/resolve", json=decision)
    assert repeated.json() == continued.json()
    assert len(app.state.context.catalog.list()) == (2 if independent else 1)


def test_json_metadata_changes_are_not_swallowed_as_duplicates(identity):
    _, _, (source, revised) = identity
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    before = json.dumps(payload, ensure_ascii=False)
    payload["date"] = "26-12-22"
    assert content_fingerprint(before) != content_fingerprint(json.dumps(payload, ensure_ascii=False))
    assert content_fingerprint(source.read_text(encoding="utf-8-sig")) != content_fingerprint(revised.read_text(encoding="utf-8-sig"))


def test_real_json_reformat_reuses_but_date_metadata_change_stays_independent(identity):
    app, _, (source, _) = identity
    first = ingest(app, source)
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    formatted = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).replace("\n", "\r\n")
    repeated = app.state.context.ingest_knowledge_markdown("不同排版.md", formatted,
                                                          original_source=("不同排版.md", formatted.encode()))
    assert repeated["version_id"] == first["version_id"] and repeated["reused_existing_version"]
    payload["date"] = "26-12-22"
    changed = json.dumps(payload, ensure_ascii=False)
    with pytest.raises(IdentityChoiceRequired):
        app.state.context.ingest_knowledge_markdown("仅元数据日期修改.md", changed)
    distinct = app.state.context.ingest_knowledge_markdown("仅元数据日期修改.md", changed, independent=True)
    assert distinct["document_id"] != first["document_id"] and distinct["version_number"] == 1
    assert app.state.context.catalog.get(first["document_id"]).version == 1


def test_real_similar_upload_requires_choice_before_accepting(identity, monkeypatch):
    app, client, (source, revised) = identity
    monkeypatch.setenv("OPENAI_API_KEY", "")
    first = ingest(app, source)
    response = upload(client, revised, asynchronous=True)
    assert response.status_code == 409, response.text
    candidate = response.json()["detail"]["candidates"][0]
    assert candidate["document_id"] == first["document_id"]
    assert candidate["numeric_difference"] and candidate["diff"]
    assert app.state.context.catalog.get(first["document_id"]).version == 1
    second = ingest(app, revised, independent=True)
    assert second["document_id"] != first["document_id"] and second["version_number"] == 1


@pytest.mark.parametrize("fast_markdown", [True, False], ids=["standard-markdown", "generic"])
def test_real_parent_date_diff_survives_cross_document_duplicate(identity, fast_markdown):
    app, _, (source, revised) = identity
    context = app.state.context
    catalog = context.catalog
    # Preserve the actual revised article body, but store the other source with a different wrapper.
    payload = json.loads(revised.read_text(encoding="utf-8-sig"))
    payload["category"] += "（独立来源）"
    copy = context.ingest_knowledge_markdown("独立来源.md", json.dumps(payload, ensure_ascii=False))
    first = ingest(app, source, independent=True)
    second = ingest(app, revised, version_of_document_id=first["document_id"], expected_version_id=first["version_id"])
    doc = second["document_id"]
    with catalog.database.connect() as db:
        db.execute("UPDATE documents SET created_at = ? WHERE doc_id = ?", ("2025-01-01T00:00:00+00:00", copy["document_id"]))
    if fast_markdown:
        process_changed_documents(catalog, context.store, _ScanAgent(context.env_file), document_ids={doc},
                                  fast_markdown=True, reconcile_relations=False)
        assert catalog.get(doc).metadata["maintenance_gate"] == "pending_review"
    else:
        assert recall_body_reviews(catalog, context.store, catalog.get(doc), catalog.read(doc)) == 1
    assert catalog.get(doc).metadata["article_duplicate_version"] == 2
    reviews = context.store.pending_review_details(limit=100)
    assert len(reviews) == 1
    assert reviews[0]["new_version_id"] == second["version_id"] and reviews[0]["old_version_id"] == first["version_id"]
    assert "2026 年 12 月 22 日" in reviews[0]["new_quote"]
    assert "2026 年 9 月 22 日" in reviews[0]["old_quote"]


def test_deleted_document_reupload_restores_identity_and_provenance_can_expire(identity):
    from datetime import datetime, timedelta, timezone
    app, _, (source, _) = identity
    first = ingest(app, source)
    catalog = app.state.context.catalog
    catalog.soft_delete(first["document_id"])
    replacement = ingest(app, source)
    assert replacement["document_id"] == first["document_id"] and replacement["version_number"] == 1
    assert catalog.get(first["document_id"]).metadata["maintenance_needs_scan"] is True
    catalog.soft_delete(first["document_id"])
    assert catalog.purge_deleted(now=datetime.now(timezone.utc) + timedelta(days=40)) == 1
    assert len(catalog.list()) == 0


@pytest.mark.skipif(os.environ.get("DOCFLOW_IDENTITY_LIVE") != "1", reason="Opt-in real extraction and health services")
def test_real_api_revision_preflight_without_health_scan(identity):
    app, client, (source, revised) = identity
    first = wait_upload(client, upload(client, source, asynchronous=True))
    assert first["processing"]["extraction"]["status"] == "succeeded", first
    assert first["health_check"]["decision"] == "clear"
    assert first["health_check"]["scan_run_id"] is None
    assert app.state.context.scan_state()["run_id"] is None
    assert app.state.context.catalog.get(first["document_id"]).metadata["maintenance_gate"] == "ready"
    choice = upload(client, revised, asynchronous=True, version_of_document_id=first["document_id"])
    assert choice.status_code == 409, choice.text
    candidate = choice.json()["detail"]["candidates"][0]
    second = wait_upload(client, upload(client, revised, asynchronous=True,
                         version_of_document_id=candidate["document_id"], expected_version_id=candidate["version_id"]))
    assert second["processing"]["extraction"]["status"] == "succeeded", second
    assert second["document_id"] == first["document_id"] and second["version_number"] == 2
    record = app.state.context.catalog.get(first["document_id"])
    assert second["health_check"]["pending_review_count"] >= 1
    assert second["health_check"]["scan_run_id"] is None
    assert app.state.context.scan_state()["run_id"] is None
    assert record.metadata["maintenance_status"] == "pending_review"
    assert record.metadata["maintenance_gate"] != "ready"
    assert app.state.context.visible_conflict_reviews()
    before = record.metadata
    for _ in range(3):
        repeated = wait_upload(client, upload(client, revised, asynchronous=True))
        assert repeated["version_id"] == second["version_id"] and not repeated["created_new_version"]
    assert app.state.context.catalog.get(record.doc_id).metadata == before
    assert len(app.state.context.catalog.list_versions(record.doc_id)) == 2
    # Deletion/recovery must not revive the first revision's historical facts.
    claims = app.state.context.store.list_claims(doc_id=record.doc_id)
    historical = {item.claim_id for item in claims if item.version_id == first["version_id"] and item.lifecycle_status == "historical"}
    assert historical, "The real extractor must provide historical facts for this recovery check"
    path = f"/api/library/knowledge_base/{record.doc_id}"
    params = {"expected_version_id": second["version_id"]}
    assert client.delete(path, params=params).status_code == 200
    assert client.post(path + "/restore", params=params).status_code == 200
    restored_claims = app.state.context.store.list_claims(doc_id=record.doc_id)
    assert all(item.lifecycle_status == "historical" for item in restored_claims if item.claim_id in historical)
    assert len(app.state.context.catalog.list_versions(record.doc_id)) == 2
    assert app.state.context.catalog.get(record.doc_id).metadata["maintenance_gate"] == "blocked"
