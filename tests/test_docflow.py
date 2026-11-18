from __future__ import annotations

import io
import hashlib
import json
import sqlite3
import sys
import tarfile
import threading
import zipfile
from types import SimpleNamespace
from pathlib import Path

from fastapi.testclient import TestClient

import web.docflow as docflow_module
from rag_agent.llm import ModelSettings, OpenAICompatibleClient
from web.docflow import (
    DocFlowError,
    DocFlowProcessor,
    _currency_evidence_matches,
    _page_matches_media,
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
        assert max_tokens == 1800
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
        assert max_tokens == 1800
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
        assert max_tokens == 1800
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
    assert result["supplement_json"] == {"media_placement_info": []}
    assert len(PLACEMENT_FIELDS) == 37

    archive_path = Path(result["archive_path"])
    assert archive_path == tmp_path / "output" / ".docflow" / "archives" / result["document_id"] / f"{result['version_id']}.tar.gz"
    assert (tmp_path / "output" / "1790042799803479.tar.gz").is_file()
    with tarfile.open(archive_path, "r:gz") as archive:
        assert set(archive.getnames()) == {
            "1790042799803479/test1.png",
            "1790042799803479/说明.md",
            "1790042799803479/补充.json",
        }
        payload = json.load(archive.extractfile("1790042799803479/补充.json"))
        explanation = archive.extractfile("1790042799803479/说明.md").read().decode("utf-8")
    assert payload == {"media_placement_info": []}
    assert "Excel" not in explanation


def test_markdown_routes_to_knowledge_and_media_signal_adds_both(tmp_path: Path) -> None:
    processor = _processor(tmp_path)

    assert processor._route("guide.md", "这是一个研究报告和使用指南。", "auto")["targets"] == ["knowledge_base"]
    assert processor._route("guide.md", "媒体 sponsorship rate card 说明。", "auto")["targets"] == ["knowledge_base", "media"]
    assert processor._route("brochure.pdf", "普通宣传册。", "auto")["targets"] == ["media"]
    assert processor._route("notes.txt", "没有明显路由关键词。", "auto")["targets"] == ["media"]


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
        assert "OPENAI_IMAGE_MODEL" in str(exc)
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
    failed = retry.process_bytes(b"sample-image", "test1.png")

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
    assert items[0]["extraction_fields"]
    assert items[0]["web_supplement_fields"]
    assert items[0]["archive_url"].endswith("/archive")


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
        },
        {
            "field": "discount_rate",
            "value": 0.15,
            "source_url": PAGE_URL,
            "source_title": "SLAS Sponsorship Opportunities",
            "fetched_at": "2026-11-16T12:00:00+00:00",
            "evidence": "Digital Newsletter Sponsorship: discount rate 15%.",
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
    assert names == {
        "1790042799803479/test1.png",
        "1790042799803479/说明.md",
        "1790042799803479/补充.json",
    }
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
            assert max_tokens == 1800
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


def test_image_model_is_retried_after_incomplete_response(tmp_path: Path, monkeypatch) -> None:
    attempts = []

    def flaky_vision(_path, _filename, _client):
        attempts.append(True)
        if len(attempts) == 1:
            raise DocFlowError("图像模型没有返回 visible_text")
        return {"visible_text": SAMPLE_TEXT}

    monkeypatch.setattr(docflow_module, "_vision_request", flaky_vision)
    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        client_factory=lambda: object(),
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )
    source = tmp_path / "sample.png"
    source.write_bytes(b"image")

    result = processor._extract(source, source.name, b"image")

    assert result["visible_text"] == SAMPLE_TEXT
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
    assert selected.settings.timeout_seconds == timeout == 120
    assert chunk_chars == 16000
    assert workers == 1
    assert retries == 1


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
    assert route["llm_used"] is True
    assert research["status"] == "succeeded"
    assert len(calls) == 2
    assert all(call[1:4] == ("deepseek-flash", "https://api.deepseek.com", "deepseek-flash") for call in calls)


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
            return {"results": [{"url": PAGE_URL}, {"url": "http://example.org/"}]}

    def fake_post(url, *, json, **_kwargs):
        captured.update(url=url, body=json)
        return Response()

    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")
    monkeypatch.setattr(httpx, "post", fake_post)
    processor = DocFlowProcessor(
        output_dir=tmp_path / "output",
        store=DocFlowStore(str(tmp_path / "docflow.sqlite3")),
    )

    result = processor._search_web("SLAS media sponsorship")

    assert result == {"status": "succeeded", "urls": [PAGE_URL]}
    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["body"]["api_key"] == "test-tavily-key"
    assert captured["body"]["query"] == "SLAS media sponsorship"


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
    assert json.loads(job[2]) == {"media_placement_info": []}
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
    exact = processor.process_bytes(b"original media kit", "copy.png", target="media")
    exact_candidate = next(item for item in exact["candidates"] if item["candidate_type"] == "exact_duplicate")

    assert exact["document_id"] != first["document_id"]
    assert exact_candidate["status"] == "pending"
    assert processor.store.list_relationships() == []
    processor.store.decide_candidate(exact_candidate["candidate_id"], "rejected")
    assert processor.store.list_relationships() == []
    try:
        processor.store.decide_candidate(exact_candidate["candidate_id"], "confirmed")
    except DocFlowStoreError:
        pass
    else:
        raise AssertionError("a rejected candidate must not be confirmable later")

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


def test_docflow_api_versions_candidates_and_relationships(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DOCFLOW_DATABASE_URL", str(tmp_path / "api-docflow.sqlite3"))
    app = create_app(tmp_path / "original", tmp_path / "catalog.sqlite3", tmp_path / "missing.env")
    processor = _processor(tmp_path)
    app.state.docflow = processor
    client = TestClient(app)

    one = client.post("/api/docflow/jobs", data={"target": "media"}, files={"file": ("one.png", b"same bytes", "image/png")})
    two = client.post("/api/docflow/jobs", data={"target": "media"}, files={"file": ("two.png", b"same bytes", "image/png")})
    assert one.status_code == two.status_code == 201
    second = two.json()
    candidate = next(item for item in second["candidates"] if item["candidate_type"] == "exact_duplicate")

    history = client.get(f"/api/docflow/documents/{second['document_id']}/versions")
    assert history.status_code == 200
    assert len(history.json()["items"]) == 1
    assert client.get(f"/api/docflow/relationships?document_id={second['document_id']}").json()["items"] == []
    rejected = client.post(
        f"/api/docflow/candidates/{candidate['candidate_id']}/decision",
        json={"decision": "rejected"},
    )
    assert rejected.status_code == 200
    assert client.get(f"/api/docflow/relationships?document_id={second['document_id']}").json()["items"] == []
    archive = client.get(second["archive_url"])
    assert archive.status_code == 200
    assert archive.content.startswith(b"\x1f\x8b")

    third = client.post("/api/docflow/jobs", data={"target": "media"}, files={"file": ("three.png", b"same bytes", "image/png")}).json()
    confirmable = next(item for item in third["candidates"] if item["candidate_type"] == "exact_duplicate")
    confirmed = client.post(
        f"/api/docflow/candidates/{confirmable['candidate_id']}/decision",
        json={"decision": "confirmed"},
    )
    assert confirmed.status_code == 200
    relationships = client.get(f"/api/docflow/relationships?document_id={third['document_id']}").json()["items"]
    assert len(relationships) == 1
    assert relationships[0]["new_document_id"] == third["document_id"]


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
