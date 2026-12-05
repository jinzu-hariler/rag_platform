"""Explicit, offline SQLite repair of a verified mixed knowledge version chain.

Plan first; callers must stop writers and take a SQLite backup before apply.
The currently published suffix keeps its IDs and cloud keys. Moved history gets
an auditable redirect, not a deleted original or an automatic cloud operation.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .document_match import compare_bodies


def split_mixed_chain(database, document_id, first_kept_version, *, apply=False):
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        source = dict(db.execute("SELECT * FROM documents WHERE doc_id=?", (document_id,)).fetchone())
        rows = [dict(row) for row in db.execute(
            "SELECT * FROM document_versions WHERE doc_id=? ORDER BY version", (document_id,))]
        moved = [row for row in rows if row["version"] < first_kept_version]
        kept = [row for row in rows if row["version"] >= first_kept_version]
        if source["lifecycle"] != "active" or not moved or not kept or source["version"] != kept[-1]["version"]:
            raise ValueError("Requires an active, complete mixed chain and an explicit split boundary")
        if compare_bodies(moved[-1]["content"], kept[0]["content"])["score"] >= .35:
            raise ValueError("Boundary is not demonstrably independent; manual review required")
        for family in (moved, kept):
            if any(compare_bodies(family[0]["content"], row["content"])["score"] < .6 for row in family[1:]):
                raise ValueError("Selected side contains more than one content family")
        new_id = "doc_" + uuid.uuid5(uuid.NAMESPACE_URL, f"docflow:identity-repair:{document_id}:{first_kept_version}").hex
        mapping = {row["version_id"]: f"{new_id}:v{row['version']}" for row in moved}
        plan = {"source_document_id": document_id, "new_document_id": new_id,
                "moved_versions": mapping, "kept_versions": [row["version_id"] for row in kept],
                "cloud_objects_changed": False}
        if not apply:
            return plan
        db.execute("PRAGMA defer_foreign_keys=ON")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        def encode(value):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)

        def recheck(metadata):
            metadata = {key: value for key, value in metadata.items() if not key.startswith("maintenance_")}
            return {**metadata, "maintenance_needs_scan": True, "maintenance_gate": "blocked",
                    "maintenance_status": "unscanned", "maintenance_labels": ["unscanned"],
                    "pending_review_count": 0}

        head = moved[-1]
        metadata = recheck(json.loads(head["metadata_json"]))
        for key in ("parent_version_id", "knowledge_raw_tos_version_id", "restored_from_version_id"):
            if metadata.get(key) in mapping:
                metadata[key] = mapping[metadata[key]]
        metadata["version_repair_origin"] = {"document_id": document_id, "versions": mapping, "at": now}
        name = metadata.get("knowledge_source_filename") or source["name"]
        relative = str(Path(name).with_name(f"{Path(name).stem} [{new_id[4:12]}]{Path(name).suffix}"))
        document = {**source, "doc_id": new_id, "relative_path": relative, "name": name,
                    "version": head["version"], "content_hash": head["content_hash"],
                    "size_bytes": len(head["content"].encode()), "created_at": moved[0]["created_at"],
                    "updated_at": now, "metadata_json": encode(metadata)}
        columns = list(document)
        db.execute(f"INSERT INTO documents ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                   [document[column] for column in columns])
        for row in moved:
            old_version = row["version_id"]
            new_version = mapping[old_version]
            meta = json.loads(row["metadata_json"])
            for key in ("parent_version_id", "knowledge_raw_tos_version_id", "restored_from_version_id"):
                if meta.get(key) in mapping:
                    meta[key] = mapping[meta[key]]
            db.execute("UPDATE document_versions SET doc_id=?,version_id=?,metadata_json=? WHERE version_id=?",
                       (new_id, new_version, encode(meta), old_version))
            for table in ("claims", "document_uploads", "knowledge_fast_match_fields"):
                db.execute(f"UPDATE {table} SET doc_id=?,version_id=? WHERE version_id=?",
                           (new_id, new_version, old_version))
            db.execute("UPDATE claim_extractions SET version_id=? WHERE version_id=?", (new_version, old_version))
            for table in ("docflow_kb_sync_objects", "docflow_kb_sync_version_objects"):
                db.execute(f"UPDATE {table} SET document_id=?,version_id=? WHERE document_id=? AND version_id=?",
                           (new_id, new_version, document_id, old_version))
        db.execute("UPDATE document_versions SET metadata_json=? WHERE version_id=?",
                   (encode(metadata), mapping[head["version_id"]]))
        # Keep the live suffix's version IDs and remote publication untouched.
        # Remove source/title fields inherited from the unrelated IAB document.
        for row in kept:
            meta = json.loads(source["metadata_json"] if row == kept[-1] else row["metadata_json"])
            meta = {key: value for key, value in meta.items() if not key.startswith("knowledge_")
                    or key.startswith(("knowledge_source_filename", "knowledge_source_sha256", "knowledge_raw_tos_"))}
            meta["knowledge_filename"] = meta["knowledge_source_filename"]
            if row == kept[0]:
                meta.pop("parent_version_id", None)
                meta.pop("identity_evidence", None)
                meta["identity_decision"] = "修复错误归并：独立文档起点（保留历史版本号）"
            if row == kept[-1]:
                meta = recheck(meta)
                meta["version_relocations"] = {old: {"document_id": new_id, "version_id": new}
                                                   for old, new in mapping.items()}
                meta["version_repair_at"] = now
                db.execute("UPDATE documents SET name=?,relative_path=?,metadata_json=?,updated_at=? WHERE doc_id=?",
                           (meta["knowledge_source_filename"], json.loads(kept[0]["metadata_json"])["knowledge_source_filename"],
                            encode(meta), now, document_id))
            db.execute("UPDATE document_versions SET metadata_json=? WHERE version_id=?", (encode(meta), row["version_id"]))
        # Facts from a formerly historical family are not made active by repair.
        db.execute("UPDATE claims SET lifecycle_status='historical' WHERE doc_id=?", (new_id,))
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Foreign-key validation failed; repair rolled back")
        return plan
