from __future__ import annotations

import io
import hashlib
import json
import sqlite3
import sys
import tarfile
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path

from fastapi.testclient import TestClient

import web.docflow as docflow_module
from rag_agent.llm import ModelSettings, OpenAICompatibleClient
from web.docflow import (
    DocFlowDuplicateError,
    DocFlowError,
    DocFlowProcessor,
    _currency_evidence_matches,
    _page_matches_media,
    friendly_docflow_error,
    tos_console_url,
)
from web.docflow_store import DB_COLUMNS, PLACEMENT_FIELDS, DocFlowStore, DocFlowStoreError, _default_database_url
from web.screen import create_app


SAMPLE_TEXT = (
    "2026 CONNECT & ENGAGE with SLAS Year-Round Sponsorships. "
    "Events Corporate Partnership Thought Leadership Digital Advertising. "
    "Elevate your brand by partnering with the dynamic and innovative SLAS global community."
)
TITLE = "2026 CONNECT & ENGAGE with SLAS Year-Round Sponsorships"
PAGE_URL = "https://www.slas.org/sponsorships"
PAGE_EVIDENCE = "Visit https://www.slas.org/sponsorships for SLAS sponsorship opportunities."


def _extractor(_path: Path, _filename: str, _raw: bytes) -> dict:
    return {
        "visible_text": SAMPLE_TEXT,
        "media_name": "SLAS",
        "media_name_evidence": "SLAS",
        "extracted_fields": [
            {"field": "media_name", "value": "SLAS", "evidence": "SLAS"},
            {"field": "标题", "value": TITLE, "evidence": TITLE},
            {
                "field": "source_description",
                "value": "Elevate your brand by partnering with the dynamic and innovative SLAS global community.",
                "evidence": "Elevate your brand by partnering with the dynamic and innovative SLAS global community.",
            },
        ],
        "placements": [],
        "extraction_method": "test-double",
    }


def _placement_extractor(
    rate: int,
    placement_name: str = "Digital Newsletter Sponsorship",
    inventory_note: str | None = None,
):
    price_quote = f"USD {rate:,}"
    visible_text = f"SLAS {placement_name}. Annual sponsorship rate: {price_quote}. {inventory_note or ''}"
    fields = [
        {"field": "placement_name", "value": placement_name, "evidence": placement_name},
        {"field": "rate_card", "value": rate, "evidence": price_quote},
    ]
    if inventory_note:
        fields.append({"field": "inventory_note", "value": inventory_note, "evidence": inventory_note})
    return lambda _path, _filename, _raw: {
        "visible_text": visible_text,
        "media_name": "SLAS",
        "media_name_evidence": "SLAS",
        "extracted_fields": fields,
        "placements": [{"fields": fields}],
        "extraction_method": "test-double",
    }


def _page(_url: str) -> dict:
    return {
        "candidate_url": PAGE_URL,
        "final_url": PAGE_URL,
        "status": "fetched",
        "status_code": 200,
        "title": "SLAS Sponsorship Opportunities",
        "fetched_at": "2026-11-16T12:00:00+00:00",
        "page_text": PAGE_EVIDENCE,
    }


def _placement_page(_url: str) -> dict:
    page_text = "SLAS Sponsorship Opportunities. Digital Newsletter Sponsorship: discount rate 15%."
    return {
        "candidate_url": PAGE_URL,
        "final_url": PAGE_URL,
        "status": "fetched",
        "status_code": 200,
        "title": "SLAS Sponsorship Opportunities",
        "fetched_at": "2026-11-16T12:00:00+00:00",
        "page_text": page_text,
    }


class _EvidenceClient:
    def complete(self, _system: str, user: str, *, max_tokens: int) -> str:
        request = json.loads(user)
        assert max_tokens == 6000
        assert "platform_website" in request["allowed_fields"]
        assert "media_name" not in request["allowed_fields"]
        assert "media_id" not in request["allowed_fields"]
        return json.dumps({
            "fields": [{
                "field": "platform_website",
                "value": PAGE_URL,
                "page_index": 0,
                "evidence": PAGE_EVIDENCE,
            }],
        })


class _PlacementEvidenceClient:
    def complete(self, _system: str, user: str, *, max_tokens: int) -> str:
        request = json.loads(user)
        assert max_tokens == 6000
        assert "placement_name" in request["allowed_fields"]
        assert "discount_rate" in request["allowed_fields"]
        assert "media_name" not in request["allowed_fields"]
        assert "media_id" not in request["allowed_fields"]
        evidence = "Digital Newsletter Sponsorship: discount rate 15%."
        return json.dumps({
            "placements": [{
                "fields": [
                    {
                        "field": "placement_name",
                        "value": "Digital Newsletter Sponsorship",
                        "page_index": 0,
                        "evidence": evidence,
                    },
                    {
                        "field": "discount_rate",
                        "value": "15%",
                        "page_index": 0,
                        "evidence": evidence,
                    },
                ],
            }],
        })


class _SharedIntroEvidenceClient:
    def complete(self, _system: str, user: str, *, max_tokens: int) -> str:
        request = json.loads(user)
        assert max_tokens == 6000
        intro_evidence = "Become a year-long Corporate Partner today!"
        discount_evidence = "10% discount on sponsored webinars."
        return json.dumps({
            "placements": [
                {
                    "fields": [
                        {
                            "field": "placement_name",
                            "value": "Corporate Partner Program - Tier 1",
                            "page_index": 0,
                            "evidence": "Corporate Partner Program - Tier 1",
                        },
                        {
                            "field": "pricing_model",
                            "value": "Year-long Corporate Partner Program",
                            "page_index": 0,
                            "evidence": intro_evidence,
                        },
                        {
                            "field": "discount_rate",
                            "value": "10%",
                            "page_index": 0,
                            "evidence": discount_evidence,
                        },
                    ],
                },
                {
                    "fields": [
                        {
                            "field": "placement_name",
                            "value": "Corporate Partner Program - Tier 2",
                            "page_index": 0,
                            "evidence": "Corporate Partner Program - Tier 2",
                        },
                        {
                            "field": "pricing_model",
                            "value": "Year-long Corporate Partner Program",
                            "page_index": 0,
                            "evidence": intro_evidence,
                        },
                        {
                            "field": "discount_rate",
                            "value": "10%",
                            "page_index": 0,
                            "evidence": discount_evidence,
                        },
                    ],
                },
            ],
        })


def _processor(
    tmp_path: Path,
    *,
    extractor=_extractor,
    web_fetcher=_page,
    client_factory=lambda: _EvidenceClient(),
) -> DocFlowProcessor:
    return DocFlowProcessor(
        output_dir=tmp_path / "output",
        extractor=extractor,
        web_fetcher=web_fetcher,
        web_searcher=lambda _query: {"status": "succeeded", "urls": [PAGE_URL]},
        tos_uploader=lambda *_args: {"status": "uploaded", "uri": "tos://test/source"},
        media_package_uploader=lambda *_args: {"status": "skipped", "uri": None, "reason": "test default"},
        client_factory=client_factory,
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )


def test_sample_extracts_visible_content_and_builds_media_package(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    result = processor.process_bytes(b"sample-image", "test1.png")

    assert result["route"]["targets"] == ["media"]
    assert result["route"]["llm_used"] is False
    assert result["media_id"] == "1790042799803479"
    assert result["media_created"] is True
    assert result["tos_console_url"] == (
        "https://console.volcengine.com/tos/bucket?bucketName=test&region=cn-beijing&prefix=source"
    )
    assert result["processing"]["extraction"]["status"] == "succeeded"
    assert result["processing"]["web_research"]["status"] == "succeeded"
    assert result["processing"]["web_research"]["llm_used"] is True
    extracted_by_field = {item["field"]: item for item in result["extracted_fields"]}
    assert extracted_by_field["media_name"]["value"] == "SLAS"
    assert extracted_by_field["标题"]["value"] == TITLE
    assert extracted_by_field["source_year"] == {"field": "source_year", "value": "2026", "evidence": "2026"}
    assert extracted_by_field["sponsorship_categories"] == {
        "field": "sponsorship_categories",
        "value": "Events; Corporate Partnership; Thought Leadership; Digital Advertising",
        "evidence": "Events Corporate Partnership Thought Leadership Digital Advertising",
    }
    assert extracted_by_field["source_description"]["value"] == (
        "Elevate your brand by partnering with the dynamic and innovative SLAS global community."
    )
    assert result["web_supplement_fields"] == [{
        "field": "platform_website",
        "value": PAGE_URL,
        "source_url": PAGE_URL,
        "source_title": "SLAS Sponsorship Opportunities",
        "fetched_at": "2026-11-16T12:00:00+00:00",
        "evidence": PAGE_EVIDENCE,
    }]
    assert result["supplement_json"]["media_placement_info"] == []
    assert result["supplement_json"]["publication_date"]["source"] == "unavailable"
    assert len(PLACEMENT_FIELDS) == 37

    archive_path = Path(result["archive_path"])
    assert archive_path == tmp_path / "output" / ".docflow" / "archives" / result["document_id"] / f"{result['version_id']}.tar.gz"
    assert (tmp_path / "output" / "1790042799803479.tar.gz").is_file()
    with tarfile.open(archive_path, "r:gz") as archive:
        assert set(archive.getnames()) == {
            "1790042799803479/test1.png",
            "1790042799803479/处理后原件.md",
            "1790042799803479/说明.md",
            "1790042799803479/补充.json",
        }
        payload = json.load(archive.extractfile("1790042799803479/补充.json"))
        explanation = archive.extractfile("1790042799803479/说明.md").read().decode("utf-8")
        processed_markdown = archive.extractfile("1790042799803479/处理后原件.md").read().decode("utf-8")
    assert payload["media_placement_info"] == []
    assert payload["publication_date"]["source"] == "unavailable"
    assert processed_markdown == SAMPLE_TEXT + "\n"
    assert "Excel" not in explanation


def test_text_routes_to_knowledge_and_binary_media_files_route_to_media(tmp_path: Path) -> None:
    processor = _processor(tmp_path)

    assert processor._route("guide.md", "这是一个研究报告和使用指南。", "auto")["targets"] == ["knowledge_base"]
    assert processor._route("guide.md", "媒体 sponsorship rate card 说明。", "auto")["targets"] == ["knowledge_base"]
    assert processor._route("notes.txt", "媒体 sponsorship rate card 说明。", "auto")["targets"] == ["knowledge_base"]
    assert processor._route("brochure.pdf", "研究报告和广告。", "auto")["targets"] == ["media"]
    assert processor._route("creative.png", "研究报告和广告。", "auto")["targets"] == ["media"]


def test_markdown_extraction_uses_text_once_and_rejects_generic_remark(tmp_path: Path, monkeypatch) -> None:
    source_text = "# Clear Channel\n\nMedia kit for Clear Channel. Rate card: contact our sales office."

    class TextClient:
        def __init__(self):
            self.calls = 0

        def complete(self, _system, user, *, max_tokens, model_name):
            self.calls += 1
            request = json.loads(user)
            assert request["source_text"] == source_text
            assert max_tokens == 2600
            assert model_name == "fast-text-model"
            return json.dumps({
                "media_name": "Clear Channel",
                "media_name_evidence": "Clear Channel",
                "extracted_fields": [{
                    "field": "remark",
                    "value": "Media kit for Clear Channel. Rate card: contact our sales office.",
                    "evidence": "Media kit for Clear Channel. Rate card: contact our sales office.",
                }],
                "placements": [],
            })

    client = TextClient()
    monkeypatch.setattr(docflow_module, "_docflow_text_client", lambda _client: (client, "fast-text-model", 10))
    processor = _processor(tmp_path)
    processor.extractor = None
    processor.client_factory = lambda: client
    path = tmp_path / "news.md"
    path.write_text(source_text, encoding="utf-8")

    extracted = processor._extract(path, path.name, source_text.encode())
    media_name, fields, placements = processor._validated_fields(extracted, source_text)

    assert client.calls == 1
    assert extracted["visible_text"] == source_text
    assert media_name == "Clear Channel"
    assert fields == []
    assert placements == []


def test_markdown_news_metadata_uses_local_rules_without_model(tmp_path: Path) -> None:
    source_text = (
        "# Clear Channel reshapes outdoor advertising\n\n"
        "Clear Channel hired a television executive to lead the next phase of its outdoor advertising strategy."
    )
    processor = _processor(tmp_path)
    processor.extractor = None
    processor.client_factory = lambda: (_ for _ in ()).throw(AssertionError("news Markdown must not call a model"))
    path = tmp_path / "news.md"
    path.write_text(source_text, encoding="utf-8")

    extracted = processor._extract(path, path.name, source_text.encode())
    media_name, fields, placements = processor._validated_fields(extracted, source_text)

    assert extracted["extraction_method"] == "markdown-text-rules"
    assert media_name is None
    assert {field["field"] for field in fields} == {"source_headline", "source_description"}
    assert placements == []


def test_failed_extraction_skips_tos_upload(tmp_path: Path) -> None:
    tos_calls = []

    def fail_extract(_path, _filename, _raw):
        raise RuntimeError("invalid document")

    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        extractor=fail_extract,
        tos_uploader=lambda *args: tos_calls.append(args) or {"status": "uploaded", "uri": "tos://test/file"},
        client_factory=lambda: None,
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )

    result = processor.process_bytes(b"bad markdown", "failed.md", target="knowledge_base")
    records, _ = processor.store.list_jobs(search="failed.md")

    assert result["tos_upload"]["status"] == "skipped"
    assert tos_calls == []
    assert records[0]["tos_uri"] is None
    assert processor._route("brochure.pdf", "普通宣传册。", "auto")["targets"] == ["media"]
    assert processor._route("notes.txt", "没有明显路由关键词。", "auto")["targets"] == ["knowledge_base"]


def test_progress_callback_reports_processing_stages(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    progress = []

    processor.process_bytes(b"sample-image", "test1.png", progress_callback=progress.append)

    stages = [item["stage"] for item in progress]
    assert stages[:5] == ["importing", "extracting", "routing", "tos", "researching"]
    assert {"web_search", "web_fetch", "web_research", "packaging", "completed"}.issubset(stages)
    assert progress[-1]["percent"] == 100


def test_multimodal_extraction_requires_configured_model(tmp_path: Path) -> None:
    source = tmp_path / "broken.pdf"
    source.write_bytes(b"pdf")
    processor = DocFlowProcessor(
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
        client_factory=lambda: None,
    )

    try:
        processor._extract(source, source.name, b"pdf")
    except DocFlowError as exc:
        assert "DOCFLOW_PDF_LLM_MODEL" in str(exc)
    else:
        raise AssertionError("Direct multimodal extraction should require the configured model")


def test_pdf_fallback_ocr_preserves_short_page_text(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "mixed.pdf"
    source.write_bytes(b"pdf")
    digital_text = "This page already contains enough selectable PDF text to skip OCR."

    def run(command: list[str], **_kwargs):
        if command[0] == "pdfinfo":
            return SimpleNamespace(returncode=0, stdout="Pages: 2\n")
        if command[0] == "pdftotext":
            return SimpleNamespace(returncode=0, stdout=f"{digital_text}\fPage 2\f")
        if command[0] == "pdftoppm":
            Path(command[-1] + ".png").write_bytes(b"page image")
            return SimpleNamespace(returncode=0, stdout=b"")
        raise AssertionError(f"Unexpected command: {command[0]}")

    monkeypatch.setattr(docflow_module.subprocess, "run", run)
    monkeypatch.setattr(docflow_module, "_tesseract_text", lambda _path: "Scanned page OCR")

    text, used_ocr = docflow_module._pdf_fallback_text(source)

    assert text == f"{digital_text}\n\nPage 2\nScanned page OCR"
    assert used_ocr is True


def test_tesseract_uses_configured_command_and_languages(monkeypatch) -> None:
    captured = {}

    def run(command: list[str], **kwargs):
        captured["command"] = command
        captured["input"] = kwargs["input"]
        return SimpleNamespace(returncode=0, stdout=b"Recognized text")

    monkeypatch.setenv("TESSERACT_CMD", "/usr/bin/tesseract")
    monkeypatch.setenv("DOCFLOW_TESSERACT_LANGS", "eng+chi_sim")
    monkeypatch.setattr(docflow_module.subprocess, "run", run)

    result = docflow_module._tesseract_image_bytes(b"png data")

    assert result == "Recognized text"
    assert captured["command"] == ["/usr/bin/tesseract", "stdin", "stdout", "-l", "eng+chi_sim"]
    assert captured["input"] == b"png data"


def test_failed_extraction_records_failure_without_creating_media_or_archive(tmp_path: Path) -> None:
    def failing_extractor(_path: Path, _filename: str, _raw: bytes) -> dict:
        raise DocFlowError("vision provider unavailable")

    processor = _processor(tmp_path, extractor=failing_extractor)

    result = processor.process_bytes(b"broken-image", "broken.png")

    assert result["route"]["targets"] == ["media"]
    assert result["media_id"] is None
    assert result["processing"]["extraction"]["status"] == "failed"
    assert result["processing"]["web_research"]["status"] == "skipped_extraction_failed"
    assert result["archive_path"] is None
    items, total = processor.store.list_jobs()
    assert total == 1
    assert items[0]["route_targets"] == ["media"]
    with sqlite3.connect(processor.store.sqlite_path) as connection:
        assert connection.execute("SELECT count(*) FROM docflow_media").fetchone()[0] == 0


def test_failed_extraction_can_be_retried_but_successful_file_is_blocked(tmp_path: Path) -> None:
    def failing_extractor(_path: Path, _filename: str, _raw: bytes) -> dict:
        raise DocFlowError("temporary extraction outage")

    processor = _processor(tmp_path, extractor=failing_extractor)
    failed = processor.process_bytes(b"retryable source", "retry.png")
    assert failed["processing"]["extraction"]["status"] == "failed"

    processor.extractor = _extractor
    succeeded = processor.process_bytes(b"retryable source", "retry.png")
    assert succeeded["processing"]["extraction"]["status"] == "succeeded"
    try:
        processor.process_bytes(b"retryable source", "retry-again.png")
    except DocFlowDuplicateError:
        pass
    else:
        raise AssertionError("a successful file import must block subsequent duplicates")


def test_failed_reprocess_does_not_overwrite_successful_version_link(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    successful = processor.process_bytes(b"sample-image", "test1.png")

    def failing_extractor(_path: Path, _filename: str, _raw: bytes) -> dict:
        raise DocFlowError("temporary vision outage")

    retry = DocFlowProcessor(
        output_dir=tmp_path / "output",
        extractor=failing_extractor,
        store=processor.store,
        tos_uploader=lambda *_args: {"status": "skipped", "reason": "test retry"},
    )
    failed = retry.process_bytes(b"sample-image retry", "test1.png")

    assert failed["processing"]["extraction"]["status"] == "failed"
    with sqlite3.connect(processor.store.sqlite_path) as connection:
        document = connection.execute(
            "SELECT media_id, extraction_status, web_research_status, tos_upload_status, tos_uri "
            "FROM docflow_documents WHERE document_id=? AND version_id=?",
            (successful["document_id"], successful["version_id"]),
        ).fetchone()
        job_count = connection.execute("SELECT count(*) FROM docflow_jobs").fetchone()[0]
    assert document == (
        "1790042799803479", "succeeded", "succeeded", "uploaded", "tos://test/source",
    )
    assert job_count == 2


def test_docflow_store_lists_records_for_management_page(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    processor.process_bytes(b"sample-image", "test1.png")

    items, total = processor.store.list_jobs()

    assert total == 1
    assert items[0]["filename"] == "test1.png"
    assert items[0]["route_targets"] == ["media"]
    assert items[0]["media_id"] == "1790042799803479"
    assert items[0]["record_state"] == "active"
    assert items[0]["extraction_fields"]
    assert items[0]["web_supplement_fields"]
    assert items[0]["archive_url"].endswith("/archive")

    filtered, filtered_total = processor.store.list_jobs(search="test1", route_target="media", status="active")
    assert filtered_total == 1
    assert filtered[0]["job_id"] == items[0]["job_id"]
    date = items[0]["created_at"][:10]
    filtered_by_date, date_total = processor.store.list_jobs(
        extraction_status="succeeded", created_from=date, created_to=date,
    )
    assert date_total == 1
    assert filtered_by_date[0]["job_id"] == items[0]["job_id"]
    assert processor.store.list_jobs(status="deleted")[1] == 0


def test_store_backfills_missing_lifecycle_state_without_overwriting_existing_state(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    active = processor.process_bytes(b"legacy active", "legacy-active.txt", target="media")
    processed = processor.process_bytes(b"legacy processed", "legacy-processed.txt", target="media")
    processor.store.set_record_state(processed["document_id"], processed["version_id"], "processed")
    with sqlite3.connect(processor.store.sqlite_path) as connection:
        connection.execute(
            "DELETE FROM docflow_record_states WHERE document_id=? AND version_id=?",
            (active["document_id"], active["version_id"]),
        )

    migrated = DocFlowStore(str(processor.store.sqlite_path))

    assert migrated.record_state(active["document_id"], active["version_id"])["status"] == "active"
    assert migrated.record_state(processed["document_id"], processed["version_id"])["status"] == "processed"


def test_grouped_web_evidence_fills_one_complete_placement_row(tmp_path: Path) -> None:
    processor = _processor(
        tmp_path,
        web_fetcher=_placement_page,
        client_factory=lambda: _PlacementEvidenceClient(),
    )

    result = processor.process_bytes(b"sample-image", "test1.png")

    assert result["processing"]["web_research"]["status"] == "succeeded"
    assert result["web_supplement_fields"] == [
        {
            "field": "placement_name",
            "value": "Digital Newsletter Sponsorship",
            "source_url": PAGE_URL,
            "source_title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "evidence": "Digital Newsletter Sponsorship: discount rate 15%.",
            "placement_name": "Digital Newsletter Sponsorship",
        },
        {
            "field": "discount_rate",
            "value": 0.15,
            "source_url": PAGE_URL,
            "source_title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "evidence": "Digital Newsletter Sponsorship: discount rate 15%.",
            "placement_name": "Digital Newsletter Sponsorship",
        },
        {
            "field": "platform_website",
            "value": PAGE_URL,
            "source_url": PAGE_URL,
            "source_title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "evidence": "SLAS Sponsorship Opportunities",
        },
    ]
    sparse_row = result["supplement_json"]["media_placement_info"][0]
    assert sparse_row == {
        "media_id": "1790042799803479",
        "media_name": "SLAS",
        "placement_name": "Digital Newsletter Sponsorship",
        "discount_rate": 0.15,
        "platform_website": PAGE_URL,
    }

    archive_path = Path(result["archive_path"])
    with tarfile.open(archive_path, "r:gz") as archive:
        names = set(archive.getnames())
        payload = json.load(archive.extractfile("1790042799803479/补充.json"))
        original = archive.extractfile("1790042799803479/test1.png").read()
        explanation = archive.extractfile("1790042799803479/说明.md").read().decode("utf-8")
        processed_markdown = archive.extractfile("1790042799803479/处理后原件.md").read().decode("utf-8")
    assert names == {
        "1790042799803479/test1.png",
        "1790042799803479/处理后原件.md",
        "1790042799803479/说明.md",
        "1790042799803479/补充.json",
    }
    assert processed_markdown == SAMPLE_TEXT + "\n"
    full_row = payload["media_placement_info"][0]
    assert set(full_row) == set(PLACEMENT_FIELDS)
    assert full_row["placement_name"] == "Digital Newsletter Sponsorship"
    assert full_row["discount_rate"] == 0.15
    assert full_row["currency"] is None
    assert full_row["platform_website"] == PAGE_URL
    assert original == b"sample-image"
    assert "Digital Newsletter Sponsorship" in explanation


def test_one_shared_quote_cannot_fill_multiple_placement_rows(tmp_path: Path) -> None:
    page_text = (
        "SLAS Corporate Partner Program. Become a year-long Corporate Partner today! "
        "Corporate Partner Program - Tier 1. 10% discount on sponsored webinars. "
        "Corporate Partner Program - Tier 2. 10% discount on sponsored webinars."
    )
    processor = _processor(
        tmp_path,
        web_fetcher=lambda _url: {
            "status": "fetched",
            "final_url": PAGE_URL,
            "title": "SLAS Corporate Partner Program",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "page_text": page_text,
        },
        client_factory=lambda: _SharedIntroEvidenceClient(),
    )

    result = processor._research_web("SLAS", page_text, [])

    assert result["status"] == "succeeded"
    assert [
        item["field"] for item in result["fields"]
    ] == ["placement_name", "discount_rate", "placement_name", "discount_rate", "platform_website"]
    assert [
        item["value"] for item in result["fields"] if item["field"] == "discount_rate"
    ] == [0.1, 0.1]


def test_web_research_keeps_media_and_placement_fields_and_searches_multiple_topics(tmp_path: Path) -> None:
    page_text = (
        "SLAS Media Kit. Serving North America. Visit https://www.slas.org/sponsorships. "
        "Digital Newsletter Sponsorship: USD 5,500."
    )
    queries = []

    class MultiFactClient:
        def complete(self, _system: str, user: str, *, max_tokens: int) -> str:
            request = json.loads(user)
            assert max_tokens == 6000
            assert len(request["allowed_fields"]) > 20
            return json.dumps({
                "fields": [
                    {"field": "region", "value": "North America", "page_index": 0, "evidence": "Serving North America"},
                    {"field": "platform_website", "value": PAGE_URL, "page_index": 0, "evidence": "https://www.slas.org/sponsorships"},
                ],
                "placements": [{"fields": [
                    {"field": "placement_name", "value": "Digital Newsletter Sponsorship", "page_index": 0, "evidence": "Digital Newsletter Sponsorship"},
                    {"field": "rate_card", "value": 5500, "page_index": 0, "evidence": "USD 5,500"},
                ]}],
            })

    processor = _processor(
        tmp_path,
        web_fetcher=lambda url: {
            "candidate_url": url,
            "final_url": PAGE_URL,
            "status": "fetched",
            "title": "SLAS Media Kit",
            "fetched_at": "2026-11-18T00:00:00+00:00",
            "page_text": page_text,
        },
        client_factory=lambda: MultiFactClient(),
    )
    processor.web_searcher = lambda query: (queries.append(query) or {"status": "succeeded", "urls": [PAGE_URL]})

    result = processor._research_web("SLAS", page_text, [])

    assert len(queries) == 4
    assert {item["field"] for item in result["fields"]} == {"region", "platform_website", "placement_name", "rate_card"}
    assert result["placements"][0]["placement_name"] == "Digital Newsletter Sponsorship"
    assert result["fields"][-1]["source_url"] == PAGE_URL


def test_web_research_uses_tavily_page_content_when_site_fetch_times_out(tmp_path: Path) -> None:
    processor = _processor(
        tmp_path,
        web_fetcher=lambda url: {
            "candidate_url": url,
            "status": "request_failed",
            "reason": "网络请求超时",
        },
        client_factory=lambda: _EvidenceClient(),
    )
    processor.web_searcher = lambda _query: {
        "status": "succeeded",
        "urls": [PAGE_URL],
        "pages": [{
            "url": PAGE_URL,
            "title": "SLAS Sponsorship Opportunities",
            "raw_content": PAGE_EVIDENCE,
        }],
    }

    result = processor._research_web("SLAS", SAMPLE_TEXT, [])

    assert result["status"] == "succeeded"
    assert result["fields"][0]["source_url"] == PAGE_URL
    assert result["fields"][0]["evidence"] == PAGE_EVIDENCE
    assert result["fetch_diagnostics"][0]["media_match"] is True
    assert result["fetch_diagnostics"][0]["retrieval_method"] == "tavily_raw_content"


def test_web_research_prioritizes_brand_domain_after_search_results(tmp_path: Path) -> None:
    urls = [f"https://unrelated-{index}.example/search-result" for index in range(9)]
    urls[-1] = "https://www.wired.me/media-kit"
    processor = _processor(
        tmp_path,
        web_fetcher=lambda url: {
            "candidate_url": url,
            "final_url": url,
            "status": "fetched",
            "title": "WIRED Middle East Advertising Information" if "wired.me" in url else "Unrelated Results",
            "fetched_at": "2026-11-18T00:00:00+00:00",
            "page_text": "WIRED Middle East media kit" if "wired.me" in url else "Search results for technology",
        },
        client_factory=lambda: None,
    )
    processor.web_searcher = lambda _query: {"status": "succeeded", "urls": urls}

    result = processor._research_web("WIRED Middle East", SAMPLE_TEXT, [])

    assert result["status"] == "llm_unavailable"
    assert any("wired.me" in page["final_url"] for page in result["pages"])
    assert any(item["host"] == "www.wired.me" and item["media_match"] for item in result["fetch_diagnostics"])


def test_no_pages_result_reports_fetch_reasons(tmp_path: Path) -> None:
    processor = _processor(
        tmp_path,
        web_fetcher=lambda url: {
            "candidate_url": url,
            "status": "unusable",
            "status_code": 403,
            "reason": "页面不是可用 HTML",
        },
        client_factory=lambda: None,
    )

    result = processor._research_web("SLAS", SAMPLE_TEXT, [])

    assert result["status"] == "no_pages"
    assert "搜索到 1 个链接并抓取 1 个页面" in result["reason"]
    assert "403: 1" in result["reason"]


def test_platform_website_fallback_ignores_third_party_media_profile(tmp_path: Path) -> None:
    third_party_url = "https://www.leadiq.com/company/gq"

    class EmptyClient:
        def complete(self, _system: str, _user: str, *, max_tokens: int) -> str:
            assert max_tokens == 6000
            return json.dumps({"fields": [{
                "field": "platform_website",
                "value": third_party_url,
                "page_index": 0,
                "evidence": third_party_url,
            }], "placements": []})

    processor = _processor(
        tmp_path,
        web_fetcher=lambda _url: {
            "status": "fetched",
            "final_url": third_party_url,
            "title": "GQ Company Profile",
            "fetched_at": "2026-11-18T00:00:00+00:00",
            "page_text": f"GQ is a magazine published by Condé Nast. Company profile: {third_party_url}",
        },
        client_factory=lambda: EmptyClient(),
    )
    processor.web_searcher = lambda _query: {"status": "succeeded", "urls": [third_party_url]}

    result = processor._research_web("GQ", "GQ Media Kit", [])

    assert not any(item["field"] == "platform_website" for item in result["fields"])


def test_extracted_placement_fields_are_visible_in_result_and_records(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5500))

    result = processor.process_bytes(b"placement ui", "placement.png", target="media")
    records, _total = processor.store.list_jobs()

    extracted = [item for item in result["extracted_fields"] if item.get("placement_name")]
    assert {item["field"] for item in extracted} >= {"placement_name", "rate_card"}
    assert all(item["placement_name"] == "Digital Newsletter Sponsorship" for item in extracted)
    record_extracted = [item for item in records[0]["extraction_fields"] if item.get("placement_name")]
    assert {item["field"] for item in record_extracted} >= {"placement_name", "rate_card"}


def test_tos_console_link_and_failed_job_reasons_are_readable(monkeypatch) -> None:
    monkeypatch.setenv("TOS_REGION", "cn-shanghai")

    assert tos_console_url("tos://media-bucket/folder/source.pdf") == (
        "https://console.volcengine.com/tos/bucket?bucketName=media-bucket&region=cn-shanghai&prefix=folder%2Fsource.pdf"
    )
    assert "API 调用额度不足" in friendly_docflow_error(RuntimeError("HTTP 429 insufficient_quota"))
    assert "网络请求超时" in friendly_docflow_error(TimeoutError("read timed out"))
    assert "网络连接失败" in friendly_docflow_error(ConnectionError("connection refused"))


def test_tos_upload_keeps_original_filename_type_and_checksum(tmp_path: Path, monkeypatch) -> None:
    captured = {}

    class FakeTosClient:
        def __init__(self, access_key, secret_key, endpoint, region):
            captured.update(access_key=access_key, secret_key=secret_key, endpoint=endpoint, region=region)

        def put_object_from_file(self, bucket, key, file_path, **kwargs):
            captured.update(bucket=bucket, key=key, file_path=file_path, **kwargs)

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TOS_BUCKET", "test-bucket")
    monkeypatch.setenv("TOS_PREFIX", "docflow-dev")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    source = tmp_path / "活动说明.pdf"
    source.write_bytes(b"%PDF-original")
    processor = DocFlowProcessor(output_dir=tmp_path / "output", store=DocFlowStore(str(tmp_path / "store.sqlite3")))

    result = processor._upload_tos(source, None, "doc-test", "version-test")

    expected_hash = hashlib.sha256(b"%PDF-original").hexdigest()
    assert result["uri"] == f"tos://test-bucket/docflow-dev/objects/{expected_hash}/%E6%B4%BB%E5%8A%A8%E8%AF%B4%E6%98%8E.pdf"
    assert captured["key"] == f"docflow-dev/objects/{expected_hash}/活动说明.pdf"
    assert captured["content_type"] == "application/pdf"
    assert captured["content_sha256"] == expected_hash
    assert captured["content_disposition"].endswith("%E6%B4%BB%E5%8A%A8%E8%AF%B4%E6%98%8E.pdf")


def test_media_delivery_package_uses_isolated_versioned_small_prefix(tmp_path: Path, monkeypatch) -> None:
    captured = []

    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def put_object_from_file(self, bucket, key, file_path, **kwargs):
            captured.append((bucket, key, Path(file_path).read_bytes(), kwargs))

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TOS_BUCKET", "fs-my-tos")
    monkeypatch.setenv("TOS_PREFIX", "docflow-dev")
    monkeypatch.setenv("DOCFLOW_MEDIA_SMALL_PREFIX", "media-small")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.media_package_uploader = processor._upload_media_package

    result = processor.process_bytes(b"media deliverable", "deliverable.pdf", target="media")

    assert result["processing"]["tos_upload"]["uri"].startswith("tos://test/source")
    package = result["processing"]["media_package_upload"]
    assert package["status"] == "uploaded"
    assert package["uri"].startswith("tos://fs-my-tos/media-small/media/")
    assert "/versions/" + result["version_id"] + "/" in package["uri"]
    assert len(captured) == 1
    bucket, key, archive_bytes, kwargs = captured[0]
    assert bucket == "fs-my-tos"
    assert key.startswith(f"media-small/media/{result['media_id']}/versions/{result['version_id']}/")
    assert key.endswith(".tar.gz")
    assert kwargs["content_type"] == "application/gzip"
    assert kwargs["meta"]["purpose"] == "media_delivery_package"
    assert hashlib.sha256(archive_bytes).hexdigest() == package["content_sha256"]
    snapshot = processor.store.get_version(result["document_id"], result["version_id"])
    assert snapshot["media_package_status"] == "uploaded"
    assert snapshot["media_package_uri"] == package["uri"]
    listed, total = processor.store.list_jobs(search="deliverable.pdf")
    assert total == 1
    assert listed[0]["media_package_status"] == "uploaded"
    assert listed[0]["media_package_uri"] == package["uri"]


def test_media_claims_use_separate_bm25_table_with_evidence(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5000))
    first = processor.process_bytes(b"media first", "first.png", target="media")
    second = processor.process_bytes(b"media second", "second.png", target="media")

    first_claims = processor.store.media_claims_for_version(first["document_id"], first["version_id"])
    second_claims = processor.store.media_claims_for_version(second["document_id"], second["version_id"])
    matches = processor.store.find_media_claim_candidates(
        second_claims, exclude_document_id=second["document_id"],
    )

    assert first_claims
    assert all(item["claim_id"].startswith("mclaim_") for item in first_claims)
    assert any(item["matched_document_id"] == first["document_id"] for item in second["candidates"])
    match, = [item for item in matches if item["document_id"] == first["document_id"]]
    assert match["version_id"] == first["version_id"]
    assert match["score"] > 0
    assert any(item["field"] == "rate_card" and item["evidence"] == "USD 5,000" for item in match["matched_fields"])


def test_editing_processed_markdown_creates_version_without_reextracting(tmp_path: Path) -> None:
    calls = []

    def extractor(path, filename, raw):
        calls.append(filename)
        return _extractor(path, filename, raw)

    processor = _processor(tmp_path, extractor=extractor)
    original_bytes = b"original PDF bytes"
    first = processor.process_bytes(original_bytes, "editable.pdf", target="media")
    original = processor.store.get_version(first["document_id"], first["version_id"])
    edited_text = original["processed_markdown"].replace("Digital Advertising", "Digital Media")

    edited = processor.save_processed_markdown(first["document_id"], first["version_id"], edited_text)
    current = processor.store.current_version(first["document_id"])
    snapshot = processor.store.get_version(first["document_id"], edited["version_id"])

    assert calls == ["editable.pdf"]
    assert edited["version_number"] == 2
    assert current["version_id"] == edited["version_id"]
    assert snapshot["content_sha256"] == first["content_sha256"]
    assert snapshot["tos_uri"] == original["tos_uri"]
    assert snapshot["processed_markdown"] == edited_text
    assert original["processed_markdown"] != edited_text
    assert snapshot["extraction_fields"] == original["extraction_fields"]
    assert snapshot["supplement_json"] == original["supplement_json"]
    assert processor.store.media_claims_for_version(first["document_id"], edited["version_id"])
    with tarfile.open(edited["archive_path"], "r:gz") as archive:
        names = {Path(name).name for name in archive.getnames()}
        original_member = next(name for name in archive.getnames() if name.endswith("editable.pdf"))
        processed_member = next(name for name in archive.getnames() if name.endswith("处理后原件.md"))
        assert archive.extractfile(original_member).read() == original_bytes
        assert archive.extractfile(processed_member).read().decode("utf-8").strip() == edited_text


def test_media_delivery_upload_failure_is_tracked_without_kb_registration(tmp_path: Path, monkeypatch) -> None:
    upload_calls = []

    class FailingTosClient:
        def __init__(self, *_args):
            pass

        def put_object_from_file(self, bucket, key, _path, **_kwargs):
            upload_calls.append((bucket, key))
            raise RuntimeError("small bucket unavailable")

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TOS_BUCKET", "fs-my-tos")
    monkeypatch.setenv("DOCFLOW_MEDIA_SMALL_PREFIX", "media-small")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FailingTosClient))
    processor = _processor(tmp_path)
    processor.media_package_uploader = processor._upload_media_package

    result = processor.process_bytes(b"package upload failure", "failed-package.pdf", target="media")

    assert len(upload_calls) == 1
    assert upload_calls[0][1].startswith("media-small/media/")
    assert result["processing"]["media_package_upload"]["status"] == "failed"
    assert "small bucket unavailable" in result["processing"]["media_package_upload"]["reason"]
    snapshot = processor.store.get_version(result["document_id"], result["version_id"])
    assert snapshot["media_package_status"] == "failed"
    assert snapshot["media_package_uri"] is None
    assert result["route"]["targets"] == ["media"]
    assert processor.store.list_kb_sync_objects(limit=20) == []


def test_media_delivery_package_status_is_tracked_per_version(tmp_path: Path, monkeypatch) -> None:
    keys = []

    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def put_object_from_file(self, _bucket, key, _path, **_kwargs):
            keys.append(key)

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TOS_BUCKET", "fs-my-tos")
    monkeypatch.setenv("DOCFLOW_MEDIA_SMALL_PREFIX", "media-small")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.media_package_uploader = processor._upload_media_package

    first = processor.process_bytes(b"media version one", "versioned.pdf", target="media")
    second = processor.process_bytes(
        b"media version two", "versioned.pdf", target="media",
        version_of_document_id=first["document_id"],
    )

    versions = processor.store.list_versions(first["document_id"])
    assert len(versions) == 2
    assert {item["media_package_status"] for item in versions} == {"uploaded"}
    assert {item["media_package_uri"] for item in versions} == {
        first["media_package_upload"]["uri"], second["media_package_upload"]["uri"],
    }
    assert len(keys) == 2
    assert keys[0] != keys[1]
    assert all(key.startswith("media-small/media/") for key in keys)


def test_failed_media_extraction_never_uploads_delivery_package(tmp_path: Path) -> None:
    package_calls = []

    def fail_extract(_path, _filename, _raw):
        raise RuntimeError("extract failed")

    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        extractor=fail_extract,
        tos_uploader=lambda *_args: {"status": "uploaded", "uri": "tos://test/raw"},
        media_package_uploader=lambda *args: package_calls.append(args) or {"status": "uploaded", "uri": "tos://bad"},
        client_factory=lambda: None,
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )

    result = processor.process_bytes(b"broken pdf", "failed.pdf", target="media", media_id="1790042799803479")

    assert result["processing"]["extraction"]["status"] == "failed"
    assert result["processing"]["media_package_upload"]["status"] == "skipped"
    assert package_calls == []


def test_one_shared_quote_cannot_name_multiple_placements() -> None:
    evidence = "Choose your sponsorship level"
    placements = [
        {"fields": [{"field": "placement_name", "value": name, "source_url": PAGE_URL, "evidence": evidence}]}
        for name in ("Tier 1", "Tier 2")
    ]
    pages = [{"final_url": PAGE_URL, "page_text": evidence}]

    docflow_module._drop_under_supported_shared_evidence(placements, pages)

    assert all(not placement["fields"] for placement in placements)


def test_web_research_recovers_explicit_placement_from_page_when_llm_returns_empty(tmp_path: Path) -> None:
    page_text = (
        "SLAS Sponsorship Opportunities. Corporate Partner Program - Tier 1 ($5,500). "
        "Tier 1 Corporate Partners receive a 10% discount on sponsored webinars."
    )

    class EmptyPlacementClient:
        def complete(self, _system: str, _user: str, *, max_tokens: int) -> str:
            assert max_tokens == 6000
            return json.dumps({"placements": []})

    processor = _processor(
        tmp_path,
        web_fetcher=lambda _url: {
            "status": "fetched",
            "final_url": PAGE_URL,
            "title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "page_text": page_text,
        },
        client_factory=lambda: EmptyPlacementClient(),
    )

    result = processor._research_web("SLAS", page_text, [])

    assert result["status"] == "succeeded"
    fields = {item["field"]: item for item in result["fields"]}
    assert fields["placement_name"]["value"] == "Corporate Partner Program - Tier 1"
    assert fields["rate_card"]["value"] == 5500
    assert fields["discount_rate"]["value"] == 0.1
    assert "10% discount" in fields["discount_rate"]["evidence"]
    assert fields["platform_website"]["value"] == PAGE_URL
    assert result["placements"][0]["fields"][1]["field"] == "rate_card"

    processed = processor.process_bytes(b"sample-image", "test1.png")
    row = processed["supplement_json"]["media_placement_info"][0]
    assert row["placement_name"] == "Corporate Partner Program - Tier 1"
    assert row["rate_card"] == 5500
    assert row["discount_rate"] == 0.1
    assert row["platform_website"] == PAGE_URL


def test_public_price_evidence_enriches_matching_llm_placement() -> None:
    name = "Corporate Partner Program - Tier 1"
    tier_two = "Corporate Partner Program - Tier 2"
    placement_field = {
        "field": "placement_name", "value": name, "source_url": PAGE_URL,
        "source_title": "SLAS Sponsorship Opportunities", "fetched_at": "2026-11-16T12:00:00+00:00",
        "evidence": name,
    }
    placement_two_field = {**placement_field, "value": tier_two, "evidence": tier_two}
    placements = [{"fields": [placement_field]}, {"fields": [placement_two_field]}]
    page = {
        "final_url": PAGE_URL,
        "title": "SLAS Sponsorship Opportunities",
        "fetched_at": "2026-11-16T12:00:00+00:00",
        "page_text": (
            f"{name} ($5,500). Tier 1 Corporate Partners receive a 10% discount on sponsored webinars. "
            f"Become a Tier 1 Corporate Partner {tier_two} ($3,250). "
            "Tier 2 Corporate Partners receive a 20% discount on sponsored webinars."
        ),
    }

    verified, added_placements = DocFlowProcessor._public_field_fallback(
        "SLAS", [page], ["placement_name", "rate_card", "discount_rate"], [placement_field, placement_two_field], placements,
    )

    assert added_placements == []
    assert [item["field"] for item in placements[0]["fields"]] == [
        "placement_name", "rate_card", "discount_rate",
    ]
    assert [item["field"] for item in placements[1]["fields"]] == [
        "placement_name", "rate_card", "discount_rate",
    ]
    assert [item["value"] for item in placements[0]["fields"][1:]] == [5500, 0.1]
    assert [item["value"] for item in placements[1]["fields"][1:]] == [3250, 0.2]
    assert {item["field"] for item in verified} == {"placement_name", "rate_card", "discount_rate"}


def test_public_price_fallback_does_not_turn_general_copy_into_placements() -> None:
    verified, placements = DocFlowProcessor._public_field_fallback(
        "SLAS",
        [{
            "final_url": PAGE_URL, "title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "page_text": "Online advertising and sponsorship program options are available. Contact us today.",
        }],
        ["placement_name", "rate_card"], [], [],
    )

    assert verified == []
    assert placements == []


def test_explicit_unknown_media_id_creates_new_media_and_accepts_download(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    result = processor.process_bytes(b"new-media", "new.png", target="media", media_id="new.media:42")

    assert result["media_id"] == "new.media:42"
    assert result["media_created"] is True
    assert processor.archive_path("new.media:42").is_file()
    assert processor.store.find_media(media_id="new.media:42") == {
        "media_id": "new.media:42",
        "media_name": "SLAS",
        "status": "active",
    }


def test_unmatched_media_name_gets_new_generated_id(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    processor.resources_dir = tmp_path / "empty-resources"
    result = processor.process_bytes(b"unmatched-media", "unmatched.png", target="media")

    assert result["media_id"].startswith("MED-")
    assert result["media_created"] is True
    assert processor.store.find_media(media_id=result["media_id"])["media_name"] == "SLAS"


def test_unrelated_webpage_cannot_provide_supplement_fields(tmp_path: Path) -> None:
    processor = _processor(
        tmp_path,
        web_fetcher=lambda _url: {
            "status": "fetched",
            "final_url": "https://example.org/",
            "title": "Unrelated company",
            "page_text": "A page without the requested media identity.",
            "fetched_at": "2026-11-16T12:00:00+00:00",
        },
    )
    result = processor.process_bytes(b"sample-image", "test1.png")

    assert result["processing"]["web_research"]["status"] == "no_pages"
    assert result["processing"]["web_research"]["llm_used"] is False
    assert result["web_supplement_fields"] == []


def test_official_page_full_name_can_match_media_acronym() -> None:
    assert _page_matches_media("SLAS", "Society for Laboratory Automation and Screening", "")
    assert not _page_matches_media("SLAS", "Unrelated company", "No matching media identity")


def test_wrapped_headline_is_completed_from_adjacent_source_line() -> None:
    fields = [{"field": "标题", "value": "CONNECT & ENGAGE", "evidence": "CONNECT & ENGAGE"}]
    text = "CONNECT & ENGAGE\nwith SLAS Year-Round Sponsorships"

    docflow_module._complete_wrapped_headlines(fields, text)

    assert fields[0]["value"] == "CONNECT & ENGAGE with SLAS Year-Round Sponsorships"
    assert fields[0]["evidence"] == text


def test_wrapped_headline_continuation_is_not_repeated_as_description(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    visible_text = "CONNECT & ENGAGE\nwith SLAS Year-Round Sponsorships"
    extraction = {
        "extracted_fields": [
            {
                "field": "source_headline",
                "value": "CONNECT & ENGAGE",
                "evidence": "CONNECT & ENGAGE",
            },
            {
                "field": "source_description",
                "value": "with SLAS Year-Round Sponsorships",
                "evidence": "with SLAS Year-Round Sponsorships",
            },
        ],
    }

    _media_name, fields, _placements = processor._validated_fields(extraction, visible_text)

    headline = next(item for item in fields if item["field"] == "source_headline")
    assert headline["value"] == "CONNECT & ENGAGE with SLAS Year-Round Sponsorships"
    assert not any(item["field"] == "source_description" for item in fields)


def test_image_extraction_uses_mineru_and_retries_deepseek(tmp_path: Path, monkeypatch) -> None:
    attempts = []
    mineru_calls = []

    def flaky_text(_text, _client, *, model_name):
        attempts.append(True)
        assert model_name == "deepseek-flash"
        if len(attempts) == 1:
            raise DocFlowError("DeepSeek 暂时无响应")
        return {"extracted_fields": [], "placements": []}

    monkeypatch.setenv("OPENAI_IMAGE_MODEL", "gpt-6.1-sol")
    monkeypatch.delenv("DOCFLOW_PDF_LLM_MODEL", raising=False)
    monkeypatch.delenv("DOCFLOW_PDF_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("DOCFLOW_PDF_LLM_API_KEY", raising=False)
    monkeypatch.setattr(docflow_module, "_mineru_extract_text", lambda path, filename: mineru_calls.append((path.name, filename)) or SAMPLE_TEXT)
    monkeypatch.setattr(docflow_module, "_vision_request", lambda *_args: (_ for _ in ()).throw(AssertionError("direct image model must not be used")))
    monkeypatch.setattr(docflow_module, "_vision_from_text", flaky_text)
    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        client_factory=lambda: object(),
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )
    source = tmp_path / "sample.png"
    source.write_bytes(b"image")

    result = processor._extract(source, source.name, b"image")

    assert result["visible_text"] == SAMPLE_TEXT
    assert result["extraction_method"] == "mineru+deepseek-flash"
    assert mineru_calls == [("sample.png", "sample.png")]
    assert len(attempts) == 2


def test_image_request_uses_image_model_and_shared_endpoint(tmp_path: Path, monkeypatch) -> None:
    import urllib.request

    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def read():
            return json.dumps({
                "choices": [{"message": {"content": json.dumps({"visible_text": "SLAS"})}}],
            }).encode("utf-8")

    def fake_urlopen(request, *, timeout):
        captured["url"] = request.full_url
        captured["authorization"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setenv("OPENAI_IMAGE_MODEL", "gpt-6.1-sol")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    image_path = tmp_path / "image.png"
    image_path.write_bytes(b"image")
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://wawapii.com",
        api_key="shared-test-key",
        model="text-model",
        wire_api="chat_completions",
    ))

    result = docflow_module._vision_request(image_path, image_path.name, client)

    assert result["visible_text"] == "SLAS"
    assert captured["url"] == "https://wawapii.com/v1/chat/completions"
    assert captured["authorization"] == "Bearer shared-test-key"
    assert captured["body"]["model"] == "gpt-6.1-sol"


def test_multimodal_file_request_sends_pdf_as_file_without_text_extractors(tmp_path: Path, monkeypatch) -> None:
    import urllib.request

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def read():
            return json.dumps({
                "choices": [{"message": {"content": json.dumps({"visible_text": "GQ Media Kit", "placements": []})}}],
            }).encode("utf-8")

    captured = {}

    def fake_urlopen(request, *, timeout):
        captured["body"] = json.loads(request.data)
        return Response()

    monkeypatch.setenv("OPENAI_IMAGE_MODEL", "gpt-6.1-sol")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    pdf_path = tmp_path / "kit.pdf"
    pdf_path.write_bytes(b"%PDF-test")
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://wawapii.com",
        api_key="shared-test-key",
        model="text-model",
        wire_api="chat_completions",
    ))

    result = docflow_module._multimodal_request(pdf_path, pdf_path.name, client)

    assert result["visible_text"] == "GQ Media Kit"
    attachment = captured["body"]["messages"][1]["content"][1]
    assert attachment["type"] == "file"
    assert attachment["file"]["filename"] == "kit.pdf"
    assert attachment["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_pdf_extraction_uses_mineru_then_gpt_multimodal_model(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "kit.pdf"
    source.write_bytes(b"pdf")
    captured = {}
    monkeypatch.setattr(docflow_module, "_mineru_extract_text", lambda _path, _filename: "GQ Media Kit\nFull Page $5,000")

    def fake_text(text, _client, *, model_name):
        captured.update(text=text, model_name=model_name)
        return {
            "visible_text": text,
            "media_name": "GQ",
            "extracted_fields": [{"field": "标题", "value": "Media Kit", "evidence": "Media Kit"}],
            "placements": [{"fields": [{"field": "placement_name", "value": "Full Page", "evidence": "Full Page"}]}],
        }

    monkeypatch.setattr(docflow_module, "_vision_from_text", fake_text)
    monkeypatch.setenv("OPENAI_IMAGE_MODEL", "gpt-6.1-sol")
    for name in (
        "DOCFLOW_PDF_LLM_MODEL", "DOCFLOW_PDF_LLM_BASE_URL", "DOCFLOW_PDF_LLM_API_KEY",
        "DOCFLOW_PDF_LLM_WIRE_API",
    ):
        monkeypatch.delenv(name, raising=False)
    processor = DocFlowProcessor(
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
        client_factory=lambda: object(),
    )

    result = processor._extract(source, source.name, b"pdf")

    assert result["extraction_method"] == "mineru+gpt-6.1-sol"
    assert result["media_name"] == "GQ"
    assert len(result["placements"]) == 1
    assert captured == {"text": "GQ Media Kit\nFull Page $5,000", "model_name": "gpt-6.1-sol"}


def test_pdf_extraction_uses_dedicated_deepseek_configuration(monkeypatch) -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://wawapii.com",
        api_key="shared-test-key",
        model="codex-auto-review",
        wire_api="chat_completions",
    ))
    monkeypatch.setenv("DOCFLOW_PDF_LLM_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_MODEL", "deepseek-flash")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_TIMEOUT_SECONDS", "120")

    selected, model, timeout, chunk_chars, workers, retries = docflow_module._pdf_extraction_client(client)

    assert model == "deepseek-flash"
    assert selected.settings.base_url == "https://api.deepseek.com"
    assert selected.settings.api_key == "deepseek-test-key"
    assert selected.settings.wire_api == "chat_completions"
    assert selected.settings.timeout_seconds == timeout == 60
    assert chunk_chars == 16000
    assert workers == 1
    assert retries == 1


def test_pdf_timeout_has_sixty_second_hard_limit(monkeypatch) -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://wawapii.com",
        api_key="shared-test-key",
        model="codex-auto-review",
    ))
    monkeypatch.setenv("DOCFLOW_PDF_LLM_TIMEOUT_SECONDS", "300")
    _selected, _model, timeout, _chunk_chars, _workers, _retries = docflow_module._pdf_extraction_client(client)
    assert timeout == 60


def test_text_routing_and_web_research_use_dedicated_deepseek(monkeypatch, tmp_path: Path) -> None:
    original_client = docflow_module.OpenAICompatibleClient
    calls = []

    class CapturingClient:
        def __init__(self, settings):
            self.settings = settings

        def complete(self, system, _user, *, max_tokens, model_name=None):
            calls.append((system, self.settings.model, self.settings.base_url, model_name, max_tokens))
            if system.startswith("Classify a document"):
                return json.dumps({"targets": ["media"], "reason": "test", "evidence": "test"})
            return json.dumps({"fields": []})

        @staticmethod
        def _json_object(value):
            return original_client._json_object(value)

    monkeypatch.setattr(docflow_module, "OpenAICompatibleClient", CapturingClient)
    monkeypatch.setenv("DOCFLOW_PDF_LLM_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_MODEL", "deepseek-flash")
    monkeypatch.setenv("DOCFLOW_PDF_LLM_WIRE_API", "chat_completions")
    source_client = original_client(ModelSettings(
        base_url="https://wawapii.com",
        api_key="shared-test-key",
        model="gpt-6.1-sol",
        wire_api="chat_completions",
    ))
    processor = _processor(
        tmp_path,
        client_factory=lambda: source_client,
    )

    route = processor._route("ambiguous.pdf", "media kit", "auto")
    research = processor._research_web("SLAS", SAMPLE_TEXT, [], seed_url=PAGE_URL)

    assert route["targets"] == ["media"]
    assert route["llm_used"] is False
    assert research["status"] == "succeeded"
    assert len(calls) == 1
    assert calls[0][1:4] == ("deepseek-flash", "https://api.deepseek.com", "deepseek-flash")


def test_web_research_fetches_candidate_sites_concurrently(tmp_path: Path) -> None:
    urls = ["https://publisher.example.com/", "https://publisher.example.net/"]
    barrier = threading.Barrier(len(urls))

    def fetch(url: str) -> dict:
        barrier.wait(timeout=2)
        return {
            "candidate_url": url,
            "final_url": url,
            "status": "fetched",
            "title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-18T00:00:00+00:00",
            "page_text": "SLAS Sponsorship Opportunities",
        }

    processor = _processor(
        tmp_path,
        web_fetcher=fetch,
        client_factory=lambda: None,
    )
    processor.web_searcher = lambda _query: {"status": "succeeded", "urls": urls}

    result = processor._research_web("SLAS", SAMPLE_TEXT, [])

    assert result["status"] == "llm_unavailable"
    assert len(result["pages"]) == len(urls)


def test_text_extraction_prompt_has_compact_json_contract_and_keeps_mineru_text() -> None:
    source = "BCN\n\nBranded Article: €11,250"
    captured = {}

    class CapturingClient:
        def complete(self, system, user, *, max_tokens, model_name):
            captured.update(system=system, request=json.loads(user), max_tokens=max_tokens, model_name=model_name)
            return json.dumps({
                "media_name": "BCN",
                "media_name_evidence": "BCN",
                "extracted_fields": [],
                "placements": [],
            })

    result = docflow_module._vision_from_text(source, CapturingClient(), model_name="deepseek-flash")

    assert result["visible_text"] == source
    assert captured["model_name"] == "deepseek-flash"
    assert "visible_text" in captured["system"]
    assert captured["request"]["source_text"] == source
    assert set(captured["request"]["allowed_placement_fields"]) == set(PLACEMENT_FIELDS)


def test_image_extraction_prompt_uses_compact_reference_sections(tmp_path: Path, monkeypatch) -> None:
    resources = tmp_path / "resources"
    resources.mkdir()
    prompt_file = resources / "long_prompt.txt"
    prompt_file.write_text(
        "# Reference\n\n## 核心规则\nkeep this principle\n\n## 术语\nkeep this term\n\n"
        "## 字段定义与填写规则\nlarge unused table\n"
        + "unused details " * 500,
        encoding="utf-8",
    )
    monkeypatch.setattr(docflow_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(docflow_module, "MEDIA_EXTRACTION_PROMPT_FILE", "long_prompt.txt")

    prompt = docflow_module._extraction_prompt("source image")

    assert "keep this principle" in prompt
    assert "keep this term" in prompt
    assert "large unused table" not in prompt
    assert "unused details" not in prompt
    assert len(prompt) < 5000


def test_pdf_markdown_splits_large_tables_with_the_header_repeated() -> None:
    header = "<tr><td>Offer</td><td>Price</td></tr>"
    rows = [f"<tr><td>Tier {index}</td><td>{'x' * 1200}</td></tr>" for index in range(3)]
    source = "<table>" + header + "".join(rows) + "</table>"

    chunks = docflow_module._split_pdf_markdown(source, 2000)

    assert len(chunks) == 3
    assert all(header in chunk for chunk in chunks)
    assert all(sum(f"Tier {index}" in chunk for chunk in chunks) == 1 for index in range(3))


def test_pdf_markdown_keeps_normal_document_as_single_request() -> None:
    source = "# Media Kit\n\n" + "A source paragraph. " * 30 + "\n\n<table><tr><td>Offer</td></tr></table>"

    chunks = docflow_module._split_pdf_markdown(source, 16000)

    assert len(chunks) == 1
    assert docflow_module._normalize_text(chunks[0]) == docflow_module._normalize_text(source)


def test_mineru_headers_include_configured_credentials(monkeypatch) -> None:
    monkeypatch.setenv("MINERU_API_TOKEN", "token")
    monkeypatch.setenv("MINERU_ACCESS_KEY", "access")
    monkeypatch.setenv("MINERU_SECRET_KEY", "secret")

    headers = docflow_module._mineru_headers()

    assert headers["Authorization"] == "Bearer token"
    assert headers["X-Access-Key"] == "access"
    assert headers["X-Secret-Key"] == "secret"


def test_mineru_open_reports_network_reason_and_proxy_fallback(monkeypatch) -> None:
    import urllib.error
    import urllib.request

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)

    def failing_urlopen(_request, *, timeout):
        raise urllib.error.URLError("DNS unavailable")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    request = urllib.request.Request("https://mineru.test/api")
    try:
        docflow_module._mineru_open(request, timeout=1, attempts=1)
    except urllib.error.URLError as exc:
        assert "DNS unavailable" in str(exc)
        assert "已尝试系统网络配置" in str(exc)
    else:
        raise AssertionError("expected MinerU network failure")


def test_mineru_precise_upload_and_list_result_are_supported(tmp_path: Path, monkeypatch) -> None:
    import urllib.request

    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, mode="w") as archive:
        payload = b"MinerU markdown"
        archive.writestr("full.md", payload)
    archive_bytes = archive_buffer.getvalue()
    responses = iter([
        {"code": 0, "data": {"batch_id": "batch-1", "file_urls": ["https://upload.test/file"]}},
        None,
        {"code": 0, "data": {"extract_result": [{"file_name": "kit.pdf", "state": "done", "full_zip_url": "https://cdn.test/result.zip"}]}},
        archive_bytes,
    ])

    class Response:
        status = 200

        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            if isinstance(self.payload, bytes):
                return self.payload
            return json.dumps(self.payload).encode("utf-8")

    captured = []

    def fake_urlopen(request, *, timeout):
        captured.append(request)
        item = next(responses)
        return Response(item if item is not None else {"uploaded": True})

    monkeypatch.setenv("MINERU_API_TOKEN", "token")
    monkeypatch.setenv("MINERU_ACCESS_KEY", "access")
    monkeypatch.setenv("MINERU_SECRET_KEY", "secret")
    monkeypatch.setenv("MINERU_POLL_SECONDS", "1")

    def fake_open(request, *, timeout):
        captured.append(request)
        item = next(responses)
        return Response(item if item is not None else {"uploaded": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    source = tmp_path / "kit.pdf"
    source.write_bytes(b"pdf")

    text = docflow_module._mineru_extract_text(source, source.name)

    assert text == "MinerU markdown"
    upload = next(request for request in captured if request.full_url == "https://upload.test/file")
    assert upload.get_header("Content-type") == ""


def test_currency_needs_explicit_currency_evidence() -> None:
    assert not _currency_evidence_matches("USD", "Corporate Partner Program - Tier 1 ($5,500)")
    assert _currency_evidence_matches("USD", "Corporate Partner Program - Tier 1: USD 5,500")


def test_tavily_search_uses_configured_api_key(monkeypatch, tmp_path: Path) -> None:
    import httpx

    captured = {}

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"results": [
                {"url": PAGE_URL, "title": "SLAS Sponsorship Opportunities", "raw_content": PAGE_EVIDENCE},
                {"url": "http://example.org/"},
            ]}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(client_options=kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def post(url, *, json):
            captured.update(url=url, body=json)
            return Response()

    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    monkeypatch.setattr(httpx, "Client", FakeClient)
    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )

    result = processor._search_web("SLAS media sponsorship")

    assert result == {
        "status": "succeeded",
        "urls": [PAGE_URL],
        "pages": [{"url": PAGE_URL, "title": "SLAS Sponsorship Opportunities", "raw_content": PAGE_EVIDENCE}],
    }
    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["body"]["api_key"] == "test-tavily-key"
    assert captured["body"]["query"] == "SLAS media sponsorship"
    assert captured["body"]["include_raw_content"] == "markdown"
    assert captured["client_options"]["proxy"] == "http://127.0.0.1:10808"
    assert captured["client_options"]["trust_env"] is False


def test_docflow_database_name_uses_admin_postgres_without_sharing_release_db(monkeypatch) -> None:
    admin_url = "postgresql://user:password@db.example:5432/postgres?sslmode=require"
    monkeypatch.setenv("RAG_DATABASE_URL", admin_url)
    monkeypatch.setenv("DOCFLOW_DATABASE_NAME", "docflow_dev")
    monkeypatch.delenv("DOCFLOW_DATABASE_URL", raising=False)

    assert _default_database_url() == (
        "postgresql://user:password@db.example:5432/docflow_dev?sslmode=require",
        admin_url,
    )


def test_docflow_database_name_rejects_invalid_identifier(monkeypatch) -> None:
    monkeypatch.setenv("RAG_DATABASE_URL", "postgresql://user:password@db.example:5432/postgres")
    monkeypatch.setenv("DOCFLOW_DATABASE_NAME", "docflow/dev")
    monkeypatch.delenv("DOCFLOW_DATABASE_URL", raising=False)

    try:
        _default_database_url()
    except DocFlowStoreError as exc:
        assert "DOCFLOW_DATABASE_NAME" in str(exc)
    else:
        raise AssertionError("invalid database names must be rejected")


def test_postgres_contract_is_persisted_in_isolated_store(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    result = processor.process_bytes(b"sample-image", "test1.png")

    with sqlite3.connect(processor.store.sqlite_path) as connection:
        media_count = connection.execute("SELECT count(*) FROM docflow_media").fetchone()[0]
        document_count = connection.execute("SELECT count(*) FROM docflow_documents").fetchone()[0]
        job = connection.execute(
            "SELECT extraction_status, web_research_status, supplement_json FROM docflow_jobs"
        ).fetchone()
        placement_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(docflow_placements)")
        }

    assert (media_count, document_count) == (1, 1)
    assert job[0:2] == ("succeeded", "succeeded")
    assert json.loads(job[2])["media_placement_info"] == []
    assert json.loads(job[2])["publication_date"]["source"] == "unavailable"
    assert set(DB_COLUMNS.values()).issubset(placement_columns)
    assert result["document_id"].startswith("doc_")
    assert result["version_id"].startswith("version_")


def test_docflow_upload_and_download_api_accepts_new_media_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "app-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)

    response = client.post(
        "/api/docflow/jobs",
        data={"target": "media", "media_id": "fresh:media.7"},
        files={"file": ("new.png", b"sample-image", "image/png")},
    )

    assert response.status_code == 201
    result = response.json()
    assert result["media_created"] is True
    assert result["media_id"] == "fresh:media.7"
    download = client.get(result["archive_url"])
    assert download.status_code == 200
    assert download.content.startswith(b"\x1f\x8b")
    records = client.get("/api/docflow/records")
    assert records.status_code == 200
    assert records.json()["database"].endswith("docflow.sqlite3")
    assert records.json()["items"][0]["route_targets"] == ["media"]


def test_docflow_versions_rollback_as_new_immutable_snapshot(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    first = processor.process_bytes(b"version one", "slas-v1.png", target="media")
    second = processor.process_bytes(
        b"version two", "slas-v2.png", target="media",
        version_of_document_id=first["document_id"],
    )

    restored = processor.rollback_version(first["document_id"], first["version_id"])
    versions = processor.store.list_versions(first["document_id"])
    current = processor.store.current_version(first["document_id"])
    snapshot = processor.store.get_version(first["document_id"], restored["version_id"])

    assert second["version_number"] == 2
    assert restored["version_number"] == 3
    assert restored["parent_version_id"] == second["version_id"]
    assert restored["restored_from_version_id"] == first["version_id"]
    assert current["version_id"] == restored["version_id"]
    assert len(versions) == 3
    assert {item["version_id"] for item in versions} == {first["version_id"], second["version_id"], restored["version_id"]}
    assert snapshot["content_sha256"] == first["content_sha256"]
    assert snapshot["extraction_fields"] == first["extracted_fields"]
    assert snapshot["supplement_json"] == processor.store.get_version(first["document_id"], first["version_id"])["supplement_json"]
    assert Path(restored["archive_path"]).is_file()
    with tarfile.open(restored["archive_path"], "r:gz") as archive:
        names = archive.getnames()
        restored_file = next(name for name in names if name.endswith("slas-v1.png"))
        assert archive.extractfile(restored_file).read() == b"version one"
        explanation = next(name for name in names if name.endswith("说明.md"))
        assert restored["version_id"] in archive.extractfile(explanation).read().decode("utf-8")


def test_stale_parent_cannot_publish_noncurrent_docflow_version(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    first = processor.process_bytes(b"version one", "slas-v1.png", target="media")
    try:
        processor.store.save_version(
            first["document_id"],
            "version_stale_parent_test",
            parent_version_id="version_stale_parent_test",
            restored_from_version_id=None,
            created_at="2026-11-18T00:00:00+00:00",
            make_current=True,
            expected_current_version_id="version_not_current",
        )
    except DocFlowStoreError as exc:
        assert "当前版本已变化" in str(exc)
    else:
        raise AssertionError("stale version imports must not silently become non-current history entries")
    assert [item["version_id"] for item in processor.store.list_versions(first["document_id"])] == [first["version_id"]]


def test_rollback_restores_missing_local_object_from_tos(tmp_path: Path, monkeypatch) -> None:
    content = b"TOS backed original"
    content_hash = hashlib.sha256(content).hexdigest()
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {
        "status": "uploaded",
        "uri": f"tos://test-bucket/docflow-dev/objects/{content_hash}",
    }
    first = processor.process_bytes(content, "tos-original.png", target="media")
    object_path = processor._content_object_path(content_hash, "tos-original.png")
    object_path.unlink()
    captured = {}

    class FakeTosClient:
        def __init__(self, access_key, secret_key, endpoint, region):
            captured.update(access_key=access_key, secret_key=secret_key, endpoint=endpoint, region=region)

        def get_object_to_file(self, bucket, key, file_path):
            captured.update(bucket=bucket, key=key)
            Path(file_path).write_bytes(content)

    monkeypatch.setenv("TOS_BUCKET", "test-bucket")
    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))

    restored = processor.rollback_version(first["document_id"], first["version_id"])

    assert object_path.read_bytes() == content
    assert restored["content_sha256"] == content_hash
    assert captured["bucket"] == "test-bucket"
    assert captured["key"] == f"docflow-dev/objects/{content_hash}"


def test_candidate_review_controls_confirmed_relation_only(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    first = processor.process_bytes(b"original media kit", "original.png", target="media")
    try:
        processor.process_bytes(b"original media kit", "copy.png", target="media")
    except DocFlowDuplicateError:
        pass
    else:
        raise AssertionError("an identical file must not be imported twice")
    assert processor.store.find_successful_document_by_hash(first["content_sha256"])["document_id"] == first["document_id"]
    assert processor.store.list_relationships() == []

    similar_processor = _processor(
        tmp_path / "placements",
        extractor=_placement_extractor(5000),
    )
    similar_one = similar_processor.process_bytes(b"placement A", "placement-a.png", target="media")
    similar_two = similar_processor.process_bytes(
        b"placement B", "placement-b.png", target="media",
    )
    near = next(item for item in similar_two["candidates"] if item["candidate_type"] == "near_duplicate")
    assert near["status"] == "pending"
    assert near["details"]["placements"][0]["field_differences"] == []

    similar_processor.extractor = _placement_extractor(7500)
    conflicting = similar_processor.process_bytes(b"placement C", "placement-c.png", target="media")
    conflict = next(item for item in conflicting["candidates"] if item["candidate_type"] == "conflict")
    difference = conflict["details"]["placements"][0]["field_differences"][0]
    assert difference["field"] == "rate_card"
    assert difference["new_value"] == 7500
    assert difference["matched_value"] == 5000
    assert difference["new_source"]["evidence"] == "USD 7,500"
    assert difference["matched_source"]["evidence"] == "USD 5,000"

    period_processor = _processor(
        tmp_path / "periods",
        extractor=_placement_extractor(5000, inventory_note="Valid 2026-01-01 to 2026-03-31"),
    )
    period_processor.process_bytes(b"period one", "period-one.png", target="media")
    period_processor.extractor = _placement_extractor(7500, inventory_note="Valid 2026-04-01 to 2026-06-30")
    period_result = period_processor.process_bytes(b"period two", "period-two.png", target="media")
    period_candidate = period_result["candidates"][0]
    assert period_candidate["candidate_type"] == "low_confidence"
    assert period_candidate["details"]["placements"][0]["non_overlapping_periods"] is True
    assert "不直接判为同时冲突" in period_candidate["reason"]

    similar_processor.extractor = _placement_extractor(9000, "Mobile Homepage Takeover")
    distinct = similar_processor.process_bytes(b"different placement", "different-placement.png", target="media")
    assert distinct["candidates"] == []
    confirmed = similar_processor.store.decide_candidate(near["candidate_id"], "confirmed")
    assert confirmed["status"] == "confirmed"
    relationships = similar_processor.store.list_relationships(document_id=similar_two["document_id"])
    assert len(relationships) == 1
    assert {relationships[0]["new_document_id"], relationships[0]["matched_document_id"]} == {
        similar_one["document_id"], similar_two["document_id"],
    }
    assert relationships[0]["new_field_sources"]["placement_name"]["evidence"] == "Digital Newsletter Sponsorship"


def test_health_check_keeps_existing_document_and_schedules_loser_snapshot(tmp_path: Path) -> None:
    processor = _processor(
        tmp_path,
        extractor=_placement_extractor(5000),
        client_factory=lambda: None,
    )
    existing = processor.process_bytes(b"health A", "health-a.png", target="media")
    incoming = processor.process_bytes(b"health B", "health-b.png", target="media")
    candidate = next(item for item in incoming["candidates"] if item["candidate_type"] == "near_duplicate")

    class HealthClient:
        def complete(self, _system: str, user: str, *, max_tokens: int, model_name: str) -> str:
            request = json.loads(user)
            assert max_tokens == 700
            assert model_name == "test-model"
            assert request["new_document"]["processed_markdown"]
            assert request["existing_document"]["processed_markdown"]
            assert request["quick_match_evidence"]["method"] == "BM25"
            assert request["quick_match_evidence"]["matched_fields"]
            return json.dumps({
                "needs_review": False,
                "confidence": 0.96,
                "preferred_document_id": request["existing_document"]["document_id"],
                "reason": "已有版本发布时间更早且字段相同",
                "evidence": [{
                    "field": "rate_card",
                    "new_quote": "Annual sponsorship rate: USD 5,000",
                    "old_quote": "Annual sponsorship rate: USD 5,000",
                }],
            })

    processor.client_factory = lambda: HealthClient()
    original_text_client = docflow_module._docflow_text_client
    docflow_module._docflow_text_client = lambda client: (client, "test-model", 10)
    try:
        resolved = processor.health_check_document(incoming["document_id"], incoming["version_id"])
    finally:
        docflow_module._docflow_text_client = original_text_client

    assert resolved[0]["preferred_document_id"] == existing["document_id"]
    processed_version = processor.store.current_version(existing["document_id"])
    assert processed_version["version_id"] != existing["version_id"]
    assert processor.store.record_state(existing["document_id"], processed_version["version_id"])["status"] == "processed"
    assert processor.store.record_state(existing["document_id"], existing["version_id"])["status"] == "pending_delete"
    relationships = processor.store.list_relationships(document_id=incoming["document_id"])
    assert len(relationships) == 1
    assert relationships[0]["candidate_id"] == candidate["candidate_id"]
    versions = processor.store.list_versions(incoming["document_id"])
    assert len(versions) == 2
    pending = processor.store.get_version(incoming["document_id"], versions[0]["version_id"])
    assert versions[0]["version_number"] == 2
    records, _ = processor.store.list_jobs(status="pending_delete")
    assert len(records) == 3
    assert {item["document_id"] for item in records} == {existing["document_id"], incoming["document_id"]}
    assert all(item["record_state"] == "pending_delete" for item in records)
    assert all(item["delete_after"] and item["purge_after"] for item in records)
    tasks = processor.store.list_health_tasks()
    assert tasks[0]["status"] == "completed"
    assert not tasks[0]["new_is_current"]
    assert not tasks[0]["matched_is_current"]
    assert pending is not None


def test_media_conflict_health_task_requires_human_and_uses_verified_evidence_fallback(tmp_path: Path) -> None:
    def extractor(path, filename, raw):
        rate = 5000 if filename == "old.pdf" else 5500
        return _placement_extractor(rate)(path, filename, raw)

    processor = _processor(tmp_path, extractor=extractor)
    existing = processor.process_bytes(b"conflict old", "old.pdf", target="media")
    incoming = processor.process_bytes(
        b"conflict new", "new.pdf", target="media",
        media_id=existing["media_id"],
    )
    candidate, = [
        item for item in incoming["candidates"]
        if item["candidate_type"] == "conflict"
    ]

    class HealthClient:
        def complete(self, _system: str, user: str, **_kwargs) -> str:
            request = json.loads(user)
            assert "Annual sponsorship rate: USD 5,000." in request["existing_document"]["processed_markdown"]
            assert any(
                item["evidence"] == "USD 5,000"
                for item in request["quick_match_evidence"]["matched_fields"]
            )
            return json.dumps({
                "needs_review": False,
                "confidence": 0.99,
                "preferred_document_id": request["new_document"]["document_id"],
                "reason": "新版本看起来更准确",
                "evidence": [{"field": "rate_card", "new_quote": "缺失", "old_quote": "无效"}],
            })

    processor.client_factory = lambda: HealthClient()
    original_text_client = docflow_module._docflow_text_client
    docflow_module._docflow_text_client = lambda client: (client, "test-model", 10)
    try:
        assert processor.health_check_document(incoming["document_id"], incoming["version_id"]) == []
    finally:
        docflow_module._docflow_text_client = original_text_client

    task = next(item for item in processor.store.list_health_tasks() if item["candidate_id"] == candidate["candidate_id"])
    assert task["status"] == "pending_review"
    assert "模型引文不完整" in task["reason"]
    evidence = task["decision"]["evidence"]
    assert any(
        item["field"] == "rate_card"
        and item["new_quote"] == "USD 5,500"
        and item["old_quote"] == "USD 5,000"
        for item in evidence
    )
    assert processor.store.record_state(incoming["document_id"], incoming["version_id"])["status"] == "pending_review"


def test_health_summary_serializes_postgres_decimal_fields(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    summary = processor._health_document_summary({
        "document_id": "doc_test",
        "version_id": "version_test",
        "filename": "source.pdf",
        "content_sha256": "",
        "extraction_fields": [{"field": "rate_card", "value": Decimal("5000.25")}],
        "placements": [{"rate_card": Decimal("5000.25")}],
    })

    encoded = json.dumps(summary)

    assert '"rate_card": "5000.25"' in encoded


def test_health_queue_persists_manual_fallback_when_model_is_unavailable(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5000), client_factory=lambda: None)
    processor.process_bytes(b"health queued A", "health-queued-a.png", target="media")
    incoming = processor.process_bytes(b"health queued B", "health-queued-b.png", target="media")

    result = processor.process_health_tasks()

    assert result["processed"] == 1
    task = processor.store.list_health_tasks()[0]
    assert task["status"] == "pending_review"
    records, _ = processor.store.list_jobs(status="pending_review")
    assert records[0]["document_id"] == incoming["document_id"]
    assert "未配置" in records[0]["record_state_reason"]


def test_human_health_decision_keeps_selected_document_and_delays_loser(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5000), client_factory=lambda: None)
    existing = processor.process_bytes(b"human health A", "human-a.png", target="media")
    incoming = processor.process_bytes(b"human health B", "human-b.png", target="media")
    candidate = next(item for item in incoming["candidates"] if item["candidate_type"] == "near_duplicate")
    processor.process_health_tasks()
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    app.state.docflow = processor

    response = TestClient(app).post(
        f"/api/docflow/health-tasks/{candidate['candidate_id']}/decision",
        json={"preferred_document_id": existing["document_id"]},
    )

    assert response.status_code == 200
    result = response.json()
    assert result["preferred_document_id"] == existing["document_id"]
    processed_version = processor.store.current_version(existing["document_id"])
    assert processed_version["version_id"] != existing["version_id"]
    assert processor.store.record_state(existing["document_id"], processed_version["version_id"])["status"] == "processed"
    assert processor.store.record_state(existing["document_id"], existing["version_id"])["status"] == "pending_delete"
    loser_versions = processor.store.list_versions(incoming["document_id"])
    assert len(loser_versions) == 2
    assert processor.store.record_state(incoming["document_id"], loser_versions[0]["version_id"])["status"] == "pending_delete"
    assert processor.store.list_health_tasks()[0]["status"] == "completed"


def test_stale_health_candidate_is_closed_without_false_version_error(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5000), client_factory=lambda: None)
    existing = processor.process_bytes(b"stale health A", "stale-a.png", target="media")
    incoming = processor.process_bytes(b"stale health B", "stale-b.png", target="media")
    candidate = next(item for item in incoming["candidates"] if item["candidate_type"] == "near_duplicate")
    processor.process_health_tasks()
    processor.process_bytes(
        b"stale health C", "stale-c.png", target="media",
        version_of_document_id=incoming["document_id"],
    )
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    app.state.docflow = processor

    response = TestClient(app).post(
        f"/api/docflow/health-tasks/{candidate['candidate_id']}/decision",
        json={"preferred_document_id": existing["document_id"]},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "stale"
    task = processor.store.list_health_tasks()[0]
    assert task["status"] == "completed"
    assert task["decision"]["stale"] is True
    stale_candidate = next(
        item for item in processor.store.list_candidates(document_id=incoming["document_id"])
        if item["candidate_id"] == candidate["candidate_id"]
    )
    assert stale_candidate["status"] == "rejected"


def test_health_task_decision_serializes_decimal_values(tmp_path: Path) -> None:
    processor = _processor(tmp_path, extractor=_placement_extractor(5000), client_factory=lambda: None)
    processor.process_bytes(b"decimal health A", "decimal-a.png", target="media")
    incoming = processor.process_bytes(b"decimal health B", "decimal-b.png", target="media")
    candidate = next(item for item in incoming["candidates"] if item["candidate_type"] == "near_duplicate")
    processor.store.finish_health_task(
        candidate["candidate_id"], "pending_review", decision={"score": Decimal("0.95")},
    )
    task = processor.store.list_health_tasks()[0]
    assert task["decision"] == {"score": "0.95"}


def test_record_processing_status_filter_covers_extraction_and_tos(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    processor.process_bytes(b"filter success", "success.png", target="media")
    processor.tos_uploader = lambda *_args: {"status": "failed", "reason": "test failure"}
    processor.process_bytes(b"filter tos failure", "tos-failure.png", target="media")

    uploaded, uploaded_total = processor.store.list_jobs(processing_status="tos_uploaded")
    tos_failed, failed_total = processor.store.list_jobs(processing_status="tos_failed")
    extracted, extracted_total = processor.store.list_jobs(processing_status="extraction_succeeded")

    assert uploaded_total == 1 and uploaded[0]["filename"] == "success.png"
    assert failed_total == 1 and tos_failed[0]["filename"] == "tos-failure.png"
    assert extracted_total == 2


def test_record_delete_hides_record_and_preserves_tos_for_recovery_window(tmp_path: Path, monkeypatch) -> None:
    captured = {}

    class FakeTosClient:
        def __init__(self, access_key, secret_key, endpoint, region):
            pass

        def delete_object(self, bucket, key):
            captured.update(bucket=bucket, key=key)

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {
        "status": "uploaded",
        "uri": "tos://test-bucket/docflow-dev/objects/source.pdf",
    }
    result = processor.process_bytes(b"delete-me", "delete.pdf", target="media")
    records, _ = processor.store.list_jobs()
    job_id = records[0]["job_id"]

    deleted = processor.delete_jobs([job_id])

    assert deleted == {"deleted": 1, "tos_deleted": 0, "errors": []}
    assert captured == {}
    records, _ = processor.store.list_jobs(status="pending_delete")
    assert records[0]["job_id"] == job_id
    assert records[0]["delete_after"]
    assert records[0]["purge_after"]
    regular, total = processor.store.list_jobs()
    assert regular == [] and total == 0

    hidden = processor.soft_delete_jobs([job_id])
    assert hidden == {"deleted": 1, "tos_deleted": 0, "errors": []}
    assert captured == {}
    pending, pending_total = processor.store.list_jobs(status="pending_delete")
    deleted_rows, deleted_total = processor.store.list_jobs(status="deleted")
    assert pending == [] and pending_total == 0
    assert deleted_total == 1 and deleted_rows[0]["job_id"] == job_id
    assert deleted_rows[0]["purge_after"]


def test_record_delete_preserves_shared_tos_object_during_recovery_window(tmp_path: Path, monkeypatch) -> None:
    captured = []

    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def delete_object(self, bucket, key):
            captured.append((bucket, key))

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {"status": "uploaded", "uri": "tos://shared-bucket/objects/shared.pdf"}
    processor.process_bytes(b"shared object A", "shared-a.pdf", target="media")
    processor.process_bytes(b"shared object B", "shared-b.pdf", target="media")
    records, _ = processor.store.list_jobs()
    first, second = records

    one = processor.delete_jobs([first["job_id"]])
    assert one == {"deleted": 1, "tos_deleted": 0, "errors": []}
    assert captured == []
    two = processor.delete_jobs([second["job_id"]])
    assert two == {"deleted": 1, "tos_deleted": 0, "errors": []}
    assert captured == []


def test_record_delete_does_not_call_tos_before_retention_expires(tmp_path: Path, monkeypatch) -> None:
    class FailingTosClient:
        def __init__(self, *_args):
            pass

        def delete_object(self, *_args):
            raise RuntimeError("TOS bucket access denied")

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FailingTosClient))
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {"status": "uploaded", "uri": "tos://bucket/objects/fail.pdf"}
    result = processor.process_bytes(b"delete failure", "delete-failure.pdf", target="media")
    records, _ = processor.store.list_jobs()

    deleted = processor.delete_jobs([records[0]["job_id"]])

    assert deleted == {"deleted": 1, "tos_deleted": 0, "errors": []}
    records, _ = processor.store.list_jobs()
    assert records == []
    pending, _ = processor.store.list_jobs(status="pending_delete")
    assert pending[0]["record_state"] == "pending_delete"


def test_terminal_records_are_hidden_until_confirmed_permanent_delete(tmp_path: Path, monkeypatch) -> None:
    deleted_objects = []

    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def delete_object(self, bucket, key):
            deleted_objects.append((bucket, key))

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {"status": "uploaded", "uri": "tos://bucket/objects/final.pdf"}
    result = processor.process_bytes(b"terminal record", "terminal.pdf", target="media")
    records, _ = processor.store.list_jobs()
    assert len(records) == 1
    job_id = records[0]["job_id"]

    assert processor.delete_jobs([job_id])["deleted"] == 1
    visible, total = processor.store.list_jobs()
    terminal, terminal_total = processor.store.list_jobs(status="terminal")
    assert visible == [] and total == 0
    assert terminal_total == 1 and terminal[0]["record_state"] == "pending_delete"

    removed = processor.permanently_delete_jobs([job_id])

    assert removed == {
        "deleted_versions": 1,
        "deleted_documents": 1,
        "tos_deleted": 1,
        "shared_objects_retained": 0,
        "errors": [],
    }
    assert deleted_objects == [("bucket", "objects/final.pdf")]
    terminal, terminal_total = processor.store.list_jobs(status="terminal")
    assert terminal == [] and terminal_total == 0


def test_pending_delete_records_are_hidden_from_regular_list_and_in_terminal_queue(tmp_path: Path) -> None:
    processor = _processor(tmp_path)
    result = processor.process_bytes(b"pending queue item", "pending-queue.txt", target="knowledge_base")
    records, _ = processor.store.list_jobs(search="pending-queue.txt")
    processor.store.set_record_state(
        result["document_id"], result["version_id"], "pending_delete",
        reason="duplicate",
        delete_after=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
    )

    visible, total = processor.store.list_jobs(search="pending-queue.txt")
    queue, queue_total = processor.store.list_jobs(status="terminal", search="pending-queue.txt")

    assert len(records) == 1
    assert visible == [] and total == 0
    assert queue_total == 1 and queue[0]["record_state"] == "pending_delete"


def test_tos_delete_rejects_non_success_response(monkeypatch) -> None:
    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def delete_object(self, *_args):
            return SimpleNamespace(status_code=403, request_id="req-denied")

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))

    try:
        DocFlowProcessor._delete_tos_object("tos://bucket/objects/denied.pdf")
    except DocFlowError as exc:
        assert "HTTP 403" in str(exc)
        assert "req-denied" in str(exc)
    else:
        raise AssertionError("non-success TOS delete response must be reported")


def test_lifecycle_uses_soft_delete_then_purges_after_recovery_window(tmp_path: Path, monkeypatch) -> None:
    deleted_objects = []

    class FakeTosClient:
        def __init__(self, *_args):
            pass

        def delete_object(self, bucket, key):
            deleted_objects.append((bucket, key))

    monkeypatch.setenv("TOS_ACCESS_KEY", "test-access")
    monkeypatch.setenv("TOS_SECRET_KEY", "test-secret")
    monkeypatch.setitem(sys.modules, "tos", SimpleNamespace(TosClientV2=FakeTosClient))
    processor = _processor(tmp_path)
    processor.tos_uploader = lambda *_args: {"status": "uploaded", "uri": "tos://bucket/objects/lifecycle.pdf"}
    result = processor.process_bytes(b"lifecycle", "lifecycle.pdf", target="media")
    version_archive = Path(result["archive_path"])
    media_archive = tmp_path / "output" / f"{result['media_id']}.tar.gz"
    assert version_archive.is_file() and media_archive.is_file()
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    processor.store.set_record_state(
        result["document_id"], result["version_id"], "pending_delete",
        reason="测试重复候选", delete_after=(base - timedelta(seconds=1)).isoformat(),
        purge_after=(base + timedelta(days=16)).isoformat(),
    )

    first = processor.process_due_lifecycle(now=base)
    assert first["marked_deleted"] == 1
    state = processor.store.record_state(result["document_id"], result["version_id"])
    assert state["status"] == "deleted"
    assert datetime.fromisoformat(state["purge_after"]) == base + timedelta(days=15)
    assert deleted_objects == []

    second = processor.process_due_lifecycle(now=base + timedelta(days=15, seconds=1))
    assert second["purged_objects"] == 1
    assert processor.store.record_state(result["document_id"], result["version_id"])["status"] == "purged"
    assert deleted_objects == [("bucket", "objects/lifecycle.pdf")]
    assert not version_archive.exists()
    assert not media_archive.exists()


def test_docflow_api_blocks_duplicate_uploads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "api-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)

    one = client.post("/api/docflow/jobs", data={"target": "media"}, files={"file": ("one.png", b"same bytes", "image/png")})
    two = client.post("/api/docflow/jobs", data={"target": "media"}, files={"file": ("two.png", b"same bytes", "image/png")})
    assert one.status_code == 201
    assert two.status_code == 409
    assert "one.png" in two.json()["detail"]["message"]
    assert two.json()["detail"]["document_id"]
    async_duplicate = client.post(
        "/api/docflow/jobs/async",
        data={"target": "media"},
        files={"file": ("three.png", b"same bytes", "image/png")},
    )
    assert async_duplicate.status_code == 409


def test_duplicate_upload_confirmation_can_create_new_version(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "api-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)
    first = client.post(
        "/api/docflow/jobs",
        data={"target": "media"},
        files={"file": ("same.png", b"same-content", "image/png")},
    )
    assert first.status_code == 201
    document_id = first.json()["document_id"]

    overwrite = client.post(
        "/api/docflow/jobs",
        data={"target": "media", "version_of_document_id": document_id},
        files={"file": ("same.png", b"same-content", "image/png")},
    )

    assert overwrite.status_code == 201
    assert overwrite.json()["document_id"] == document_id
    versions = processor.store.list_versions(document_id)
    assert len(versions) == 2
    assert versions[0]["version_number"] == 2


def test_async_docflow_job_classifies_tos_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "api-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)

    def failing_upload(*_args):
        raise RuntimeError("TOS bucket access denied")

    processor.tos_uploader = failing_upload
    app.state.docflow = processor
    client = TestClient(app)
    response = client.post(
        "/api/docflow/jobs/async",
        data={"target": "media"},
        files={"file": ("tos-failure.png", b"unique tos failure", "image/png")},
    )
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    import time
    for _ in range(100):
        job = client.get(f"/api/docflow/jobs/{job_id}").json()
        if job["status"] != "running":
            break
        time.sleep(0.01)
    assert job["status"] == "failed"
    assert "TOS 原件存储服务处理失败" in job["error"]


def test_docflow_rollback_api_creates_new_version_and_keeps_package(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "api-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)
    first = processor.process_bytes(b"api version one", "api-v1.png", target="media")
    second = processor.process_bytes(
        b"api version two", "api-v2.png", target="media",
        version_of_document_id=first["document_id"],
    )

    response = client.post(
        f"/api/docflow/documents/{first['document_id']}/rollback",
        json={"target_version_id": first["version_id"]},
    )
    assert response.status_code == 200
    restored = response.json()
    assert restored["version_number"] == 3
    assert restored["content_sha256"] == first["content_sha256"]
    assert restored["restored_from_version_id"] == first["version_id"]
    assert client.get(restored["archive_url"]).status_code == 200
    assert processor.store.current_version(first["document_id"])["version_id"] == restored["version_id"]
    assert processor.store.get_version(first["document_id"], second["version_id"]) is not None


def test_docflow_online_edit_supports_source_and_processed_markdown_versions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "edit-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)
    text_version = processor.process_bytes(b"first text", "editable.md", target="media")
    pdf_version = processor.process_bytes(b"fake PDF bytes", "fixed.pdf", target="media")

    read = client.get(
        f"/api/docflow/documents/{text_version['document_id']}/versions/{text_version['version_id']}/content",
    )
    assert read.status_code == 200 and read.json()["content"] == "first text"
    saved = client.put(
        f"/api/docflow/documents/{text_version['document_id']}/versions/{text_version['version_id']}/content",
        json={"content": "edited text"},
    )
    assert saved.status_code == 200
    assert saved.json()["version_number"] == 2
    assert processor.store.current_version(text_version["document_id"])["version_id"] == saved.json()["version_id"]

    pdf_read = client.get(
        f"/api/docflow/documents/{pdf_version['document_id']}/versions/{pdf_version['version_id']}/content",
    )
    assert pdf_read.status_code == 200
    assert pdf_read.json()["content"] == SAMPLE_TEXT
    pdf_saved = client.put(
        f"/api/docflow/documents/{pdf_version['document_id']}/versions/{pdf_version['version_id']}/content",
        json={"content": "# 手工校订后的处理文本"},
    )
    assert pdf_saved.status_code == 200
    assert pdf_saved.json()["version_number"] == 2
    assert pdf_saved.json()["content_sha256"] == pdf_version["content_sha256"]
    assert processor.store.get_version(
        pdf_version["document_id"], pdf_saved.json()["version_id"],
    )["processed_markdown"] == "# 手工校订后的处理文本"


def test_docflow_async_api_exposes_progress_and_final_result(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "app-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    app.state.docflow = _processor(tmp_path)
    client = TestClient(app)

    response = client.post(
        "/api/docflow/jobs/async",
        data={"target": "media"},
        files={"file": ("new.png", b"sample-image", "image/png")},
    )

    assert response.status_code == 202
    job_id = response.json()["job_id"]
    import time
    for _ in range(100):
        job = client.get(f"/api/docflow/jobs/{job_id}").json()
        if job["status"] != "running":
            break
        time.sleep(0.01)
    assert job["status"] == "completed"
    assert job["progress"]["percent"] == 100
    assert job["result"]["route"]["targets"] == ["media"]
    assert job["result"]["media_id"]


def test_sync_and_async_auto_route_pdf_to_media_not_knowledge_base(tmp_path: Path) -> None:
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    app.state.docflow = _processor(tmp_path)
    client = TestClient(app)

    sync = client.post(
        "/api/docflow/jobs",
        data={"target": "auto"},
        files={"file": ("report.pdf", b"pdf-sync", "application/pdf")},
    )
    assert sync.status_code == 201
    assert sync.json()["route"]["targets"] == ["media"]
    assert "knowledge_base" not in sync.json()

    queued = client.post(
        "/api/docflow/jobs/async",
        data={"target": "auto"},
        files={"file": ("report-async.pdf", b"pdf-async", "application/pdf")},
    )
    assert queued.status_code == 202
    job_id = queued.json()["job_id"]
    for _ in range(100):
        job = client.get(f"/api/docflow/jobs/{job_id}").json()
        if job["status"] != "running":
            break
        time.sleep(0.01)
    assert job["status"] == "completed"
    assert job["result"]["route"]["targets"] == ["media"]
    assert "knowledge_base" not in job["result"]
