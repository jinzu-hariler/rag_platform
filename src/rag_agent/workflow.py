from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from .catalog import LocalDocumentCatalog, utc_now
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
    labels: list[str] = []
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
    if not any(label in labels for label in ("pending_review", "conflict", "contested", "superseded", "scan_error")):
        labels.insert(0, "normal")
    return labels, claim_summaries, pending


def process_changed_documents(
    catalog: LocalDocumentCatalog,
    store: MaintenanceStore,
    agent: Any,
    planner: KnowledgeBaseOperationPlanner | None = None,
    *,
    force_all: bool = False,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    max_documents: int | None = None,
    reconcile_relations: bool = True,
) -> dict[str, Any]:
    """Process changed source files and emit explicit provider operations.

    This is the human acceptance path. It performs local reconciliation and
    maintenance first, then creates an auditable ``add_or_replace`` plan for
    each changed document. The planner intentionally does not call the remote
    provider while TOS and Viking parameters are unavailable.
    """

    planner = planner or KnowledgeBaseOperationPlanner()
    reconciliation = catalog.reconcile()
    if force_all:
        changed = [(record, "full_scan") for record in catalog.list(lifecycle="active")]
        if max_documents is not None:
            changed = changed[:max_documents]
    else:
        changed = [(record, "added") for record in reconciliation.added]
        changed.extend((record, "modified") for record in reconciliation.modified)
    pipeline = MaintenancePipeline(catalog, store, agent)
    extraction_results: dict[str, dict[str, Any]] = {}
    if force_all and changed:
        workers = max(1, min(12, int(os.environ.get("RAG_FULL_SCAN_WORKERS", "8"))))
        def extract_one(record: Any) -> tuple[str, dict[str, Any]]:
            try:
                return record.doc_id, pipeline.extract_document(record.doc_id, skip_relations=True)
            except Exception as exc:
                return record.doc_id, {
                    "doc_id": record.doc_id,
                    "version_id": f"{record.doc_id}:v{record.version}",
                    "created": 0,
                    "skipped": False,
                    "error": str(exc),
                }
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screen-full-scan") as executor:
            futures = [executor.submit(extract_one, record) for record, _ in changed]
            for future in as_completed(futures):
                doc_id, result = future.result()
                extraction_results[doc_id] = result
                if progress_callback is not None:
                    progress_callback(result)
        if progress_callback is not None:
            progress_callback({"phase": "finalizing"})
    documents: list[dict[str, Any]] = []
    for record, change_type in changed:
        try:
            extraction = extraction_results.get(record.doc_id) if force_all else None
            if extraction is None:
                extraction = pipeline.extract_document(record.doc_id)
            if force_all and reconcile_relations and "error" not in extraction:
                pipeline.reconcile_document_relations(record.doc_id)
            labels, claim_summaries, pending = _document_labels(store, record.doc_id, change_type)
            if extraction.get("error"):
                labels = [label for label in labels if label != "normal"]
                if "scan_error" not in labels:
                    labels.append("scan_error")
        except Exception as exc:
            extraction = {
                "doc_id": record.doc_id,
                "version_id": f"{record.doc_id}:v{record.version}",
                "created": 0,
                "skipped": False,
                "error": str(exc),
            }
            labels, claim_summaries, pending = ["scan_error"], [], []
        reasons = []
        if "conflict" in labels:
            reasons.append("发现同范围声明冲突")
        if "supersession_candidate" in labels:
            reasons.append("发现可能的替代关系")
        if "claim_review" in labels:
            reasons.append("声明抽取置信度不足")
        if "scan_error" in labels:
            reasons.append(f"扫描失败：{extraction.get('error', '未知错误')}")
        if not reasons:
            reasons.append("未发现需要人工审批的关系")
        scan_failed = bool(extraction.get("error"))
        maintenance_gate = (
            "blocked" if scan_failed
            else "pending_review" if pending
            else "ready"
        )
        metadata = {
            **record.metadata,
            "maintenance_labels": labels,
            "maintenance_gate": maintenance_gate,
            "maintenance_status": (
                "scan_error" if scan_failed
                else "pending_review" if pending
                else "normal"
            ),
            "maintenance_attempted_version": record.version,
            "maintenance_attempted_at": extraction.get("extracted_at") or utc_now(),
            "pending_review_count": len(pending),
        }
        if extraction.get("error"):
            metadata["maintenance_error"] = extraction["error"]
        else:
            metadata.pop("maintenance_error", None)
            metadata["maintenance_version"] = record.version
            metadata["maintenance_scanned_at"] = extraction.get("extracted_at") or utc_now()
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
        "mode": "full_scan" if force_all else "plan",
        "knowledge_base_request_sent": False,
        "message": "维护层已完成；每个处理文档都已生成明确的火山知识库操作计划。",
        "reconcile": {
            "added": len(reconciliation.added),
            "modified": len(reconciliation.modified),
            "unchanged": len(reconciliation.unchanged),
            "missing": len(reconciliation.missing),
            "processed": len(documents),
            "failed": sum(1 for item in documents if "error" in item["extraction"]),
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
        change_type = "full_scan"
        labels, _, pending = _document_labels(store, doc_id, change_type)
        if record.metadata.get("maintenance_error"):
            labels = [label for label in labels if label != "normal"]
            if "scan_error" not in labels:
                labels.append("scan_error")
        catalog.update_metadata(
            doc_id,
            {
                **record.metadata,
                "maintenance_labels": labels,
                "maintenance_gate": (
                    "blocked" if record.metadata.get("maintenance_error")
                    else "pending_review" if pending
                    else "ready"
                ),
                "maintenance_status": (
                    "scan_error" if record.metadata.get("maintenance_error")
                    else "pending_review" if pending
                    else "normal"
                ),
                "pending_review_count": len(pending),
            },
        )
