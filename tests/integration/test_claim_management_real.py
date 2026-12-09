"""Claim CRUD against a real Markdown source and isolated SQLite, without mocks."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.catalog import utc_now
from rag_agent.maintenance import MaintenancePipeline
from web.screen import _ScanAgent, create_app

ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge\广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md")


@pytest.fixture
def ledger(tmp_path):
    assert SOURCE.is_file(), "Acceptance requires the real SChain knowledge document"
    content = SOURCE.read_text(encoding="utf-8-sig")
    app = create_app(tmp_path / "source", tmp_path / "platform.sqlite3", ROOT / ".env")
    catalog = app.state.context.catalog
    ingested = app.state.context.ingest_knowledge_markdown(SOURCE.name, content, original_source=(SOURCE.name, SOURCE.read_bytes()))
    doc = catalog.get(ingested["document_id"])
    quote = next(line[2:] for line in content.splitlines() if line.startswith("- SChain 是"))
    payload = dict(doc_id=doc.doc_id, version_id=f"{doc.doc_id}:v1", subject="SChain", predicate="记录",
                   object="参与该次展示销售的实体", quote=quote, reason="核对真实文档补录事实")
    # No lifespan: automatic publishing and cleanup are outside this acceptance.
    with_client = TestClient(app)
    yield app, with_client, payload
    with_client.close()


def create(client, payload):
    response = client.post("/api/claims", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_crud_audit_and_source_unchanged(ledger):
    app, client, payload = ledger
    catalog = app.state.context.catalog
    doc_before = catalog.get(payload["doc_id"])
    source_before = catalog.read_version(payload["version_id"])
    original_sha256 = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    original_url = f'/api/library/knowledge_base/{payload["doc_id"]}/{payload["version_id"]}/original'
    assert client.get(original_url).content == SOURCE.read_bytes()
    created = create(client, payload)
    claim = created["claim"]
    url = f'/api/claims/{claim["claim_id"]}'
    assert created["source_content"] == source_before
    assert claim["verification_status"] == "unverified"
    assert client.post("/api/claims", json=payload).status_code == 409
    search = client.get("/api/claims", params={"search": SOURCE.name, "page_size": 1}).json()
    assert search["total"] == 1 and search["items"][0]["claim_id"] == claim["claim_id"]
    assert search["items"][0]["document_lifecycle"] == "active"
    assert client.get("/api/claims?lifecycle_status=bad").status_code == 400
    edited = client.put(url, json={**payload, "object": "广告系统、卖家 ID 和是否参与支付流程",
                                   "expected_revision": claim["revision"], "reason": "补全原文中的实体字段"})
    assert edited.status_code == 200, edited.text
    changed = edited.json()["claim"]
    assert changed["claim_id"] == claim["claim_id"] and changed["revision"] != claim["revision"]
    assert client.put(url, json={**payload, "expected_revision": claim["revision"]}).status_code == 409
    removed = client.request("DELETE", url, json={"expected_revision": changed["revision"], "reason": "删除重复补录"})
    assert removed.status_code == 200, removed.text
    deleted = removed.json()
    assert deleted["can_restore"]
    assert client.get("/api/claims").json()["total"] == 0
    assert client.get("/api/claims?verification_status=unverified").json()["total"] == 0
    assert client.get("/api/claims?lifecycle_status=retracted").json()["total"] == 1
    restored = client.post(url + "/restore", json={"expected_revision": deleted["claim"]["revision"], "reason": "恢复原文声明"})
    assert restored.status_code == 200, restored.text
    assert restored.json()["claim"]["verification_status"] == "unverified"
    assert [row["action"] for row in restored.json()["history"]] == ["restore", "delete", "update", "create"]
    assert restored.json()["history"][2]["before"]["object"] == payload["object"]
    assert catalog.read_version(payload["version_id"]) == source_before
    after = catalog.get(payload["doc_id"])
    assert (after.content_hash, after.version) == (doc_before.content_hash, doc_before.version)
    assert after.metadata["maintenance_needs_scan"] and after.metadata["maintenance_gate"] == "blocked"
    assert len(catalog.list_versions(after.doc_id)) == 1
    assert hashlib.sha256(SOURCE.read_bytes()).hexdigest() == original_sha256
    assert hashlib.sha256(client.get(original_url).content).hexdigest() == original_sha256
    # Reopening the application keeps manual changes and audit history.
    reopened = create_app(catalog.root, catalog.database.location, ROOT / ".env")
    assert TestClient(reopened).get(url).json()["history"] == restored.json()["history"]


@pytest.mark.parametrize("changes", [
    {"quote": "这段话不在真实原文中"}, {"subject": " "}, {"reason": " "},
    {"valid_from": "2026-12-10", "valid_to": "2026-12-01"}, {"claim_type": "bad"},
])
def test_invalid_content_never_enters_ledger(ledger, changes):
    _, client, payload = ledger
    response = client.post("/api/claims", json={**payload, **changes})
    assert response.status_code in {400, 422}, response.text
    assert client.get("/api/claims").json()["total"] == 0


def test_conflict_invalidation_and_rescan_preserves_manual_changes(ledger):
    app, client, payload = ledger
    store = app.state.context.store
    catalog = app.state.context.catalog
    first = create(client, payload)["claim"]
    peer_doc = catalog.create("SChain原文独立来源.md", SOURCE.read_text(encoding="utf-8-sig"))
    peer = create(client, {**payload, "doc_id": peer_doc.doc_id, "version_id": f"{peer_doc.doc_id}:v1"})["claim"]
    for row in (first, peer):
        store.mark_extracted(row["version_id"], 1, utc_now())
    store.add_relation(first["claim_id"], peer["claim_id"], "contradicts", .9, "需要人工核对相同原文的解释")
    with store.database.connect() as conn:
        conn.execute("UPDATE claims SET verification_status = 'contested'")
        conn.execute("""INSERT INTO review_tasks(task_id, task_type, claim_id, other_claim_id, proposed_relation,
                        confidence, reason, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     ("review-real", "relation", first["claim_id"], peer["claim_id"], "contradicts", .9,
                      "核对相同文档声明的既有待审任务", "pending", utc_now()))
    url = f'/api/claims/{first["claim_id"]}'
    current = client.get(url).json()["claim"]
    removed = client.request("DELETE", url, json={"reason": "移除不需要的声明", "expected_revision": current["revision"]})
    assert removed.status_code == 200, removed.text
    assert not store.relations_for(peer["claim_id"])
    assert client.get(f'/api/claims/{peer["claim_id"]}').json()["claim"]["verification_status"] == "unverified"
    assert not store.pending_review_claim_ids()
    assert removed.json()["history"][0]["invalidated"]["relations"]
    assert catalog.get(peer_doc.doc_id).metadata["maintenance_gate"] == "blocked"
    # Invoke the actual rescan extraction path, with the genuine lazy model client.
    # Persisted extraction means it should reuse the edited ledger without a model call.
    pipeline = MaintenancePipeline(catalog, store, _ScanAgent(ROOT / ".env"))
    record = catalog.get(payload["doc_id"])
    assert pipeline._extract_markdown_claims(record, payload["version_id"], catalog.read_version(payload["version_id"]), {}) == []
    assert client.get("/api/claims", params={"doc_id": record.doc_id}).json()["total"] == 0
    with store.database.connect() as conn:
        assert conn.execute("SELECT claim_count FROM claim_extractions WHERE version_id = ?", (payload["version_id"],)).fetchone()["claim_count"] == 0


def test_concurrent_edits_same_revision_one_wins(ledger):
    _, client, payload = ledger
    row = create(client, payload)["claim"]
    url = f'/api/claims/{row["claim_id"]}'
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda note: client.put(url, json={**payload, "notes": note, "expected_revision": row["revision"]}), ["核对一", "核对二"]))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert len(client.get(url).json()["history"]) == 2


@pytest.mark.parametrize("extracted", [False, True])
@pytest.mark.parametrize("deleted", [False, True])
def test_generic_scan_preserves_manual_ledger_outside_configured_domain(ledger, monkeypatch, extracted, deleted):
    app, client, payload = ledger
    # A real configuration change must not undo the user's maintenance decisions.
    monkeypatch.setenv("RAG_DOMAIN_KEYWORDS", "只验收一个与原文无关的限定领域")
    catalog, store = app.state.context.catalog, app.state.context.store
    row = create(client, payload)["claim"]
    url = f'/api/claims/{row["claim_id"]}'
    if deleted:
        response = client.request("DELETE", url, json={"reason": "保留人工删除结论", "expected_revision": row["revision"]})
        assert response.status_code == 200
    if extracted:
        store.mark_extracted(payload["version_id"], 0 if deleted else 1, utc_now())
    before = client.get(url).json()
    assert store.audit_claim_quality(catalog)["retracted"] == 0
    pipeline = MaintenancePipeline(catalog, store, _ScanAgent(ROOT / ".env"))
    for _ in range(2):
        pipeline.extract_document(payload["doc_id"], skip_relations=True)
        assert client.get(url).json() == before
        assert client.get("/api/claims").json()["total"] == (0 if deleted else 1)
    with store.database.connect() as connection:
        count = connection.execute("SELECT claim_count FROM claim_extractions WHERE version_id = ?", (payload["version_id"],)).fetchone()
        assert count["claim_count"] == (0 if deleted else 1)


def test_source_version_and_origin_checks(ledger):
    app, client, payload = ledger
    assert client.post("/api/claims", json=payload, headers={"Origin": "https://foreign.example"}).status_code == 403
    assert client.get("/api/claims/not-exist").status_code == 404
    catalog = app.state.context.catalog
    # Genuine existing source with a new stored version; old version must not receive a new statement.
    catalog.update(payload["doc_id"], catalog.read_version(payload["version_id"]), force_version=True)
    assert client.post("/api/claims", json=payload).status_code == 409
    assert client.post("/api/claims", json={**payload, "version_id": "missing:v1"}).status_code == 404


def test_actual_source_statements_paginate_and_verified_edit_resets(ledger):
    app, client, payload = ledger
    from rag_agent.maintenance import _fallback_source_unit_claim, _knowledge_core_units
    units = _knowledge_core_units(SOURCE.read_text(encoding="utf-8-sig"))
    assert len(units) >= 5
    ids = set()
    for unit in units:
        statement = _fallback_source_unit_claim(unit, {}, SOURCE.name)
        data = create(client, {**payload, **{key: statement[key] for key in ("subject", "predicate", "object", "quote")}})
        ids.add(data["claim"]["claim_id"])
    pages = [client.get("/api/claims", params={"page_size": 2, "page": page}).json() for page in range(1, (len(ids) + 1) // 2 + 1)]
    actual = [row["claim_id"] for page in pages for row in page["items"]]
    assert len(actual) == len(ids) and set(actual) == ids
    url = f'/api/claims/{actual[0]}'
    with app.state.context.store.database.connect() as conn:
        conn.execute("UPDATE claims SET verification_status = 'verified' WHERE claim_id = ?", (actual[0],))
    row = client.get(url).json()["claim"]
    changed = client.put(url, json={**row, "reason": "更新备注后重新核验", "notes": "已核对原文", "expected_revision": row["revision"]})
    assert changed.status_code == 200, changed.text
    assert changed.json()["claim"]["verification_status"] == "unverified"


def test_unified_library_filters_and_pages_with_real_documents(ledger):
    from datetime import datetime, timedelta, timezone
    app, client, payload = ledger
    catalog = app.state.context.catalog
    samples = sorted(Path(r"D:\notes_fosho\知识库文档\测试文档").glob("*.md"))
    assert len(samples) >= 5
    for source in samples:
        catalog.create(source.name, source.read_text(encoding="utf-8-sig"))
    all_files = client.get("/api/files", params={"page_size": 100}).json()
    assert all_files["total"] == len(samples) + 1 and all_files["database"] == "sqlite"
    expected = [row["id"] for row in all_files["items"]]
    actual = [row["id"] for page in range(1, (len(expected) + 1) // 2 + 1)
              for row in client.get("/api/files", params={"page_size": 2, "page": page}).json()["items"]]
    assert actual == expected and len(set(actual)) == len(expected)
    record = catalog.get(payload["doc_id"])
    catalog.update_metadata(record.doc_id, {**record.metadata, "maintenance_status": "conflict"})
    selected = client.get("/api/files", params={"kind": "knowledge_base", "health": "conflict", "search": "SChain"}).json()
    assert selected["total"] == 1 and selected["items"][0]["document_id"] == record.doc_id
    today = datetime.now(timezone.utc).date()
    assert client.get("/api/files", params={"created_from": today.isoformat(), "created_to": today.isoformat()}).json()["total"] == len(expected)
    tomorrow = today + timedelta(days=1)
    assert client.get("/api/files", params={"created_from": tomorrow.isoformat()}).json()["total"] == 0
    assert client.get("/api/files", params={"created_from": tomorrow.isoformat(), "created_to": today.isoformat()}).status_code == 400


@pytest.mark.skipif(os.environ.get("CLAIM_MANAGEMENT_LIVE") != "1", reason="Opt in to actual configured model extraction; no cloud publishing")
@pytest.mark.parametrize("scanner", ["knowledge_index", "generic"])
def test_live_first_extraction_keeps_manual_deletion(ledger, scanner):
    app, client, payload = ledger
    row = create(client, payload)["claim"]
    response = client.request("DELETE", f'/api/claims/{row["claim_id"]}', json={"reason": "抽取前删除人工补录", "expected_revision": row["revision"]})
    assert response.status_code == 200
    catalog, store = app.state.context.catalog, app.state.context.store
    assert not store.has_claims(payload["version_id"])
    pipeline = MaintenancePipeline(catalog, store, _ScanAgent(ROOT / ".env"))
    if scanner == "knowledge_index":
        result = pipeline.prepare_knowledge_index(payload["doc_id"])
        assert result["prepared"] and result["claim_count"] > 0
    else:
        result = pipeline.extract_document(payload["doc_id"], skip_relations=True)
        assert result["created"] > 0
    remaining = store.list_claims(doc_id=payload["doc_id"])
    assert all(claim.quote != payload["quote"] for claim in remaining)
    assert client.get(f'/api/claims/{row["claim_id"]}').json()["claim"]["lifecycle_status"] == "retracted"


def test_running_http_service_exposes_claim_crud(ledger):
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    app, _, payload = ledger
    # A real listening server with an isolated ledger; disable background cloud jobs.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(.05)
            assert server.started, "Isolated HTTP server did not start"
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                schema = client.get("/openapi.json").json()
                assert {"get", "put", "delete"} <= set(schema["paths"]["/api/claims/{claim_id}"])
                assert client.get("/").status_code == 200
                claim = create(client, payload)["claim"]
                url = f'/api/claims/{claim["claim_id"]}'
                edited = client.put(url, json={**payload, "notes": "真实 HTTP 入口验收", "expected_revision": claim["revision"]})
                assert edited.status_code == 200, edited.text
                removed = client.request("DELETE", url, json={"reason": "隔离库删除验收", "expected_revision": edited.json()["claim"]["revision"]})
                assert removed.status_code == 200, removed.text
                assert client.get("/api/claims").json()["total"] == 0
                restored = client.post(url + "/restore", json={"reason": "隔离库恢复验收", "expected_revision": removed.json()["claim"]["revision"]})
                assert restored.status_code == 200, restored.text
                assert client.get(url).json()["claim"]["notes"] == "真实 HTTP 入口验收"
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive(), "Isolated HTTP server did not stop"
