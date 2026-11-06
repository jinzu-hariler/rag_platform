from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .models import DocumentRecord


class TosNotConfigured(RuntimeError):
    """Raised until the TOS bucket and credentials are approved and configured."""


@dataclass(frozen=True)
class KnowledgeBaseConfig:
    """Configuration shared by the future TOS/Ark adapter.

    The defaults intentionally identify the existing service and collection.
    TOS fields remain placeholders until access is approved.
    """

    project: str = "FS_RAG"
    collection: str = "FS_RAG"
    endpoint: str = "https://api-knowledgebase.mlp.cn-beijing.volces.com"
    tos_bucket: str = "<TODO_TOS_BUCKET>"
    tos_prefix: str = "<TODO_TOS_PREFIX>"
    api_key_env: str = "VIKING_API_KEY"


class KnowledgeBaseGateway(Protocol):
    """Provider boundary; implementations must be idempotent by ``doc_id``."""

    def add_or_replace(self, record: DocumentRecord) -> None: ...

    def delete(self, record: DocumentRecord) -> None: ...


class PlaceholderKnowledgeBaseGateway:
    """Explicit no-network placeholder for the pending TOS integration."""

    def __init__(self, config: KnowledgeBaseConfig | None = None) -> None:
        self.config = config or KnowledgeBaseConfig()

    def add_or_replace(self, record: DocumentRecord) -> None:
        raise TosNotConfigured(
            "TOS integration is not configured; set an approved bucket and credentials "
            f"before uploading {record.doc_id} to {self.config.project}/{self.config.collection}"
        )

    def delete(self, record: DocumentRecord) -> None:
        raise TosNotConfigured(
            "TOS integration is not configured; remote deletion is intentionally disabled "
            f"for {record.doc_id}"
        )
