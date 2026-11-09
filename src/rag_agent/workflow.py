from __future__ import annotations

from typing import Any

from .catalog import LocalDocumentCatalog
from .maintenance import MaintenancePipeline, MaintenanceStore
from .volcengine import KnowledgeBaseOperationPlanner


def _unique_labels(labels: list[str]) -> list[str]:
    return list(dict.fromkeys(label for label in labels if label))


def _document_labels(
    store: MaintenanceStore,
    doc_id: str,
    change_type: str,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    claims = store.list_claims(doc_id=doc_id, limit=10000)
    claim_ids = {claim.claim_id for claim in claims}
    pending = [
        detail
        for detail in store.pending_review_details(limit=10000)
        if detail["claim_id"] in claim_ids or detail.get("other_claim_id") in claim_ids
    ]
    labels = ["new" if change_type == "added" else "updated"]
    for task in pending:
        relation = task.get("proposed_relation")
        if task["task_type"] == "claim":
            labels.append("claim_review")
        elif relation == "contradicts":
            labels.extend(("conflict", "pending_review"))
        elif relation == "supersedes":
            labels.extend(("supersession_candidate", "pending_review"))
        else:
            labels.append("pending_review")

    claim_summaries: list[dict[str, Any]] = []
    for claim in claims:
        relation_types = {item["relation_type"] for item in store.relations_for(claim.claim_id)}
        if "contradicts" in relation_types:
            labels.extend(("conflict", "contested"))
        if "supersedes" in relation_types:
            labels.append("supersedes")
        if "duplicate" in relation_types:
            labels.append("duplicate")
        if claim.verification_status == "contested":
            labels.append("contested")
        if claim.lifecycle_status == "superseded":
            labels.append("superseded")
        claim_summaries.append({
            "claim_id": claim.claim_id,
            "quote": claim.quote,
            "subject": claim.subject,
            "predicate": claim.predicate,
            "object": claim.object,
            "lifecycle_status": claim.lifecycle_status,
            "verification_status": claim.verification_status,
        })

    labels = _unique_labels(labels)
    if any(label in labels for label in ("conflict", "supersession_candidate", "claim_review")):
        if "pending_review" not in labels and pending:
            labels.append("pending_review")
    return labels, claim_summaries, pending


def process_changed_documents(
    catalog: LocalDocumentCatalog,
    store: MaintenanceStore,
    agent: Any,
    planner: KnowledgeBaseOperationPlanner | None = None,
) -> dict[str, Any]:
    """Process changed source files and emit explicit provider operations.

    This is the human acceptance path. It performs local reconciliation and
    maintenance first, then creates an auditable ``add_or_replace`` plan for
    each changed document. The planner intentionally does not call the remote
    provider while TOS and Viking parameters are unavailable.
    """

    planner = planner or KnowledgeBaseOperationPlanner()
    reconciliation = catalog.reconcile()
    changed = [(record, "added") for record in reconciliation.added]
    changed.extend((record, "modified") for record in reconciliation.modified)
    pipeline = MaintenancePipeline(catalog, store, agent)
    documents: list[dict[str, Any]] = []
    for record, change_type in changed:
        extraction = pipeline.extract_document(record.doc_id)
        labels, claim_summaries, pending = _document_labels(store, record.doc_id, change_type)
        reasons = []
        if "conflict" in labels:
            reasons.append("发现同范围声明冲突")
        if "supersession_candidate" in labels:
            reasons.append("发现可能的替代关系")
        if "claim_review" in labels:
            reasons.append("声明抽取置信度不足")
        if not reasons:
            reasons.append("未发现需要人工审批的关系")
        maintenance_gate = "pending_review" if pending else "ready"
        metadata = {
            **record.metadata,
            "maintenance_labels": labels,
            "maintenance_gate": maintenance_gate,
            "maintenance_version": record.version,
            "pending_review_count": len(pending),
        }
        record = catalog.update_metadata(record.doc_id, metadata)
        operation = planner.plan_add_or_replace(
            record,
            labels=tuple(labels),
            reason="；".join(reasons),
        )
        related_claim_ids = {claim["claim_id"] for claim in claim_summaries}
        for detail in pending:
            related_claim_ids.add(detail["claim_id"])
            if detail.get("other_claim_id"):
                related_claim_ids.add(detail["other_claim_id"])
        for claim_id in list(related_claim_ids):
            for relation in store.relations_for(claim_id):
                related_claim_ids.add(relation["source_claim_id"])
                related_claim_ids.add(relation["target_claim_id"])
        refresh_document_labels(
            catalog,
            store,
            store.document_ids_for_claims(related_claim_ids),
        )
        documents.append({
            "change_type": change_type,
            "doc_id": record.doc_id,
            "relative_path": record.relative_path,
            "version": record.version,
            "extraction": extraction,
            "labels": labels,
            "claim_summaries": claim_summaries,
            "pending_reviews": pending,
            "maintenance_gate": maintenance_gate,
            "knowledge_base_operation": operation.as_dict(),
        })

    return {
        "mode": "plan",
        "knowledge_base_request_sent": False,
        "message": "维护层已完成；每个变更文档都已生成明确的火山知识库操作计划。",
        "reconcile": {
            "added": len(reconciliation.added),
            "modified": len(reconciliation.modified),
            "unchanged": len(reconciliation.unchanged),
            "missing": len(reconciliation.missing),
            "processed": len(documents),
        },
        "documents": documents,
    }


def refresh_document_labels(
    catalog: LocalDocumentCatalog,
    store: MaintenanceStore,
    doc_ids: set[str],
) -> None:
    """Refresh persisted labels after a human review decision."""

    for doc_id in sorted(doc_ids):
        record = catalog.get(doc_id)
        change_type = "added" if "new" in record.metadata.get("maintenance_labels", []) else "modified"
        labels, _, pending = _document_labels(store, doc_id, change_type)
        catalog.update_metadata(
            doc_id,
            {
                **record.metadata,
                "maintenance_labels": labels,
                "maintenance_gate": "pending_review" if pending else "ready",
                "pending_review_count": len(pending),
            },
        )
