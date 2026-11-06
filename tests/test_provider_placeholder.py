from __future__ import annotations

from pathlib import Path

import pytest

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.volcengine import (
    KnowledgeBaseConfig,
    PlaceholderKnowledgeBaseGateway,
    TosNotConfigured,
)


def test_provider_is_disabled_until_tos_is_configured(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "content")
    gateway = PlaceholderKnowledgeBaseGateway()

    assert KnowledgeBaseConfig().project == "FS_RAG"
    assert KnowledgeBaseConfig().collection == "FS_RAG"
    with pytest.raises(TosNotConfigured):
        gateway.add_or_replace(record)
    with pytest.raises(TosNotConfigured):
        gateway.delete(record)
