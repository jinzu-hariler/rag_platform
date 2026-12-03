"""Exercise media-info delivery with real PDF, MinerU, LLM and SQLite.

Run with DOCFLOW_MEDIA_INFO_LIVE=1. TOS credentials are blank only in this
test process, so the real upload methods take their unconfigured branch.
"""
import hashlib
import copy
import json
import os
import shutil
import sqlite3
import tarfile
from pathlib import Path

import pytest

from rag_agent.llm import load_env_file
from web.docflow import DocFlowError, DocFlowProcessor
from web.docflow_store import DocFlowStore
from web.media_info import MEDIA_INFO_FIELDS


ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(r"D:\notes_fosho\媒体信息\(Q2 '26) Marie Claire UK - Voucher Media Deck.pdf")
LEGACY_DOCUMENT = "doc_0ca6709da5b2fa87710efd2d123b04e0"
LEGACY_VERSION = "version_42db9b45da740b80a81807e3c11fc22f"
pytestmark = pytest.mark.skipif(
    os.environ.get("DOCFLOW_MEDIA_INFO_LIVE") != "1", reason="Requires real PDF and live extraction services",
)


def archive_payload(path, original):
    with tarfile.open(path, "r:gz") as archive:
        members = {Path(item.name).name: item for item in archive.getmembers() if item.isfile()}
        assert archive.extractfile(members[SOURCE.name]).read() == original
        return json.load(archive.extractfile(members["补充.json"]))


@pytest.fixture(scope="module")
def processed(tmp_path_factory):
    load_env_file(ROOT / ".env")
    previous = {key: os.environ.get(key) for key in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY")}
    os.environ.update(TOS_ACCESS_KEY="", TOS_SECRET_KEY="")
    try:
        folder = tmp_path_factory.mktemp("media-info-real")
        store = DocFlowStore(str(folder / "docflow.sqlite3"))
        processor = DocFlowProcessor(folder / "output", store=store)
        original = SOURCE.read_bytes()
        result = processor.process_bytes(
            original, SOURCE.name, target="media",
            progress_callback=lambda event: print(json.dumps({"progress": event}, ensure_ascii=False), flush=True),
        )
        assert result["processing"]["extraction"]["status"] == "succeeded", result["processing"]["extraction"]
        assert result["processing"]["extraction"]["method"].startswith("mineru+")
        print(json.dumps({"output": str(folder), "media_info": result["supplement_json"].get("media_info")}, ensure_ascii=False), flush=True)
        yield processor, store, result, original
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_pdf_extraction_database_and_archive(processed):
    processor, store, result, original = processed
    snapshot = store.get_version(result["document_id"], result["version_id"])
    payload = snapshot["supplement_json"]
    info = payload["media_info"]
    assert set(info) == set(MEDIA_INFO_FIELDS)
    assert "marie claire" in info["media"].casefold()
    assert info["description"] or info["Demographics"]
    assert sum(value is not None for value in info.values()) >= 3
    assert info["Discount"] is info["shelf_status"] is info["featured_brands"] is None
    assert payload["media_placement_info"]
    assert all(row["media_name"] == info["media"] for row in payload["media_placement_info"])
    assert archive_payload(result["archive_path"], original) == payload
    assert DocFlowStore(store.database_url).get_version(result["document_id"], result["version_id"])["supplement_json"] == payload
    processor._validate_media_json(payload)
    evidence_dir = os.environ.get("DOCFLOW_MEDIA_INFO_EVIDENCE_DIR")
    if evidence_dir:
        evidence = Path(evidence_dir)
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "补充.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        shutil.copyfile(result["archive_path"], evidence / "媒体交付包.tar.gz")
        (evidence / "result.json").write_text(json.dumps({
            "source": str(SOURCE), "sha256": hashlib.sha256(original).hexdigest(),
            "extraction": result["processing"]["extraction"], "media_fields": info,
            "placements": len(payload["media_placement_info"]),
            "tos_upload": result["processing"]["tos_upload"]["status"],
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_health_fields_keep_media_and_placement_scopes(processed):
    processor, store, result, _ = processed
    snapshot = store.get_version(result["document_id"], result["version_id"])
    summary = processor._health_document_summary(snapshot)
    assert summary["media_info"] == snapshot["supplement_json"]["media_info"]
    assert summary["placements"] and summary["processed_markdown"]
    claims = store.media_claims_for_version(result["document_id"], result["version_id"])
    media_claims = [item for item in claims if item["field"].startswith("media_info.")]
    assert len(media_claims) >= 3
    assert any(item.get("placement_name") for item in claims)
    for item in media_claims:
        assert item["placement_name"] is None
        assert item["evidence"]


def test_delivery_contract_rejects_invalid_media_values(processed):
    processor, store, result, _ = processed
    actual = store.get_version(result["document_id"], result["version_id"])["supplement_json"]
    for field, value in (("Group", "null"), ("Demographics", {}), ("Discount", 20)):
        invalid = copy.deepcopy(actual)
        invalid["media_info"][field] = value
        with pytest.raises(DocFlowError, match="media_info"):
            processor._validate_media_json(invalid)


def test_version_and_download_api_return_both_blocks(processed, tmp_path):
    from fastapi.testclient import TestClient

    processor, store, result, original = processed
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    settings = {
        "DOCFLOW_DATABASE_URL": store.database_url,
        "DOCFLOW_OUTPUT_DIR": str(processor.output_dir),
        "RAG_DATABASE_URL": str(tmp_path / "catalog.sqlite3"),
        "SCREEN_CATALOG_DB": str(tmp_path / "catalog.sqlite3"),
        "RAG_SOURCE_ROOT": str(knowledge),
    }
    previous = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    client = None
    try:
        from web.screen import create_app

        client = TestClient(create_app(knowledge, tmp_path / "catalog.sqlite3", ROOT / ".env"))
        endpoint = f"/api/docflow/documents/{result['document_id']}/versions/{result['version_id']}"
        response = client.get(endpoint)
        assert response.status_code == 200, response.text
        version = response.json()
        payload = version["supplement_json"]
        assert payload["media_info"] == result["supplement_json"]["media_info"]
        assert payload["media_placement_info"]
        response = client.get(f"/api/docflow/jobs/{version['job_id']}/archive")
        assert response.status_code == 200, response.text
        archive = tmp_path / "download.tar.gz"
        archive.write_bytes(response.content)
        assert archive_payload(archive, original) == payload
    finally:
        if client:
            client.close()
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_edit_and_rollback_preserve_both_blocks(processed):
    processor, store, result, original = processed
    document, version = result["document_id"], result["version_id"]
    initial = store.get_version(document, version)
    payload = initial["supplement_json"]
    edited = processor.save_processed_markdown(document, version, initial["processed_markdown"].replace("\n", "\r\n"))
    assert edited["supplement_json"] == payload
    assert archive_payload(edited["archive_path"], original) == payload
    restored = processor.rollback_version(document, version)
    assert restored["supplement_json"] == payload
    assert restored["restored_from_version_id"] == version
    assert archive_payload(restored["archive_path"], original) == payload
    assert store.get_version(document, version)["supplement_json"] == payload


def test_real_legacy_snapshot_remains_readable(processed, tmp_path):
    _, _, _, original = processed
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect((ROOT / "output/docflow-local.sqlite3").resolve().as_uri() + "?mode=ro", uri=True) as source:
        with sqlite3.connect(database) as target:
            source.backup(target)
    store = DocFlowStore(str(database))
    processor = DocFlowProcessor(tmp_path / "legacy-output", store=store)
    old = store.get_version(LEGACY_DOCUMENT, LEGACY_VERSION)
    assert "media_info" not in old["supplement_json"]
    processor._validate_media_json(old["supplement_json"])
    processor._store_content_object(SOURCE, hashlib.sha256(original).hexdigest(), SOURCE.name)
    restored = processor.rollback_version(LEGACY_DOCUMENT, LEGACY_VERSION)
    info = restored["supplement_json"]["media_info"]
    assert set(info) == set(MEDIA_INFO_FIELDS) and info["media"]
    assert all(value is None for field, value in info.items() if field != "media")
    assert archive_payload(restored["archive_path"], original) == restored["supplement_json"]
    assert store.get_version(LEGACY_DOCUMENT, LEGACY_VERSION)["supplement_json"] == old["supplement_json"]
