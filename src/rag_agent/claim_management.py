"""Manual claim maintenance against immutable document versions."""
from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from .catalog import utc_now
from .maintenance import (
    ClaimExtractionError, MaintenanceStore, _claim_identity, _claim_quality_reason,
    _comparison_key, _normalize_date,
)


class ClaimNotFoundError(LookupError):
    pass


class ClaimChangedError(ValueError):
    pass


def revision(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class ClaimManager:
    def __init__(self, store: MaintenanceStore):
        self.database = store.database

    @contextmanager
    def _write(self):
        with self.database.connect() as connection:
            if connection.dialect == "sqlite":
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _row(connection, claim_id: str, *, lock=False) -> dict:
        sql = "SELECT * FROM claims WHERE claim_id = ?"
        if lock and connection.dialect == "postgresql":
            sql += " FOR UPDATE"
        row = connection.execute(sql, (claim_id,)).fetchone()
        if row is None:
            raise ClaimNotFoundError("声明不存在")
        return dict(row)

    @staticmethod
    def _source(connection, doc_id: str, version_id: str, *, lock=False):
        sql = "SELECT * FROM documents WHERE doc_id = ?"
        if lock and connection.dialect == "postgresql":
            sql += " FOR UPDATE"
        doc = connection.execute(sql, (doc_id,)).fetchone()
        version = connection.execute(
            "SELECT content, version FROM document_versions WHERE doc_id = ? AND version_id = ?",
            (doc_id, version_id),
        ).fetchone()
        if not doc or not version:
            raise ClaimNotFoundError("来源文档或版本不存在")
        return dict(doc), dict(version)

    def detail(self, claim_id: str) -> dict:
        with self.database.connect() as connection:
            row = self._row(connection, claim_id)
            doc, version = self._source(connection, row["doc_id"], row["version_id"])
            history = [dict(item) for item in connection.execute(
                "SELECT * FROM claim_changes WHERE claim_id = ? ORDER BY changed_at DESC, change_id DESC",
                (claim_id,),
            ).fetchall()]
        for item in history:
            for field in ("before", "after", "invalidated"):
                item[field] = json.loads(item.pop(f"{field}_json"))
        return {
            "claim": {**row, "scope": json.loads(row["scope_json"]), "revision": revision(row)},
            "document_title": doc["name"], "document_lifecycle": doc["lifecycle"],
            "version": version["version"], "source_content": version["content"], "history": history,
            "can_restore": bool(row["lifecycle_status"] == "retracted" and history and history[0]["action"] == "delete"),
        }

    @staticmethod
    def _fields(payload: dict, source: str) -> dict:
        values = {}
        for field in ("subject", "predicate", "object", "quote", "market", "platform", "objective", "notes"):
            values[field] = str(payload.get(field) or "").strip()
        reason = _claim_quality_reason(values)
        if reason:
            raise ClaimExtractionError(reason)
        if values["quote"] not in source:
            raise ClaimExtractionError("原文引句必须是所选文档版本中的连续原文，请从原文复制")
        for field in ("market", "platform", "objective"):
            values[field] = values[field] or None
        for field in ("valid_from", "valid_to"):
            values[field] = _normalize_date(payload.get(field), field)
        if values["valid_from"] and values["valid_to"] and values["valid_from"] > values["valid_to"]:
            raise ClaimExtractionError("生效日期不能晚于失效日期")
        values["claim_type"] = payload.get("claim_type", "fact")
        if values["claim_type"] not in {"fact", "opinion"}:
            raise ClaimExtractionError("声明类型只能是事实或观点")
        values["comparison_key"] = _comparison_key(
            values["subject"], values["predicate"], values["market"], values["platform"], values["objective"],
        )
        return values

    @staticmethod
    def _audit(connection, action, before, after, reason, invalidated=None):
        connection.execute(
            """INSERT INTO claim_changes
               (change_id, claim_id, version_id, action, reason, before_json, after_json, invalidated_json, changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("change_" + uuid.uuid4().hex, after["claim_id"], after["version_id"], action, reason,
             json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
             json.dumps(invalidated or {}, ensure_ascii=False), datetime.now(timezone.utc).isoformat(timespec="microseconds")),
        )

    @staticmethod
    def _refresh_count(connection, version_id):
        connection.execute(
            """UPDATE claim_extractions SET claim_count = (
                   SELECT COUNT(*) FROM claims WHERE version_id = ? AND lifecycle_status <> 'retracted'
               ) WHERE version_id = ?""", (version_id, version_id),
        )

    @staticmethod
    def _needs_scan(connection, doc_ids):
        # Preserve document bytes and version identity. Never publish as a side effect.
        for doc_id in sorted(doc_ids):
            doc = connection.execute("SELECT metadata_json, version FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if doc:
                metadata = json.loads(doc["metadata_json"])
                metadata.update(maintenance_needs_scan=True, maintenance_gate="blocked", maintenance_status="unscanned",
                                maintenance_labels=["unscanned"])
                metadata.pop("maintenance_manual_label", None)
                metadata.pop("maintenance_manual_label_version", None)
                connection.execute("UPDATE documents SET metadata_json = ? WHERE doc_id = ?",
                                   (json.dumps(metadata, ensure_ascii=False), doc_id))
                connection.execute("UPDATE document_versions SET metadata_json = ? WHERE doc_id = ? AND version = ?",
                                   (json.dumps(metadata, ensure_ascii=False), doc_id, doc["version"]))
                connection.execute("DELETE FROM knowledge_fast_match_fields WHERE doc_id = ?", (doc_id,))

    @staticmethod
    def _invalidate(connection, claim_id):
        relations = [dict(row) for row in connection.execute(
            "SELECT * FROM claim_relations WHERE source_claim_id = ? OR target_claim_id = ?", (claim_id, claim_id),
        ).fetchall()]
        tasks = [dict(row) for row in connection.execute(
            "SELECT * FROM review_tasks WHERE (claim_id = ? OR other_claim_id = ?) AND status = 'pending'",
            (claim_id, claim_id),
        ).fetchall()]
        peers = {claim_id}
        for edge in relations:
            peers.update((edge["source_claim_id"], edge["target_claim_id"]))
        for task in tasks:
            peers.update(value for value in (task["claim_id"], task["other_claim_id"]) if value)
        connection.execute("DELETE FROM claim_relations WHERE source_claim_id = ? OR target_claim_id = ?", (claim_id, claim_id))
        connection.execute(
            """UPDATE review_tasks SET status = 'dismissed', resolution = ?, resolved_at = ?
               WHERE (claim_id = ? OR other_claim_id = ?) AND status = 'pending'""",
            ("声明被人工修改或删除，原判断失效；请重新扫描", utc_now(), claim_id, claim_id),
        )
        doc_ids = set()
        for peer in peers:
            row = connection.execute("SELECT doc_id FROM claims WHERE claim_id = ?", (peer,)).fetchone()
            if row:
                doc_ids.add(row["doc_id"])
            connection.execute(
                """UPDATE claims SET verification_status = 'unverified'
                   WHERE claim_id = ? AND verification_status = 'contested'
                     AND NOT EXISTS (SELECT 1 FROM claim_relations WHERE
                         (source_claim_id = ? OR target_claim_id = ?) AND relation_type = 'contradicts')
                     AND NOT EXISTS (SELECT 1 FROM review_tasks WHERE
                         (claim_id = ? OR other_claim_id = ?) AND status = 'pending')""",
                (peer, peer, peer, peer, peer),
            )
        return {"relations": relations, "pending_reviews": tasks}, doc_ids

    def create(self, payload: dict) -> str:
        with self._write() as connection:
            doc, source = self._source(connection, payload["doc_id"], payload["version_id"], lock=True)
            if doc["lifecycle"] != "active" or doc["version"] != source["version"]:
                raise ClaimChangedError("只能为有效文档的当前版本新增声明，请重新选择来源")
            values = self._fields(payload, source["content"])
            identity = _claim_identity(
                version_id=payload["version_id"], subject=values["subject"], predicate=values["predicate"],
                object_=values["object"], scope={}, market=values["market"], platform=values["platform"],
                objective=values["objective"], valid_from=values["valid_from"], valid_to=values["valid_to"],
                published_at=None, observed_at=None,
            )
            claim_id = "claim_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
            if connection.execute("SELECT 1 FROM claims WHERE claim_id = ?", (claim_id,)).fetchone():
                raise ClaimChangedError("该版本已有相同声明（可能已删除），请查找后编辑或恢复")
            row = {
                "claim_id": claim_id, "doc_id": doc["doc_id"], "version_id": payload["version_id"],
                "source_chunk_id": "manual", "source_section": "其他", "scope_json": "{}",
                "authority_level": "unknown", "extraction_confidence": 0.0, "decay_anchor_source": "unknown",
                "lifecycle_status": "active", "verification_status": "unverified", "extracted_at": utc_now(), **values,
            }
            columns = list(row)
            connection.execute(
                f"INSERT INTO claims ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})", list(row.values()),
            )
            after = self._row(connection, claim_id)
            self._audit(connection, "create", None, after, payload["reason"])
            self._refresh_count(connection, after["version_id"])
            self._needs_scan(connection, {doc["doc_id"]})
        return claim_id

    def change(self, claim_id: str, action: str, payload: dict) -> str:
        with self._write() as connection:
            before = self._row(connection, claim_id, lock=True)
            if revision(before) != payload["expected_revision"]:
                raise ClaimChangedError("声明已被修改或扫描更新，请重新打开详情后再操作")
            doc, source = self._source(connection, before["doc_id"], before["version_id"], lock=True)
            if doc["lifecycle"] != "active":
                raise ClaimChangedError("来源文档当前不可用，请先恢复来源文档")
            invalidated = {}
            affected = {before["doc_id"]}
            if action == "restore":
                latest = connection.execute(
                    "SELECT action, before_json FROM claim_changes WHERE claim_id = ? ORDER BY changed_at DESC, change_id DESC LIMIT 1",
                    (claim_id,),
                ).fetchone()
                if before["lifecycle_status"] != "retracted" or not latest or latest["action"] != "delete":
                    raise ClaimChangedError("只能恢复人工删除的声明")
                prior = json.loads(latest["before_json"])
                lifecycle = prior["lifecycle_status"]
                if source["version"] != doc["version"] and lifecycle == "active":
                    lifecycle = "historical"
                updates = {"lifecycle_status": lifecycle, "verification_status": "unverified"}
            elif action in {"update", "delete"}:
                if before["lifecycle_status"] == "retracted":
                    raise ClaimChangedError("声明已被删除，请先恢复")
                if action == "update":
                    updates = self._fields(payload, source["content"])
                    updates["verification_status"] = "unverified"
                    if updates["claim_type"] != before["claim_type"] and before["source_section"] == "行业观察":
                        updates["source_section"] = "其他"
                    # Preserve the stable claim ID and all pre-edit evidence in the audit.
                else:
                    updates = {"lifecycle_status": "retracted", "verification_status": "unverified"}
                invalidated, affected = self._invalidate(connection, claim_id)
            else:
                raise ValueError("未知声明操作")
            connection.execute(
                f"UPDATE claims SET {', '.join(field + ' = ?' for field in updates)} WHERE claim_id = ?",
                [*updates.values(), claim_id],
            )
            after = self._row(connection, claim_id)
            self._audit(connection, action, before, after, payload["reason"], invalidated)
            self._refresh_count(connection, after["version_id"])
            self._needs_scan(connection, affected)
        return claim_id
