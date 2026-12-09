from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from .catalog import LocalDocumentCatalog, utc_now
from .maintenance import MaintenancePipeline, MaintenanceStore
from .knowledge_health import HEALTH_SCAN_REVISION, needs_health_scan
from .models import ReconcileReport
from .volcengine import KnowledgeBaseOperationPlanner


def _unique_labels(labels: list[str]) -> list[str]:
    return list(dict.fromkeys(label for label in labels if label))


def _document_labels(
    store: MaintenanceStore,
    doc_id: str,
    change_type: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    claims = store.list_claims(doc_id=doc_id, limit=10000)
    current_version = (metadata or {}).get("version")
    current_version_id = None
    if current_version is not None:
        current_version_id = f"{doc_id}:v{current_version}"
        claims = [claim for claim in claims if claim.version_id == current_version_id]
    claim_ids = {claim.claim_id for claim in claims}
    pending = [
        detail
        for detail in (store.pending_review_details(limit=10000, version_id=current_version_id) if claim_ids else [])
        if detail["claim_id"] in claim_ids or detail.get("other_claim_id") in claim_ids
    ]
    override = (metadata or {}).get("maintenance_manual_label")
    override_version = (metadata or {}).get("maintenance_manual_label_version")
    if override and override_version == (metadata or {}).get("version", override_version):
        return [override], _claim_summaries(claims), pending
    labels: list[str] = []
    if current_version is not None and (metadata or {}).get("article_duplicate_version") == current_version:
        labels.append("duplicate")
    for task in pending:
        labels.append("pending_review")
        relation = task.get("proposed_relation")
        if relation == "contradicts":
            labels.append("conflict")

    claim_summaries: list[dict[str, Any]] = []
    for claim in claims:
        relations = [
            relation for relation in store.relations_for(claim.claim_id)
            # A prior version of the same article is history, not a competing
            # article in the current knowledge base.
            if not (
                relation.get("related_doc_id") == doc_id
                and relation.get("related_version_id") != current_version_id
            )
        ]
        relation_types = {item["relation_type"] for item in relations}
        if "contradicts" in relation_types:
            labels.extend(("conflict", "contested"))
        if "supersedes" in relation_types and any(
            relation["relation_type"] == "supersedes"
            and relation["target_claim_id"] == claim.claim_id
            for relation in relations
        ):
            labels.append("superseded")
        # Shared facts do not make the containing documents duplicates.
        # Whole-document duplication comes from article_duplicate_version;
        # claim relations remain available for evidence and retrieval.
        if claim.verification_status == "contested":
            labels.extend(("conflict", "contested"))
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
    if not labels:
        labels.insert(0, "pending_review" if pending else "normal")
    elif pending and "pending_review" not in labels:
        labels.append("pending_review")
    return labels, claim_summaries, pending


def _claim_summaries(claims: list[Any]) -> list[dict[str, Any]]:
    return [{
        "claim_id": claim.claim_id,
        "quote": claim.quote,
        "subject": claim.subject,
        "predicate": claim.predicate,
        "object": claim.object,
        "lifecycle_status": claim.lifecycle_status,
        "verification_status": claim.verification_status,
    } for claim in claims]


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
    document_ids: set[str] | None = None,
    stage_callback: Callable[[str, str, int], None] | None = None,
    scan_run_id: str | None = None,
    reconciliation: ReconcileReport | None = None,
    fast_markdown: bool = False,
    candidate_version_ids: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Process changed source files and emit explicit provider operations.

    This is the human acceptance path. It performs local reconciliation and
    maintenance first, then creates an auditable ``add_or_replace`` plan for
    each changed document. The planner intentionally does not call the remote
    provider while TOS and Viking parameters are unavailable.
    """

    planner = planner or KnowledgeBaseOperationPlanner()
    if reconciliation is None:
        reconciliation = catalog.reconcile(document_ids) if document_ids is not None else catalog.reconcile()
    deferred_deleted: list[str] = []
    active_records = (
        catalog.list(lifecycle="active") if document_ids is None
        else [record for record in (*reconciliation.modified, *reconciliation.unchanged) if record.lifecycle == "active"]
    )
    for record in active_records:
        if "to_delete" in record.metadata.get("maintenance_labels", []):
            catalog.soft_delete(record.doc_id)
            deferred_deleted.append(record.doc_id)
    maintenance_modified = 0
    maintenance_modified_ids: set[str] = set()
    if force_all:
        changed = [(record, "full_scan") for record in catalog.list(lifecycle="active")]
        if max_documents is not None:
            changed = changed[:max_documents]
    else:
        changed = [(record, "added") for record in reconciliation.added]
        changed.extend((record, "modified") for record in reconciliation.modified)
        known_ids = {record.doc_id for record, _ in changed}
        for record in active_records:
            if record.doc_id in known_ids:
                continue
            if document_ids is not None or needs_health_scan(record):
                changed.append((record, "modified"))
                maintenance_modified += 1
                maintenance_modified_ids.add(record.doc_id)
    if document_ids is not None:
        changed = [item for item in changed if item[0].doc_id in document_ids]
    pipeline = MaintenancePipeline(
        catalog, store, agent, candidate_version_ids=candidate_version_ids,
    )
    extraction_results: dict[str, dict[str, Any]] = {}
    # In the fast incremental scan, publish each article's result before the
    # next candidate lookup so two new articles in the same batch can match.
    parallel_extraction = not force_all and not fast_markdown and len(changed) > 1
    if (force_all or parallel_extraction) and changed:
        worker_env = "RAG_FULL_SCAN_WORKERS" if force_all else "RAG_SCAN_WORKERS"
        default_workers = 8 if force_all else 4 if catalog.database.dialect == "postgresql" else 1
        try:
            configured_workers = int(os.environ.get(worker_env, str(default_workers)))
        except ValueError:
            configured_workers = default_workers
        workers = max(1, min(12, configured_workers))

        def extract_one(record: Any) -> tuple[str, dict[str, Any]]:
            try:
                return record.doc_id, pipeline.extract_document(
                    record.doc_id,
                    skip_relations=force_all,
                )
            except Exception as exc:
                return record.doc_id, {
                    "doc_id": record.doc_id,
                    "version_id": f"{record.doc_id}:v{record.version}",
                    "created": 0,
                    "skipped": False,
                    "error": str(exc),
                }
        thread_prefix = "screen-full-scan" if force_all else "screen-parallel-scan"
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=thread_prefix) as executor:
            futures = [executor.submit(extract_one, record) for record, _ in changed]
            for future in as_completed(futures):
                doc_id, result = future.result()
                extraction_results[doc_id] = result
                if progress_callback is not None:
                    progress_callback(result)
        if progress_callback is not None and force_all:
            progress_callback({"phase": "finalizing"})
    documents: list[dict[str, Any]] = []
    for record, change_type in changed:
        try:
            extraction = extraction_results.get(record.doc_id) if (force_all or parallel_extraction) else None
            if extraction is None:
                extraction = pipeline.extract_document(
                    record.doc_id,
                    fast_markdown=fast_markdown or (document_ids is not None and len(document_ids) == 1),
                    stage_callback=stage_callback,
                )
            if force_all and reconcile_relations and "error" not in extraction:
                pipeline.reconcile_document_relations(record.doc_id)
            latest = catalog.get(record.doc_id)
            if latest.version == record.version:
                record = latest
            labels, claim_summaries, pending = _document_labels(
                store, record.doc_id, change_type,
                {**record.metadata, "version": record.version},
            )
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
        if "duplicate" in labels:
            reasons.append("发现重复或可能的替代关系")
        if "scan_error" in labels:
            reasons.append(f"扫描失败：{extraction.get('error', '未知错误')}")
        if "pending_review" in labels and not reasons:
            reasons.append("原文未能抽取可信声明，需人工审批")
        if not reasons:
            reasons.append("未发现需要人工审批的关系")
        scan_failed = bool(extraction.get("error"))
        maintenance_gate = (
            "blocked" if scan_failed
            else "pending_review" if pending
            else "blocked" if "duplicate" in labels
            else "ready"
        )
        metadata = {
            **record.metadata,
            "maintenance_labels": labels,
            "maintenance_gate": maintenance_gate,
            "maintenance_status": (
                "scan_error" if scan_failed
                else "pending_review" if pending
                else "duplicate" if "duplicate" in labels
                else "normal"
            ),
            "maintenance_attempted_version": record.version,
            "maintenance_attempted_at": extraction.get("extracted_at") or utc_now(),
            "pending_review_count": len(pending),
            "maintenance_run_id": scan_run_id,
        }
        if metadata.get("maintenance_manual_label_version") != record.version:
            metadata.pop("maintenance_manual_label", None)
            metadata.pop("maintenance_manual_label_version", None)
        if extraction.get("error"):
            metadata["maintenance_error"] = extraction["error"]
        else:
            metadata.pop("maintenance_error", None)
            metadata.pop("maintenance_needs_scan", None)
            metadata["maintenance_version"] = record.version
            metadata["maintenance_health_revision"] = HEALTH_SCAN_REVISION
            metadata["maintenance_scanned_at"] = extraction.get("extracted_at") or utc_now()
        record = catalog.update_metadata(record.doc_id, metadata, expected_version=record.version)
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
        related_doc_ids = store.document_ids_for_claims(related_claim_ids)
        refresh_document_labels(catalog, store, related_doc_ids - {record.doc_id})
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
        if progress_callback is not None and not force_all and not parallel_extraction:
            progress_callback(extraction)

    if document_ids is None:
        summary = {
            "added": len(reconciliation.added),
            "modified": len(reconciliation.modified) + maintenance_modified,
            "unchanged": sum(
                record.doc_id not in maintenance_modified_ids
                for record in reconciliation.unchanged
            ),
            "missing": len(reconciliation.missing),
        }
    else:
        selected = document_ids
        summary = {
            "added": sum(record.doc_id in selected for record in reconciliation.added),
            "modified": sum(record.doc_id in selected for record in reconciliation.modified)
                + len(maintenance_modified_ids & selected),
            "unchanged": sum(
                record.doc_id in selected and record.doc_id not in maintenance_modified_ids
                for record in reconciliation.unchanged
            ),
            "missing": sum(record.doc_id in selected for record in reconciliation.missing),
        }
    return {
        "mode": "full_scan" if force_all else "plan",
        "knowledge_base_request_sent": False,
        "message": "维护层已完成；每个处理文档都已生成明确的火山知识库操作计划。",
        "reconcile": {
            **summary,
            "processed": len(documents),
            "deferred_deleted": len(deferred_deleted),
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
        if record.metadata.get("maintenance_needs_scan") is True:
            continue
        change_type = "full_scan"
        labels, _, pending = _document_labels(
            store, doc_id, change_type,
            {**record.metadata, "version": record.version},
        )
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
                    else "blocked" if "duplicate" in labels
                    else "ready"
                ),
                "maintenance_status": (
                    "scan_error" if record.metadata.get("maintenance_error")
                    else "pending_review" if pending
                    else "duplicate" if "duplicate" in labels
                    else "normal"
                ),
                "pending_review_count": len(pending),
            },
        )


def repair_claim_duplicate_labels(
    catalog: LocalDocumentCatalog, store: MaintenanceStore,
) -> list[str]:
    """Recompute legacy claim-only duplicate gates without rerunning extraction."""
    candidates = {
        record.doc_id for record in catalog.list(lifecycle="active")
        if record.metadata.get("maintenance_status") == "duplicate"
        and set(record.metadata.get("maintenance_labels") or []) == {"duplicate"}
        and record.metadata.get("maintenance_version") == record.version
        and record.metadata.get("article_duplicate_version") != record.version
        and record.metadata.get("maintenance_needs_scan") is not True
        and not record.metadata.get("maintenance_error")
        and not (record.metadata.get("maintenance_manual_label")
                 and record.metadata.get("maintenance_manual_label_version") == record.version)
    }
    refresh_document_labels(catalog, store, candidates)
    return sorted(candidates)
