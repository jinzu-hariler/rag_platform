from types import SimpleNamespace

from web import knowledge_cloud


class FakeKnowledgeClient:
    def __init__(self, documents):
        self.documents = documents
        self.list_requests = []

    def _knowledge_target(self, _config):
        return {"resource_id": "test-resource"}

    def _knowledge_request(self, _config, path, payload):
        if path.endswith("collection/info"):
            return {"data": {"collection_name": "test", "project": "test", "resource_id": "test-resource"}}
        self.list_requests.append((payload["offset"], payload["limit"]))
        offset, limit = payload["offset"], payload["limit"]
        return {"data": {
            "doc_list": self.documents[offset:offset + limit],
            "total_num": len(self.documents),
        }}


def test_cloud_document_search_scans_all_pages_and_paginates_matches(monkeypatch):
    documents = [
        {"doc_id": f"doc-{index}", "doc_name": f"Document {index}", "tos_path": f"bucket/{index}.md"}
        for index in range(230)
    ]
    documents[1]["doc_name"] = "Needle first"
    documents[102]["tos_path"] = "bucket/needle-middle.md"
    documents[220]["doc_id"] = "needle-last"
    client = FakeKnowledgeClient(documents)
    monkeypatch.setattr(knowledge_cloud, "connection", lambda: (SimpleNamespace(), client))

    result = knowledge_cloud.list_cloud_documents(offset=1, limit=1, q="needle")

    assert result["total"] == 3
    assert len(result["items"]) == 1
    assert result["items"][0]["tos_path"] == "bucket/needle-middle.md"
    assert client.list_requests == [(0, 100), (100, 100), (200, 100)]


def test_cloud_document_list_uses_requested_page_without_accumulating(monkeypatch):
    documents = [
        {"doc_id": f"doc-{index}", "doc_name": f"Document {index}", "tos_path": f"bucket/{index}.md"}
        for index in range(50)
    ]
    client = FakeKnowledgeClient(documents)
    monkeypatch.setattr(knowledge_cloud, "connection", lambda: (SimpleNamespace(), client))

    result = knowledge_cloud.list_cloud_documents(offset=20, limit=20, q="")

    assert result["total"] == 50
    assert len(result["items"]) == 20
    assert result["items"][0]["doc_id"] == "doc-20"
    assert result["items"][-1]["doc_id"] == "doc-39"
    assert client.list_requests == [(20, 20)]
