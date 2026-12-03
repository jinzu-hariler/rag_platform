"""Read back the two real imports through the running platform and TOS.

Set DOCFLOW_LIVE_URL after importing the documented samples. These checks do
not create, overwrite, or delete records, and do not substitute network calls.
"""

import hashlib
import io
import os
import tarfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    not os.environ.get("DOCFLOW_LIVE_URL"), reason="Set DOCFLOW_LIVE_URL to the running platform",
)
MEDIA_ID = "doc_0ca6709da5b2fa87710efd2d123b04e0"
MEDIA_VERSION = "version_42db9b45da740b80a81807e3c11fc22f"
KNOWLEDGE_ID = "doc_8658514c92d3fc35be22c7efaada2c93"
MEDIA_FILE = Path(r"D:\notes_fosho\媒体信息\(Q2 '26) Marie Claire UK - Voucher Media Deck.pdf")
KNOWLEDGE_FILE = Path(
    r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge"
) / "广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md"


def remote_object(client, uri):
    parsed = urlsplit(uri)
    assert parsed.scheme == "tos" and parsed.netloc == "wjz-rag"
    response = client.get("/api/tos/object", params={"key": unquote(parsed.path.lstrip("/"))})
    assert response.status_code == 200, response.text[:200]
    return response.content


def test_real_media_database_archive_and_tos():
    original = MEDIA_FILE.read_bytes()
    with httpx.Client(base_url=os.environ["DOCFLOW_LIVE_URL"], timeout=60) as client:
        response = client.get(f"/api/docflow/documents/{MEDIA_ID}/versions/{MEDIA_VERSION}")
        assert response.status_code == 200, response.text
        version = response.json()
        assert version["route"]["targets"] == ["media"]
        assert version["extraction_status"] == "succeeded"
        assert version["web_research_status"] == "succeeded"
        assert version["tos_upload_status"] == version["media_package_status"] == "uploaded"
        assert version["is_current"]
        assert version["content_sha256"] == hashlib.sha256(original).hexdigest()
        assert len(version["placements"]) == 15
        assert all(row["source_document_id"] == MEDIA_ID for row in version["placements"])
        assert version["processed_markdown"] and version["extraction_fields"]
        assert remote_object(client, version["tos_uri"]) == original
        archive_response = client.get(f"/api/docflow/jobs/{version['job_id']}/archive")
        assert archive_response.status_code == 200, archive_response.text[:200]
        archive_bytes = archive_response.content
        assert remote_object(client, version["media_package_uri"]) == archive_bytes
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            members = {Path(member.name).name: member for member in archive.getmembers() if member.isfile()}
            assert {MEDIA_FILE.name, "处理后原件.md", "补充.json", "说明.md"} == set(members)
            assert archive.extractfile(members[MEDIA_FILE.name]).read() == original
        print("Media: 15 persisted placements; original and delivery package match real TOS downloads")


def test_real_knowledge_maintenance_sync_and_retrieval():
    original = KNOWLEDGE_FILE.read_bytes()
    with httpx.Client(base_url=os.environ["DOCFLOW_LIVE_URL"], timeout=60) as client:
        response = client.get(f"/api/documents/{KNOWLEDGE_ID}")
        assert response.status_code == 200, response.text
        document = response.json()
        assert document["content"].encode("utf-8") == original
        metadata = document["metadata"]
        assert metadata["ingest_source"] == "docflow_knowledge_base"
        assert metadata["maintenance_gate"] == "ready"
        assert metadata["maintenance_status"] == "normal"
        assert metadata["pending_review_count"] == 0
        assert metadata["knowledge_raw_tos_status"] == "uploaded"
        assert remote_object(client, metadata["knowledge_raw_tos_uri"]) == original
        sync = client.get("/api/docflow/knowledge-sync").json()
        tracked = next(item for item in sync["objects"] if item["document_id"] == KNOWLEDGE_ID)
        assert tracked["status"] == "succeeded"
        assert tracked["content_sha256"] == hashlib.sha256(original).hexdigest()
        assert remote_object(client, f"tos://wjz-rag/{tracked['object_key']}") == original
        cloud = client.get("/api/knowledge/cloud").json()
        assert cloud["connected"] and cloud["name"] == "rag_test"
        remote = next(item for item in cloud["items"] if item["doc_id"] == tracked["remote_document_id"])
        assert remote["process_status"] == 0
        # The two pre-existing cloud documents must remain untouched.
        assert {"_sys_auto_gen_tos_doc_id-7e110ce950f56a8ec6983331e370f649202c6bed",
                "_sys_auto_gen_tos_doc_id-3001d36bf02ebdad6b0b4d09e4a6c5b0f7d79ef1"} <= {
                    item["doc_id"] for item in cloud["items"]}
        result = client.post("/api/knowledge/cloud/search", json={"query": "SChain 验证 ads.txt sellers.json"})
        assert result.status_code == 200, result.text
        hits = result.json()["items"]
        assert hits and hits[0]["document"] == KNOWLEDGE_FILE.name
        assert "SChain" in hits[0]["content"] and "sellers.json" in hits[0]["content"]
        print("Knowledge: approved version, two real TOS copies, cloud index and top retrieval hit verified")


def test_real_renamed_word_file_is_not_misrouted():
    from web.docflow import DocFlowProcessor
    from web.knowledge_input import knowledge_text

    root = Path(r"D:\notes_fosho\知识库文档\老文档")
    source = next(root.rglob("《海外红人营销3C行业分析报告》火热来袭，@跨境好友速来免费领取！.docx"))
    raw = source.read_bytes()
    assert raw.startswith(bytes.fromhex("d0cf11e0a1b11ae1"))
    assert DocFlowProcessor._route(None, source.name, "", "auto")["targets"] == ["knowledge_base"]
    with pytest.raises(ValueError, match="旧版 DOC"):
        knowledge_text(source.name, raw)
    print("Real renamed legacy DOC: routed to knowledge, rejected with a specific format-conversion message")
