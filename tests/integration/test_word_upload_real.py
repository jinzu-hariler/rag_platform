"""Real Word bytes and real LibreOffice; isolated ledgers, no substitute services."""

import hashlib
import io
import os
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from web.knowledge_input import knowledge_filename, knowledge_text
from web.screen import create_app
from web.word_conversion import WordConversionError, soffice_command, word_format

SOURCES = Path(r"D:\notes_fosho\知识库文档\老文档\processed_doc\processed_doc")


@pytest.fixture(scope="module")
def samples():
    if not SOURCES.is_dir():
        pytest.skip("Requires the user's actual legacy Word directory")
    found = {}
    for source in sorted(SOURCES.iterdir()):
        key = (source.suffix, word_format(source.read_bytes()))
        found.setdefault(key, source)
    assert set(found) == {(".doc", "doc"), (".docx", "doc"), (".doc", "docx")}
    soffice_command()  # A missing deployment dependency is a failure, not a silent skip.
    return found


@pytest.fixture
def platform(tmp_path, monkeypatch):
    # Exercise the actual unavailable-credentials path; no fake models or cloud clients.
    for key in ("OPENAI_API_KEY", "TOS_ACCESS_KEY", "TOS_SECRET_KEY", "VIKING_API_KEY"):
        monkeypatch.setenv(key, "")
    app = create_app(tmp_path / "imports", tmp_path / "platform.sqlite3", tmp_path / "absent.env")
    return app, TestClient(app)


def wait(client, response):
    assert response.status_code in (201, 202), response.text
    result = response.json()
    deadline = time.monotonic() + 180
    while result.get("job_id") and result.get("status") not in {"completed", "failed"}:
        assert time.monotonic() < deadline
        time.sleep(.1)
        result = client.get(f"/api/docflow/jobs/{result['job_id']}").json()
    assert result.get("status") != "failed", result
    return result.get("result", result)


@pytest.mark.parametrize("key", [(".doc", "doc"), (".docx", "doc"), (".doc", "docx")])
def test_real_format_and_markdown(samples, key):
    source = samples[key]
    raw = source.read_bytes()
    before = hashlib.sha256(raw).hexdigest()
    text = knowledge_text(source.name, raw)
    assert len(text) > 100
    assert knowledge_filename(source.name).endswith(".md")
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    # The same genuine OOXML bytes also work under the correct extension.
    if key[1] == "docx":
        assert knowledge_text("真正的DOCX.docx", raw) == text


@pytest.mark.parametrize("asynchronous", [False, True])
def test_real_upload_download_and_duplicate(platform, samples, asynchronous):
    app, client = platform
    source = samples[(".docx", "doc")]
    raw = source.read_bytes()
    url = "/api/docflow/jobs" + ("/async" if asynchronous else "")
    first = wait(client, client.post(url, files={"file": (source.name, raw)}))
    assert first["route"]["targets"] == ["knowledge_base"]
    assert first["scan"]["queued"] == 0  # No automatic health scan or publication.
    catalog = app.state.context.catalog
    assert len(catalog.read(first["document_id"])) > 100
    original = client.get(f"/api/library/knowledge_base/{first['document_id']}/{first['version_id']}/original")
    assert original.status_code == 200 and original.content == raw
    assert hashlib.sha256(original.content).hexdigest() == hashlib.sha256(raw).hexdigest()
    second = wait(client, client.post(url, files={"file": ("改名上传.doc", raw)}))
    assert second["reused_existing_version"] and second["version_id"] == first["version_id"]
    assert len(catalog.list_versions(first["document_id"])) == 1


def test_real_docx_revision_preserves_originals(platform, samples):
    app, client = platform
    source = samples[(".doc", "docx")]
    raw = source.read_bytes()
    first = wait(client, client.post("/api/docflow/jobs", files={"file": (source.name, raw)}))
    # Edit a real Word sample into a real revision, retaining its document structure.
    revised = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as before, zipfile.ZipFile(revised, "w") as after:
        for item in before.infolist():
            data = before.read(item.filename)
            if item.filename == "word/document.xml":
                body = ElementTree.fromstring(data)
                paragraph = ElementTree.SubElement(body.find("{*}body"), "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p")
                run = ElementTree.SubElement(paragraph, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}r")
                ElementTree.SubElement(run, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t").text = "修订补充：测试预算更新为 2027 元。"
                table = ElementTree.SubElement(body.find("{*}body"), "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tbl")
                for cells in (("投放地区", "预算金额"), ("中国", "2027 元")):
                    row = ElementTree.SubElement(table, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tr")
                    for value in cells:
                        cell = ElementTree.SubElement(row, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tc")
                        p = ElementTree.SubElement(cell, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p")
                        r = ElementTree.SubElement(p, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}r")
                        ElementTree.SubElement(r, "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t").text = value
                data = ElementTree.tostring(body, encoding="utf-8", xml_declaration=True)
            after.writestr(item, data)
    second = wait(client, client.post("/api/docflow/jobs/async", files={"file": ("真实修订.docx", revised.getvalue())},
        data={"version_of_document_id": first["document_id"], "expected_version_id": first["version_id"]}))
    assert second["document_id"] == first["document_id"] and second["version_number"] == 2
    assert "2027 元" in app.state.context.catalog.read(first["document_id"])
    assert "| 投放地区 | 预算金额 |" in app.state.context.catalog.read(first["document_id"])
    assert "| 中国 | 2027 元 |" in app.state.context.catalog.read(first["document_id"])
    for version, expected in ((first, raw), (second, revised.getvalue())):
        response = client.get(f"/api/library/knowledge_base/{version['document_id']}/{version['version_id']}/original")
        assert response.content == expected


def test_missing_converter_then_real_retry(samples, monkeypatch, tmp_path):
    source = samples[(".doc", "doc")]
    with monkeypatch.context() as env:
        env.setenv("SOFFICE_CMD", str(tmp_path / "missing-soffice.exe"))
        with pytest.raises(WordConversionError, match="LibreOffice"):
            knowledge_text(source.name, source.read_bytes())
    assert len(knowledge_text(source.name, source.read_bytes())) > 100


def test_corrupted_real_uploads_do_not_create_versions(platform, samples):
    app, client = platform
    for key in ((".doc", "doc"), (".doc", "docx")):
        raw = samples[key].read_bytes()[:100]
        for suffix in ("", "/async"):
            result = client.post("/api/docflow/jobs" + suffix, files={"file": ("损坏文件.docx", raw)})
            assert result.status_code == 400 and "损坏" in result.text
    assert not app.state.context.catalog.list()


def test_real_concurrent_legacy_conversions(samples):
    source = samples[(".docx", "doc")]
    raw = source.read_bytes()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: knowledge_text(source.name, raw), range(3)))
    assert len(set(results)) == 1 and len(results[0]) > 100


def test_real_timeout_then_retry(samples, monkeypatch):
    from web import word_conversion

    source = samples[(".doc", "doc")]
    with monkeypatch.context() as env:
        env.setattr(word_conversion, "_TIMEOUT_SECONDS", .001)
        with pytest.raises(WordConversionError, match="转换超时"):
            knowledge_text(source.name, source.read_bytes())
    assert len(knowledge_text(source.name, source.read_bytes())) > 100


def test_encrypted_real_docx_is_rejected_before_ingest(platform, samples):
    msoffcrypto = pytest.importorskip("msoffcrypto", reason="Optional real encrypted-file acceptance tool")
    raw = samples[(".doc", "docx")].read_bytes()
    encrypted = io.BytesIO()
    msoffcrypto.OfficeFile(io.BytesIO(raw)).encrypt("acceptance-only-password", encrypted)
    app, client = platform
    for suffix in ("", "/async"):
        response = client.post("/api/docflow/jobs" + suffix, files={"file": ("密码保护.docx", encrypted.getvalue())})
        assert response.status_code == 400 and "密码保护" in response.text
    assert not app.state.context.catalog.list()


def test_empty_real_docx_and_other_office_container(platform, samples):
    source = samples[(".doc", "docx")].read_bytes()
    empty = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as before, zipfile.ZipFile(empty, "w") as after:
        for item in before.infolist():
            data = before.read(item.filename)
            if item.filename == "word/document.xml":
                body = ElementTree.fromstring(data)
                body.find("{*}body").clear()
                data = ElementTree.tostring(body, encoding="utf-8", xml_declaration=True)
            after.writestr(item, data)
    app, client = platform
    response = client.post("/api/docflow/jobs/async", files={"file": ("空正文.docx", empty.getvalue())})
    assert response.status_code == 400 and "没有可读取的文本" in response.text
    workbook = Path(__file__).resolve().parents[2] / "resources/媒体信息-表格全文 (1).xlsx"
    response = client.post("/api/docflow/jobs", files={"file": ("误命名的工作簿.docx", workbook.read_bytes())})
    assert response.status_code == 400 and "不是 DOCX" in response.text
    assert not app.state.context.catalog.list()


@pytest.mark.skipif(os.environ.get("DOCFLOW_WORD_LIVE") != "1", reason="Opt-in real model extraction")
def test_real_word_api_with_extraction(tmp_path, samples, monkeypatch):
    for key in ("TOS_ACCESS_KEY", "TOS_SECRET_KEY", "VIKING_API_KEY"):
        monkeypatch.setenv(key, "")
    app = create_app(tmp_path / "imports", tmp_path / "platform.sqlite3", Path(__file__).resolve().parents[2] / ".env")
    client = TestClient(app)
    source = samples[(".docx", "doc")]
    result = wait(client, client.post("/api/docflow/jobs/async", files={"file": (source.name, source.read_bytes())}))
    assert result["processing"]["extraction"]["status"] == "succeeded", result
    assert result["scan"]["queued"] == 0
