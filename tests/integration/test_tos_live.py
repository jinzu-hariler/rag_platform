"""Opt-in real HTTP -> platform -> TOS test; never substitutes SDK calls."""
import os
import uuid
from pathlib import Path

import httpx
import pytest


@pytest.mark.skipif(not os.environ.get("TOS_LIVE_URL"), reason="Set TOS_LIVE_URL to the running platform")
def test_real_bucket_crud():
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    original = fixtures / "tos-crud-original.txt"
    updated = fixtures / "tos-crud-updated.txt"
    key = f"rag-agent-connectivity-test/{uuid.uuid4().hex}.txt"
    with httpx.Client(base_url=os.environ["TOS_LIVE_URL"], timeout=30) as client:
        listed = client.get("/api/tos/objects").json()
        assert listed["connected"], listed
        assert listed["bucket"] == "wjz-rag", "This test is scoped to the explicitly authorized bucket"
        assert "TOS_SECRET_KEY" not in listed and "TOS_ACCESS_KEY" not in listed
        # Unrelated websites must not access the local credential-backed interface.
        assert client.get("/api/tos/objects", headers={"Origin": "https://untrusted.invalid"}).status_code == 403
        created = False
        try:
            with original.open("rb") as source:
                response = client.post("/api/tos/objects", data={"key": key}, files={"file": (original.name, source, "text/plain")})
            assert response.status_code == 201, response.text
            etag = response.json()["etag"]
            created = True
            assert client.get("/api/tos/object", params={"key": key}).content == original.read_bytes()
            text = client.get("/api/tos/object/content", params={"key": key})
            assert text.status_code == 200, text.text
            assert text.json()["content"] == original.read_text(encoding="utf-8")
            assert client.get("/api/tos/objects", params={"prefix": key}).json()["items"][0]["key"] == key
            with updated.open("rb") as source:
                duplicate = client.post("/api/tos/objects", data={"key": key}, files={"file": (updated.name, source, "text/plain")})
            assert duplicate.status_code == 409, duplicate.text
            with updated.open("rb") as source:
                changed = client.put("/api/tos/object", params={"key": key}, data={"etag": etag}, files={"file": (updated.name, source, "text/plain")})
            assert changed.status_code == 200, changed.text
            assert client.get("/api/tos/object", params={"key": key}).content == updated.read_bytes()
            with original.open("rb") as source:
                stale = client.put("/api/tos/object", params={"key": key}, data={"etag": etag}, files={"file": (original.name, source, "text/plain")})
            assert stale.status_code == 412, stale.text
            stale_delete = client.delete("/api/tos/object", params={"key": key, "etag": etag})
            assert stale_delete.status_code == 412, stale_delete.text
            assert client.get("/api/tos/object", params={"key": key}).content == updated.read_bytes()
            removed = client.delete("/api/tos/object", params={"key": key, "etag": changed.json()["etag"]})
            assert removed.status_code == 200, removed.text
            created = False
            assert client.get("/api/tos/object", params={"key": key}).status_code == 404
            assert client.get("/api/tos/objects", params={"prefix": key}).json()["items"] == []
            print(f"Real TOS CRUD passed: {listed['bucket']}/{key}; test object removed")
        finally:
            if created:
                remaining = client.get("/api/tos/objects", params={"prefix": key}).json()
                for item in remaining.get("items", []):
                    if item["key"] == key:
                        result = client.delete("/api/tos/object", params={"key": key, "etag": item["etag"]})
                        assert result.status_code == 200, f"Test-only object cleanup failed: {key}"
