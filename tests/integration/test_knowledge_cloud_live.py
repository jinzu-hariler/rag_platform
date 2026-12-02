"""Read-only integration against the running platform and the real rag_test index."""
import os

import httpx
import pytest


@pytest.mark.skipif(not os.environ.get("KB_LIVE_URL"), reason="Set KB_LIVE_URL to the running platform")
def test_real_knowledge_list_and_retrieval():
    with httpx.Client(base_url=os.environ["KB_LIVE_URL"], timeout=40) as client:
        response = client.get("/api/knowledge/cloud")
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["connected"], data
        assert data["resource_id"] == "kb-5a3637d12f870b82"
        assert data["name"] == "rag_test"
        assert data["total"] >= 2
        assert all(item["tos_path"].startswith("wjz-rag/") for item in data["items"])
        assert all(str(item["process_status"]) == "0" for item in data["items"])
        assert client.get("/api/knowledge/cloud", headers={"Origin": "https://untrusted.invalid"}).status_code == 403
        # Verify server-side pagination against real cloud documents.
        first = client.get("/api/knowledge/cloud", params={"limit": 1}).json()
        second = client.get("/api/knowledge/cloud", params={"limit": 1, "offset": 1}).json()
        assert len(first["items"]) == len(second["items"]) == 1
        assert first["items"][0]["doc_id"] != second["items"][0]["doc_id"]
        result = client.post("/api/knowledge/cloud/search", json={"query": "Instagram 红人营销怎么找红人"})
        assert result.status_code == 200, result.text
        retrieved = result.json()
        assert retrieved["name"] == "rag_test"
        assert retrieved["items"]
        assert any("Instagram" in item["content"] for item in retrieved["items"])
        assert client.post("/api/knowledge/cloud/search", json={"query": "   "}).status_code == 400
        print(f"Real rag_test read/retrieval passed: {data['total']} documents, {len(retrieved['items'])} chunks; no cloud mutations")
