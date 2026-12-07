"""Independent full-body recall for non-standard knowledge documents."""
from __future__ import annotations

from rag_agent.catalog import utc_now
from rag_agent.document_match import changed_quotes, compare_bodies, document_body, normalized_body


HEALTH_SCAN_REVISION = 2


def needs_health_scan(record) -> bool:
    metadata = record.metadata
    return (
        metadata.get("maintenance_needs_scan") is True
        or metadata.get("maintenance_version") != record.version
        or metadata.get("maintenance_health_revision") != HEALTH_SCAN_REVISION
        or metadata.get("maintenance_status") not in {"normal", "duplicate", "pending_review"}
    )


def recall_body_reviews(catalog, store, record, text: str) -> int:
    """Persist verifiable differences, never merge or delete from similarity alone."""
    version_id = f"{record.doc_id}:v{record.version}"
    text = document_body(text)
    evidence = []
    pending = 0
    duplicate = False
    candidates = []
    parent_id = record.metadata.get("parent_version_id")
    if parent_id and any(item["version_id"] == parent_id for item in catalog.list_versions(record.doc_id)):
        parent_text = document_body(catalog.read_version(parent_id))
        match = compare_bodies(text, parent_text)
        evidence.append({"document_id": record.doc_id, "version_id": parent_id, "explicit_parent": True, **match})
        if parent_text != text:
            candidates.append((record, parent_id, parent_text))
    for other in sorted(catalog.list(lifecycle="active"), key=lambda item: (item.created_at, item.doc_id)):
        if other.doc_id == record.doc_id:
            continue
        other_version_id = f"{other.doc_id}:v{other.version}"
        other_text = document_body(catalog.read_version(other_version_id))
        match = compare_bodies(text, other_text)
        if match["score"] < .35:
            continue
        evidence.append({"document_id": other.doc_id, "version_id": other_version_id, **match})
        if match["relation"] == "content_duplicate":
            duplicate |= (other.created_at, other.doc_id) < (record.created_at, record.doc_id)
            continue
        candidates.append((other, other_version_id, other_text))
    seen_bodies = set()
    for other, other_version_id, other_text in candidates:
        if duplicate and other.doc_id != record.doc_id:
            continue
        body = normalized_body(other_text)
        if body in seen_bodies:
            continue
        seen_bodies.add(body)
        quotes = changed_quotes(text, other_text)
        if not quotes:
            continue
        claims = []
        for source_record, source_version, source, quote in (
            (record, version_id, text, quotes[0]),
            (other, other_version_id, other_text, quotes[1]),
        ):
            claims.append(store._insert_claim(
                doc_id=source_record.doc_id, version_id=source_version, chunk_id="body_review",
                item={"subject": "文档正文", "predicate": "正文差异", "object": quote,
                      "quote": quote, "_source_chunk": source, "source_section": "正文", "confidence": .85},
                extracted_at=utc_now(),
            ))
        if (record.created_at, record.doc_id) < (other.created_at, other.doc_id):
            claims.reverse()
        store._create_review(task_type="relation", claim_id=claims[0].claim_id,
                             other_claim_id=claims[1].claim_id, proposed_relation="contradicts",
                             effective_at=None, confidence=.85,
                             reason="同一文档版本间存在正文差异，需核对关键事实" if other.doc_id == record.doc_id else
                             "全文片段相似但正文存在差异，需人工核对；不依据相似分数自动合并或删除")
        pending += 1
    catalog.update_metadata(record.doc_id, {
        **catalog.get(record.doc_id).metadata, "body_match_evidence": evidence,
        "article_duplicate_version": record.version if duplicate else None,
    }, expected_version=record.version)
    return pending
