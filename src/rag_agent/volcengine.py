from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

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


@dataclass(frozen=True)
class KnowledgeBaseOperation:
    """A provider-neutral operation ready for the future Viking adapter.

    ``status=planned`` means the maintenance workflow reached the provider
    boundary and produced an explicit operation. It does not claim that a
    remote request has already succeeded.
    """

    action: str
    status: str
    doc_id: str
    version_id: str | None
    source_uri: str | None
    labels: tuple[str, ...]
    payload: dict[str, Any]
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "reached_provider_boundary": True,
            "action": self.action,
            "status": self.status,
            "doc_id": self.doc_id,
            "version_id": self.version_id,
            "source_uri": self.source_uri,
            "labels": list(self.labels),
            "payload": self.payload,
            "message": self.message,
        }


class KnowledgeBaseOperationPlanner:
    """Build explicit Viking operations without making a network request.

    The planner is deliberately separate from the eventual SDK adapter. Once
    TOS and Viking credentials are available, an adapter can consume the same
    payload and execute it with ``add_doc_v2`` or ``delete_doc``.
    """

    def __init__(self, config: KnowledgeBaseConfig | None = None) -> None:
        self.config = config or KnowledgeBaseConfig()

    def _source_uri(self, record: DocumentRecord) -> str:
        bucket = self.config.tos_bucket.strip("/")
        prefix = self.config.tos_prefix.strip("/")
        path = quote(record.relative_path, safe="/")
        parts = [part for part in (bucket, prefix, path) if part]
        return "tos://" + "/".join(parts)

    def plan_add_or_replace(
        self,
        record: DocumentRecord,
        *,
        labels: tuple[str, ...] = (),
        reason: str = "source document is new or changed",
    ) -> KnowledgeBaseOperation:
        version_id = f"{record.doc_id}:v{record.version}"
        source_uri = self._source_uri(record)
        metadata = {
            "source_doc_id": record.doc_id,
            "source_version_id": version_id,
            "source_path": record.relative_path,
            "labels": list(labels),
        }
        payload = {
            "operation": "add_doc_v2",
            "project": self.config.project,
            "collection": self.config.collection,
            "doc_id": record.doc_id,
            "doc_type": "markdown",
            "uri": source_uri,
            "metadata": metadata,
        }
        return KnowledgeBaseOperation(
            action="add_or_replace",
            status="planned",
            doc_id=record.doc_id,
            version_id=version_id,
            source_uri=source_uri,
            labels=labels,
            payload=payload,
            message=(
                "已到达火山知识库操作边界；待对象存储参数就绪后，上传该 URI 并调用 add_doc_v2。"
                f" 原因：{reason}"
            ),
        )

    def plan_delete(
        self,
        record: DocumentRecord,
        *,
        reason: str = "source document was explicitly deleted",
    ) -> KnowledgeBaseOperation:
        payload = {
            "operation": "delete_doc",
            "project": self.config.project,
            "collection": self.config.collection,
            "doc_id": record.doc_id,
        }
        return KnowledgeBaseOperation(
            action="delete",
            status="planned",
            doc_id=record.doc_id,
            version_id=None,
            source_uri=None,
            labels=("deleted",),
            payload=payload,
            message=f"已到达火山知识库删除操作边界；待权限就绪后调用 delete_doc。原因：{reason}",
        )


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
