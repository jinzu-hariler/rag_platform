"""Upload identity: deterministic reuse and explicit version choices.

Similarity only produces candidates. It never silently merges documents or approves
conflicting content. Original bytes and historical version identities stay intact.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
import unicodedata
from pathlib import Path

from .catalog import ConcurrentModificationError, DocumentNotFoundError
from .document_match import compare_bodies, document_body
from .intake_lock import intake_lock

_INTAKE_LOCK = threading.RLock()


class IdentityChoiceRequired(ValueError):
    def __init__(self, candidates):
        super().__init__("发现可能属于同一文档的修订稿，请核对差异并选择归属；文件名不决定版本。")
        self.detail = {"code": "knowledge_identity_choice", "message": str(self), "candidates": candidates}


def content_fingerprint(text: str) -> str:
    """Ignore encoding/line endings, not dates, numbers, punctuation or JSON metadata."""
    text = unicodedata.normalize("NFC", text.lstrip("\ufeff")).replace("\r\n", "\n").replace("\r", "\n")
    try:
        payload = json.loads(text)
    except ValueError:
        canonical = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    else:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _article_identity(text: str):
    body = document_body(text)
    title = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    title = title.group(1).strip().casefold() if title else ""
    # Use complete article URLs, never just a common publisher/domain.
    urls = set(re.findall(r"https?://[^\s<>\"）)]+", body))
    return title, {url.rstrip("/.,") for url in urls}


def plan_upload(catalog, filename: str, text: str, *, source_sha256: str = "",
                version_of_document_id: str | None = None, independent: bool = False,
                expected_version_id: str | None = None):
    records = catalog.list(lifecycle="active")
    deleted_records = catalog.list(lifecycle="deleted") if not version_of_document_id and not independent else []
    target = None
    if version_of_document_id:
        target = catalog.get(version_of_document_id)
        if target.lifecycle != "active":
            raise DocumentNotFoundError(version_of_document_id)
        if expected_version_id and expected_version_id != f"{target.doc_id}:v{target.version}":
            raise ConcurrentModificationError("目标文档已有更新，请刷新后重新确认版本归属")
    fingerprint = content_fingerprint(text)
    # Include historical versions; re-uploading v1 must not roll the head back or create v3.
    ordered = sorted(records + deleted_records,
                     key=lambda item: (item.lifecycle != "active", item.doc_id != version_of_document_id,
                                       item.created_at, item.doc_id))
    for record in ordered:
        versions = catalog.list_versions(record.doc_id)
        if record.lifecycle == "deleted":
            versions = [version for version in versions if version["version"] == record.version]
        for version in versions:
            metadata = version.get("metadata", {})
            same_source = bool(source_sha256 and metadata.get("knowledge_source_sha256") == source_sha256)
            same_text = fingerprint == content_fingerprint(catalog.read_version(version["version_id"]))
            if (record.lifecycle == "active" and same_text
                    and (not source_sha256 or same_source or Path(filename).suffix.lower() in {".md", ".txt"})):
                return {"record": record, "reuse": version,
                        "reason": "原件完全一致" if same_source else "正文内容一致（忽略编码、换行及 JSON 排版）"}
            if (record.lifecycle == "deleted" and same_text
                    and (same_source or Path(filename).suffix.lower() in {".md", ".txt"})):
                return {"record": record, "reuse": version,
                        "reason": "恢复已删除的相同文档（重新执行健康检查）", "restore_deleted": True}
    if not target and not independent:
        candidates = []
        for candidate_record in records:
            if candidate_record.metadata.get("ingest_source") in {"docflow_media", "docflow_media_markdown"}:
                continue
            old = catalog.read_version(f"{candidate_record.doc_id}:v{candidate_record.version}")
            match = compare_bodies(old, text)
            title, urls = _article_identity(text)
            old_title, old_urls = _article_identity(old)
            target_filename = candidate_record.metadata.get("knowledge_source_filename") or candidate_record.name
            same_title = bool(title and title == old_title)
            same_source = bool(urls & old_urls)
            same_name = Path(filename).name == Path(target_filename).name
            related = match["score"] >= .8 or match["score"] >= .6 and (same_title or same_source)
            reasons = []
            if same_title:
                reasons.append("文章标题一致")
            if same_source:
                reasons.append("引用同一原文链接")
            if match["score"] >= .35:
                reasons.append(f"正文片段相似度 {match['score']:.0%}")
            if same_name:
                reasons.append("文件名相同（仅作提示，不自动归并）")
            if not reasons:
                continue
            diff = match.get("diff")
            if diff is None:
                diff = "\n".join(list(difflib.unified_diff(
                    document_body(old).splitlines(), document_body(text).splitlines(),
                    fromfile="已有版本", tofile="本次上传", n=2,
                ))[:100])
            candidates.append({
                "document_id": candidate_record.doc_id,
                "version_id": f"{candidate_record.doc_id}:v{candidate_record.version}",
                "version_number": candidate_record.version,
                "filename": target_filename,
                "score": match["score"],
                "reasons": reasons,
                "diff": diff,
                "can_append": related,
                "numeric_difference": match.get("numeric_difference", []),
            })
        if candidates:
            candidates.sort(key=lambda item: (-item["score"], item["filename"].casefold(), item["document_id"]))
            raise IdentityChoiceRequired(candidates[:10])
    if not target or independent:
        return {"record": None, "reuse": None,
                "reason": "用户确认作为独立文档" if independent else "新建逻辑文档"}

    old = catalog.read_version(f"{target.doc_id}:v{target.version}")
    match = compare_bodies(old, text)
    title, urls = _article_identity(text)
    old_title, old_urls = _article_identity(old)
    target_filename = target.metadata.get("knowledge_source_filename") or target.name
    same_title = bool(title and title == old_title)
    same_source = bool(urls & old_urls)
    related = match["score"] >= .8 or match["score"] >= .6 and (same_title or same_source)
    if expected_version_id:
        if not related:
            raise ValueError("所选目标与本次文件缺少修订关系证据，请选择新建逻辑文档；不能仅凭文档 ID 归并版本")
        return {"record": target, "reuse": None, "reason": "用户确认追加版本", "identity_evidence": match}

    reasons = []
    if same_title:
        reasons.append("文章标题一致")
    if same_source:
        reasons.append("引用同一原文链接")
    if match["score"] >= .6:
        reasons.append(f"正文片段相似度 {match['score']:.0%}")
    if Path(filename).name == target_filename:
        reasons.append("文件名相同（仅作提示，不自动归并）")
    diff = match.get("diff")
    if diff is None:
        diff = "\n".join(list(difflib.unified_diff(
            document_body(old).splitlines(), document_body(text).splitlines(),
            fromfile="已有版本", tofile="本次上传", n=2,
        ))[:100])
    raise IdentityChoiceRequired([{
        "document_id": target.doc_id, "version_id": f"{target.doc_id}:v{target.version}",
        "version_number": target.version, "filename": target_filename,
        "score": match["score"], "reasons": reasons, "diff": diff, "can_append": related,
        "numeric_difference": match.get("numeric_difference", []),
    }])


def save_upload(catalog, filename: str, text: str, *, original_source=None,
                version_of_document_id=None, independent=False, expected_version_id=None):
    """Serialize identity decisions and retain provenance before expensive extraction."""
    source_name, source = original_source or (filename, text.encode("utf-8"))
    digest = hashlib.sha256(source).hexdigest()
    with _INTAKE_LOCK, intake_lock(catalog.database):
        plan = plan_upload(catalog, filename, text, source_sha256=digest,
                           version_of_document_id=version_of_document_id, independent=independent,
                           expected_version_id=expected_version_id)
        existing, reuse = plan["record"], plan["reuse"]
        catalog.assets.put(source)
        if reuse:
            if plan.get("restore_deleted"):
                existing = catalog.restore(existing.doc_id,
                                           expected_version_id=f"{existing.doc_id}:v{existing.version}",
                                           recheck=True)
            record, version_id = existing, reuse["version_id"]
        else:
            # Content-derived fields and approval belong to a specific version.
            # Never let an older title/source URL leak into the new extraction.
            retained = {key: value for key, value in (existing.metadata if existing else {}).items()
                        if not key.startswith(("knowledge_", "maintenance_", "article_", "identity_"))}
            metadata = {**retained,
                        "ingest_source": "docflow_knowledge_base", "maintenance_needs_scan": True,
                        "maintenance_labels": ["unscanned"], "maintenance_status": "unscanned",
                        "maintenance_gate": "blocked", "pending_review_count": 0,
                        "identity_decision": plan["reason"], "knowledge_filename": filename}
            for key in ("restored_from_version_id", "parent_version_id"):
                metadata.pop(key, None)
            if original_source:
                metadata.update(knowledge_source_filename=source_name, knowledge_source_sha256=digest)
            if existing:
                metadata["parent_version_id"] = f"{existing.doc_id}:v{existing.version}"
                metadata["identity_evidence"] = plan["identity_evidence"]
                record = catalog.update(existing.doc_id, text, metadata=metadata, preserve_source=bool(original_source),
                                        expected_version=existing.version)
            else:
                record = catalog.create(filename, text, metadata=metadata, independent=True)
            version_id = f"{record.doc_id}:v{record.version}"
        catalog.record_upload(record.doc_id, version_id, source_name, digest, "reused" if reuse else "created")
        return {**plan, "record": record}
