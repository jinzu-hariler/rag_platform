from __future__ import annotations

import json
import hashlib
import os
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .catalog import LocalDocumentCatalog, utc_now
from .database import Database, DatabaseConnection


RELATIONS = {"supports", "contradicts", "supersedes", "qualifies", "duplicate", "none"}
LIFECYCLE_STATUSES = {"active", "historical", "superseded", "retracted"}
VERIFICATION_STATUSES = {"verified", "unverified", "contested"}
AUTO_RELATION_THRESHOLD = 0.82
REVIEW_THRESHOLD = 0.65
DEFAULT_DOMAIN_KEYWORDS = (
    "广告", "媒介", "投放", "品牌", "营销", "媒体", "受众", "转化", "曝光",
    "创意", "平台", "视频", "搜索", "户外", "市场", "行业", "传播", "程序化",
    "活动", "规则", "advertising", "media", "marketing", "campaign",
)
METADATA_FIELD_PATTERN = re.compile(
    r"^(?:原文)?(?:发布日期|发布时间|日期|链接|来源|作者|标题|分类|更新时间|网址|url)$|"
    r"^(?:原文)?(?:链接|来源|日期)(?:为|是|标注为)?$",
    re.IGNORECASE,
)
METADATA_LINE_PATTERN = re.compile(
    r"^\s*(?:[*#>-]\s*)?(?:原文)?(?:发布日期|发布时间|日期|链接|来源|作者|标题|分类|更新时间|网址|url)\s*[:：]",
    re.IGNORECASE,
)
GENERIC_SUBJECTS = frozenset({
    "本文", "该文", "该文章", "文章", "文档", "该文档", "文档内容", "本篇文章", "作者",
    "原文", "该原文", "原文章", "这篇文章", "该声明", "该陈述", "该报告", "该广告",
    "该短片", "该项目", "该案例", "该活动", "该指南", "该合作", "该方案", "该规则",
})
GENERIC_OBJECTS = frozenset({
    "该影片", "该文档", "该文章", "该声明", "该报告", "该广告", "该项目", "该案例",
    "该活动", "该指南", "该方案", "该规则", "其内容", "其结果", "相关内容",
})


class ClaimExtractionError(ValueError):
    pass


class ClaimAgent(Protocol):
    def extract_claims(self, chunk: str, metadata: dict[str, Any]) -> list[dict[str, Any]]: ...

    def classify_relations(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ClaimRecord:
    claim_id: str
    doc_id: str
    version_id: str
    source_chunk_id: str
    quote: str
    subject: str
    predicate: str
    object: str
    scope: dict[str, Any]
    market: str | None
    platform: str | None
    objective: str | None
    comparison_key: str
    valid_from: str | None
    valid_to: str | None
    published_at: str | None
    observed_at: str | None
    decay_anchor: str | None
    decay_anchor_source: str
    authority_level: str
    extraction_confidence: float
    lifecycle_status: str
    verification_status: str
    review_at: str | None
    notes: str
    extracted_at: str
    document_created_at: str | None = None
    document_lifecycle: str = "active"
    extraction_complete: bool = False


@dataclass(frozen=True)
class ReviewTask:
    task_id: str
    task_type: str
    claim_id: str
    other_claim_id: str | None
    proposed_relation: str | None
    effective_at: str | None
    confidence: float
    reason: str
    status: str
    resolution: str | None
    created_at: str
    resolved_at: str | None


@dataclass(frozen=True)
class RankedClaim:
    claim: ClaimRecord
    relevance: float
    decay: float
    authority_weight: float
    final_score: float
    pending_review: bool


def chunk_document(text: str, max_chars: int = 4000) -> list[tuple[str, str]]:
    paragraphs = [part for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        while len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:max_chars])
            paragraph = paragraph[max_chars:]
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) > max_chars and current:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)
    return [(f"chunk_{index:04d}", chunk) for index, chunk in enumerate(chunks, 1)]


def _normalize_date(value: Any, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ClaimExtractionError(f"{field} must be a YYYY-MM-DD string or null")
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        raise ClaimExtractionError(f"invalid {field}: {value!r}") from None


def _filename_date(name: str) -> str | None:
    match = re.search(r"(?<!\d)(\d{2})-(\d{2})-(\d{2})(?!\d)", name)
    if match is None:
        return None
    year, month, day = map(int, match.groups())
    year += 2000 if year < 70 else 1900
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _terms(text: str) -> set[str]:
    lowered = text.casefold()
    terms = set(re.findall(r"[a-z0-9_]+", lowered))
    cjk = "".join(re.findall(r"[\u3400-\u9fff]", lowered))
    terms.update(cjk[index:index + 2] for index in range(max(0, len(cjk) - 1)))
    terms.update(cjk[index:index + 3] for index in range(max(0, len(cjk) - 2)))
    return terms


def _similarity(left: str, right: str) -> float:
    left_terms = _terms(left)
    right_terms = _terms(right)
    if not left_terms or not right_terms:
        return 0.0
    return len(left_terms & right_terms) / len(left_terms | right_terms)


def _comparison_value(value: str | None) -> str:
    """Normalize a core comparison field while preserving original text."""

    return re.sub(r"[\s\W_]+", "", str(value or "").casefold())


def _comparison_key(
    subject: str,
    predicate: str,
    market: str | None,
    platform: str | None,
    objective: str | None,
) -> str:
    """Build the indexed subject/relation/scope key for candidate lookup."""

    return "\x1f".join(
        _comparison_value(value)
        for value in (subject, predicate, market, platform, objective)
    )


def _claim_comparison_text(claim: ClaimRecord) -> str:
    """Flatten a claim for lexical candidate scoring.

    Extraction models can swap a phrase between subject and predicate while
    preserving the meaning. Candidate scoring therefore uses all core fields
    together instead of requiring subject and predicate to match separately.
    """

    return " ".join(
        str(value or "")
        for value in (
            claim.subject, claim.predicate, claim.object,
            claim.market, claim.platform, claim.objective,
        )
    )


def _evidence_confidence(item: dict[str, Any], source_chunk: str) -> tuple[float, float]:
    """Return model confidence capped by deterministic source support.

    This is not a truth guarantee. It measures whether the model's fields are
    grounded in the exact quoted source and gives the review queue a meaningful
    signal when the model emits a plausible-looking paraphrase.
    """

    raw_confidence = item.get("confidence", 0.5)
    if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, (int, float)):
        raw_confidence = 0.0
    field_terms = _terms(
        f"{item.get('subject', '')} {item.get('predicate', '')} {item.get('object', '')}"
    )
    quote = str(item.get("quote") or "").strip()
    quote_terms = _terms(quote)
    coverage = len(field_terms & quote_terms) / len(field_terms) if field_terms else 0.0
    # An exact quote is strong evidence even when the model normalizes a
    # subject or predicate into wording that is not literally present. The
    # overlap score still lowers confidence for largely unsupported fields.
    support = 0.55 + 0.45 * coverage
    if not quote or quote not in source_chunk:
        support = 0.0
    elif len(quote) < 8:
        support *= 0.8
    return round(min(float(raw_confidence), support), 4), round(support, 4)


def _has_domain_signal(text: str, metadata: dict[str, Any]) -> bool:
    configured = os.environ.get("RAG_DOMAIN_KEYWORDS", "")
    keywords = tuple(
        item.strip() for item in configured.split(",") if item.strip()
    ) or DEFAULT_DOMAIN_KEYWORDS
    haystack = f"{metadata.get('filename', '')} {text}".casefold()
    return any(keyword.casefold() in haystack for keyword in keywords)


def _claim_quality_reason(item: dict[str, Any]) -> str | None:
    """Reject wrapper metadata and non-atomic model output before persistence."""

    subject = str(item.get("subject") or "").strip()
    predicate = str(item.get("predicate") or "").strip()
    object_ = str(item.get("object") or "").strip()
    quote = str(item.get("quote") or "").strip()
    if not subject or not predicate or not object_ or not quote:
        return "声明字段不完整"
    predicate_normalized = re.sub(r"[\s：:，,。；;]+", "", predicate).casefold()
    subject_normalized = re.sub(r"[\s：:，,。；;]+", "", subject).casefold()
    object_normalized = re.sub(r"[\s：:，,。；;]+", "", object_).casefold()
    if predicate and (
        METADATA_FIELD_PATTERN.match(predicate)
        or predicate_normalized in {"发布于", "发布在", "修订于", "更新时间为", "来源为"}
        or ("日期" in predicate_normalized and len(predicate_normalized) <= 12)
    ):
        return "文档元数据字段不作为知识声明"
    if subject and METADATA_FIELD_PATTERN.match(subject):
        return "文档元数据字段不作为知识声明"
    if subject in GENERIC_SUBJECTS or subject_normalized in {"本文档", "该文档", "原文"}:
        return "声明主体过于泛化"
    if METADATA_LINE_PATTERN.match(quote) and (subject in GENERIC_SUBJECTS or predicate):
        return "原文是文档元数据行"
    if re.fullmatch(r"(?:https?://|www\.)\S+", object_, re.IGNORECASE):
        return "原文链接不作为知识声明"
    if object_normalized in {"日期", "发布日期", "来源", "原文链接", "链接", "网址", "url"}:
        return "文档元数据字段不作为知识声明"
    referential_object = object_.startswith(("该", "此", "上述")) or (
        object_.startswith("其") and not object_.startswith(("其他", "其余", "其中"))
    )
    if object_ in GENERIC_OBJECTS or referential_object:
        return "声明对象依赖上下文，无法独立检索"
    if len(subject) > 200 or len(predicate) > 240 or len(object_) > 500:
        return "声明字段过长，疑似未拆分原文"
    if len(predicate) == 1 and len(object_) <= 2:
        return "声明关系过短，疑似片段或口号"
    return None


def _relation_candidate(new: ClaimRecord, old: ClaimRecord) -> bool:
    """Keep relation classification within comparable claims only."""

    # Same-version claims are independent facts from one source and should not
    # be compared. Different versions may still be compared for an explicit
    # supersession or conflict; duplicate relations are filtered separately
    # because version history is not a duplicate article.
    if new.doc_id == old.doc_id and new.version_id == old.version_id:
        return False
    if _claim_quality_reason({
        "subject": new.subject,
        "predicate": new.predicate,
        "object": new.object,
        "quote": new.quote,
    }) or _claim_quality_reason({
        "subject": old.subject,
        "predicate": old.predicate,
        "object": old.object,
        "quote": old.quote,
    }):
        return False
    # The extractor may put the same phrase in different slots (for example,
    # one result uses "媒介投放趋势" as the subject and another as the
    # predicate). Compare the flattened semantic key rather than rejecting
    # those claims because either individual slot has zero overlap.
    return _similarity(_claim_comparison_text(new), _claim_comparison_text(old)) >= 0.18


class MaintenanceStore:
    """Claim ledger and review queue sharing the document catalog database."""

    def __init__(self, db_path: str | Path | Database) -> None:
        self.database = db_path if isinstance(db_path, Database) else Database(db_path)
        self.db_path = self.database.location
        self._initialize_comparison_index()

    def _initialize_comparison_index(self) -> None:
        """Add and backfill the compact core key for existing databases."""

        with self._connect() as connection:
            if connection.dialect == "sqlite":
                columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(claims)")
                }
            else:
                columns = {
                    row["column_name"] for row in connection.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'claims'"
                    )
                }
            if "comparison_key" not in columns:
                connection.execute(
                    "ALTER TABLE claims ADD COLUMN comparison_key TEXT NOT NULL DEFAULT ''"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_claims_comparison_key "
                "ON claims(comparison_key, lifecycle_status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_claims_relation_scope "
                "ON claims(predicate, market, platform, objective, lifecycle_status)"
            )
            rows = connection.execute(
                "SELECT claim_id, subject, predicate, market, platform, objective "
                "FROM claims WHERE comparison_key = '' OR comparison_key IS NULL"
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE claims SET comparison_key = ? WHERE claim_id = ?",
                    (
                        _comparison_key(
                            row["subject"], row["predicate"], row["market"],
                            row["platform"], row["objective"],
                        ),
                        row["claim_id"],
                    ),
                )

    def _connect(self) -> DatabaseConnection:
        return self.database.connect()

    @staticmethod
    def _claim(row: Any) -> ClaimRecord:
        data = dict(row)
        try:
            data["scope"] = json.loads(data.pop("scope_json"))
        except (TypeError, ValueError):
            data["scope"] = {}
        return ClaimRecord(**data)

    @staticmethod
    def _review(row: Any) -> ReviewTask:
        return ReviewTask(**dict(row))

    def has_claims(self, version_id: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM claim_extractions WHERE version_id = ?", (version_id,)
            ).fetchone() is not None

    def has_only_placeholder_claims(self, version_id: str) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT notes FROM claims WHERE version_id = ?", (version_id,)
            ).fetchall()
        return bool(rows) and all(
            str(row["notes"] or "").startswith("系统占位审核项：") for row in rows
        )

    def invalidate_version_claims(self, version_id: str) -> int:
        """Retract claims produced for a document outside the configured domain."""

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT claim_id FROM claims WHERE version_id = ?", (version_id,)
            ).fetchall()
            claim_ids = [row["claim_id"] for row in rows]
            if not claim_ids:
                return 0
            placeholders = ", ".join("?" for _ in claim_ids)
            connection.execute(
                f"DELETE FROM review_tasks WHERE claim_id IN ({placeholders}) "
                f"OR other_claim_id IN ({placeholders})",
                [*claim_ids, *claim_ids],
            )
            connection.execute(
                f"DELETE FROM claim_relations WHERE source_claim_id IN ({placeholders}) "
                f"OR target_claim_id IN ({placeholders})",
                [*claim_ids, *claim_ids],
            )
            connection.execute(
                f"UPDATE claims SET lifecycle_status = 'retracted', "
                f"notes = ? WHERE claim_id IN ({placeholders})",
                ["系统判定：文章未表现出配置知识域相关性，原抽取声明已撤回。", *claim_ids],
            )
            return len(claim_ids)

    def mark_extracted(self, version_id: str, claim_count: int, extracted_at: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO claim_extractions(version_id, claim_count, extracted_at)
                   VALUES (?, ?, ?) ON CONFLICT(version_id) DO UPDATE SET
                     claim_count = excluded.claim_count, extracted_at = excluded.extracted_at""",
                (version_id, claim_count, extracted_at),
            )
            connection.execute(
                """UPDATE claims SET lifecycle_status = 'historical'
                   WHERE doc_id = (SELECT doc_id FROM document_versions WHERE version_id = ?)
                     AND version_id <> ? AND lifecycle_status = 'active'""",
                (version_id, version_id),
            )

    def list_claims(
        self,
        *,
        doc_id: str | None = None,
        lifecycle_status: str | None = None,
        verification_status: str | None = None,
        limit: int = 1000,
    ) -> list[ClaimRecord]:
        conditions: list[str] = []
        values: list[Any] = []
        if doc_id is not None:
            conditions.append("c.doc_id = ?")
            values.append(doc_id)
        if lifecycle_status is not None:
            if lifecycle_status not in LIFECYCLE_STATUSES:
                raise ValueError("invalid lifecycle status")
            conditions.append("c.lifecycle_status = ?")
            values.append(lifecycle_status)
        if verification_status is not None:
            if verification_status not in VERIFICATION_STATUSES:
                raise ValueError("invalid verification status")
            conditions.append("c.verification_status = ?")
            values.append(verification_status)
        elif lifecycle_status is None:
            # Retracted extraction output remains in the audit history but is
            # excluded from normal ledger and retrieval views.
            conditions.append("c.lifecycle_status <> 'retracted'")
        sql = """SELECT c.*, v.created_at AS document_created_at,
                        d.lifecycle AS document_lifecycle,
                        EXISTS(SELECT 1 FROM claim_extractions x WHERE x.version_id = c.version_id)
                            AS extraction_complete
                 FROM claims c JOIN document_versions v ON v.version_id = c.version_id
                 JOIN documents d ON d.doc_id = c.doc_id"""
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY c.extracted_at DESC, c.claim_id LIMIT ?"
        values.append(limit)
        with self._connect() as connection:
            rows = connection.execute(sql, values).fetchall()
        return [self._claim(row) for row in rows]

    def comparison_candidates(self, claim: ClaimRecord, *, limit: int = 500) -> list[ClaimRecord]:
        """Fetch only claims sharing the indexed core subject/relation/scope.

        The old implementation loaded every active claim and then performed a
        Python comparison. This query narrows the work before semantic scoring;
        the object, quote, dates, and provenance remain available for the final
        relation classifier.
        """

        core_key = claim.comparison_key or _comparison_key(
            claim.subject, claim.predicate, claim.market, claim.platform, claim.objective,
        )
        # Do not bind nullable values to ``? IS NULL``. PostgreSQL cannot
        # infer the type of a NULL parameter in that expression and raises
        # "could not determine data type of parameter $N". An omitted scope
        # means no restriction, while a present scope matches the same value
        # or an unscoped existing claim.
        scope_variants = ["c.predicate = ?"]
        scope_values: list[Any] = [claim.predicate]
        for column, value in (("market", claim.market), ("platform", claim.platform), ("objective", claim.objective)):
            if value is not None:
                scope_variants[0] += f" AND (c.{column} = ? OR c.{column} IS NULL)"
                scope_values.append(value)
        # Include claims whose extractor used a different subject/predicate
        # split but retained the same market/platform/objective. This is the
        # common shape of semantic duplicates and contradictions.
        if claim.market is not None and claim.platform is not None:
            scope_variants.append("c.market = ? AND c.platform = ?")
            scope_values.extend((claim.market, claim.platform))
        if claim.market is not None and claim.objective is not None:
            scope_variants.append("c.market = ? AND c.objective = ?")
            scope_values.extend((claim.market, claim.objective))
        if claim.platform is not None:
            scope_variants.append("c.platform = ?")
            scope_values.append(claim.platform)
        scope_sql = " OR ".join(f"({variant})" for variant in scope_variants)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT c.*, v.created_at AS document_created_at,
                          d.lifecycle AS document_lifecycle,
                          EXISTS(SELECT 1 FROM claim_extractions x WHERE x.version_id = c.version_id)
                              AS extraction_complete
                   FROM claims c
                   JOIN document_versions v ON v.version_id = c.version_id
                   JOIN documents d ON d.doc_id = c.doc_id
                   WHERE c.claim_id <> ?
                     AND c.lifecycle_status = 'active'
                     AND d.lifecycle <> 'deleted'
                     AND EXISTS(SELECT 1 FROM claim_extractions x WHERE x.version_id = c.version_id)
                     AND (
                       c.comparison_key = ?
                       OR ({scope_sql})
                     )
                   ORDER BY c.extracted_at DESC, c.claim_id
                   LIMIT ?""",
                (claim.claim_id, core_key, *scope_values, limit),
            ).fetchall()
        return [self._claim(row) for row in rows]

    def audit_claim_quality(self, catalog: LocalDocumentCatalog | None = None) -> dict[str, Any]:
        """Retract malformed historical claims and remove their review edges."""

        with self._connect() as connection:
            rows = connection.execute(
                """SELECT c.*, d.name AS document_name, v.content AS version_content
                   FROM claims c
                   JOIN documents d ON d.doc_id = c.doc_id
                   JOIN document_versions v ON v.version_id = c.version_id
                   WHERE c.lifecycle_status <> 'retracted'"""
            ).fetchall()
        invalid: list[tuple[str, str, str]] = []
        for row in rows:
            item = dict(row)
            if str(item.get("notes") or "").startswith("系统占位审核项："):
                continue
            reason = _claim_quality_reason(item)
            if reason is None and catalog is not None and not _has_domain_signal(
                str(item.get("version_content") or ""),
                {"filename": item.get("document_name") or ""},
            ):
                reason = "文章不属于当前知识域，原声明不进入知识库"
            if reason:
                invalid.append((item["claim_id"], item["doc_id"], reason))

        # Relations within one extracted version are never evidence of a
        # cross-document conflict. They are usually duplicate fragments from
        # the same paragraph and must not enter the human review queue.
        with self._connect() as connection:
            same_version_reviews = connection.execute(
                """DELETE FROM review_tasks
                   WHERE other_claim_id IS NOT NULL
                     AND EXISTS (
                         SELECT 1 FROM claims new_claim, claims old_claim
                         WHERE new_claim.claim_id = review_tasks.claim_id
                           AND old_claim.claim_id = review_tasks.other_claim_id
                           AND new_claim.doc_id = old_claim.doc_id
                           AND new_claim.version_id = old_claim.version_id
                     )"""
            ).rowcount
            same_version_relations = connection.execute(
                """DELETE FROM claim_relations
                   WHERE EXISTS (
                         SELECT 1 FROM claims source_claim, claims target_claim
                         WHERE source_claim.claim_id = claim_relations.source_claim_id
                           AND target_claim.claim_id = claim_relations.target_claim_id
                           AND source_claim.doc_id = target_claim.doc_id
                           AND source_claim.version_id = target_claim.version_id
                     )"""
            ).rowcount
            self_duplicate_reviews = connection.execute(
                """DELETE FROM review_tasks
                   WHERE proposed_relation = 'duplicate'
                     AND other_claim_id IS NOT NULL
                     AND EXISTS (
                         SELECT 1 FROM claims new_claim, claims old_claim
                         WHERE new_claim.claim_id = review_tasks.claim_id
                           AND old_claim.claim_id = review_tasks.other_claim_id
                           AND new_claim.doc_id = old_claim.doc_id
                     )"""
            ).rowcount
            self_duplicate_relations = connection.execute(
                """DELETE FROM claim_relations
                   WHERE relation_type = 'duplicate'
                     AND EXISTS (
                         SELECT 1 FROM claims source_claim, claims target_claim
                         WHERE source_claim.claim_id = claim_relations.source_claim_id
                           AND target_claim.claim_id = claim_relations.target_claim_id
                           AND source_claim.doc_id = target_claim.doc_id
                     )"""
            ).rowcount
            stale_relation_review_rows = connection.execute(
                """SELECT t.claim_id, c.doc_id
                   FROM review_tasks t JOIN claims c ON c.claim_id = t.claim_id
                   WHERE t.status = 'pending'
                     AND t.task_type = 'claim'
                     AND t.other_claim_id IS NULL
                     AND t.reason = '关系分类置信度不足，需要人工确认'
                     AND c.extraction_confidence >= ?""",
                (REVIEW_THRESHOLD,),
            ).fetchall()
            stale_relation_review_ids = [row["claim_id"] for row in stale_relation_review_rows]
            self_duplicate_doc_rows = connection.execute(
                """SELECT DISTINCT new_claim.doc_id AS doc_id
                   FROM claims new_claim JOIN claims old_claim
                     ON old_claim.doc_id = new_claim.doc_id
                   WHERE new_claim.claim_id IN (
                       SELECT claim_id FROM review_tasks
                       WHERE proposed_relation = 'duplicate' AND other_claim_id IS NOT NULL
                   )
                   OR EXISTS (
                       SELECT 1 FROM claim_relations r
                       WHERE r.relation_type = 'duplicate'
                         AND r.source_claim_id = new_claim.claim_id
                         AND EXISTS (
                             SELECT 1 FROM claims related_claim
                             WHERE related_claim.claim_id = r.target_claim_id
                               AND related_claim.doc_id = new_claim.doc_id
                         )
                   )"""
            ).fetchall()
            self_duplicate_doc_ids = {row["doc_id"] for row in self_duplicate_doc_rows}
            if stale_relation_review_ids:
                placeholders = ", ".join("?" for _ in stale_relation_review_ids)
                connection.execute(
                    f"DELETE FROM review_tasks WHERE task_id IN "
                    f"(SELECT task_id FROM review_tasks WHERE claim_id IN ({placeholders}) "
                    "AND status = 'pending' AND task_type = 'claim')",
                    stale_relation_review_ids,
                )

        if not invalid:
            return {
                "checked": len(rows),
                "retracted": 0,
                "documents": [],
                "reprocess_versions": [],
                "removed_same_version_reviews": same_version_reviews,
                "removed_same_version_relations": same_version_relations,
                "removed_stale_relation_reviews": len(stale_relation_review_ids),
                "removed_self_duplicate_reviews": self_duplicate_reviews,
                "removed_self_duplicate_relations": self_duplicate_relations,
                "review_documents": sorted(
                    {row["doc_id"] for row in stale_relation_review_rows} | self_duplicate_doc_ids
                ),
            }

        claim_ids = [item[0] for item in invalid]
        placeholders = ", ".join("?" for _ in claim_ids)
        with self._connect() as connection:
            connection.execute(
                f"DELETE FROM review_tasks WHERE claim_id IN ({placeholders}) "
                f"OR other_claim_id IN ({placeholders})",
                [*claim_ids, *claim_ids],
            )
            connection.execute(
                f"DELETE FROM claim_relations WHERE source_claim_id IN ({placeholders}) "
                f"OR target_claim_id IN ({placeholders})",
                [*claim_ids, *claim_ids],
            )
            for claim_id, _, reason in invalid:
                connection.execute(
                    """UPDATE claims SET lifecycle_status = 'retracted',
                       verification_status = 'unverified', notes = ?
                       WHERE claim_id = ?""",
                    (f"系统质量审计撤回：{reason}", claim_id),
                )

            # A version containing a retracted claim must be extracted again,
            # even if other claims from that version survived. Removing the
            # completion marker makes the next incremental scan call the model
            # instead of treating the old extraction as authoritative.
            affected_versions = sorted({
                row["version_id"]
                for row in connection.execute(
                    f"SELECT DISTINCT version_id FROM claims WHERE claim_id IN ({placeholders})",
                    claim_ids,
                ).fetchall()
            })
            if affected_versions:
                connection.execute(
                    f"DELETE FROM claim_extractions WHERE version_id IN ({', '.join('?' for _ in affected_versions)})",
                    affected_versions,
                )
        return {
            "checked": len(rows),
            "retracted": len(invalid),
            "documents": sorted({item[1] for item in invalid}),
            "reprocess_versions": affected_versions,
            "removed_same_version_reviews": same_version_reviews,
            "removed_same_version_relations": same_version_relations,
            "removed_stale_relation_reviews": len(stale_relation_review_ids),
            "removed_self_duplicate_reviews": self_duplicate_reviews,
            "removed_self_duplicate_relations": self_duplicate_relations,
            "review_documents": sorted(
                {row["doc_id"] for row in stale_relation_review_rows} | self_duplicate_doc_ids
            ),
        }

    def document_ids_for_claims(self, claim_ids: set[str]) -> set[str]:
        if not claim_ids:
            return set()
        placeholders = ", ".join("?" for _ in claim_ids)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT DISTINCT doc_id FROM claims WHERE claim_id IN ({placeholders})",
                tuple(claim_ids),
            ).fetchall()
        return {row["doc_id"] for row in rows}

    def pending_reviews(self, *, limit: int = 1000) -> list[ReviewTask]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM review_tasks WHERE status = 'pending' ORDER BY created_at, task_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._review(row) for row in rows]

    def get_review(self, task_id: str) -> ReviewTask:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM review_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"review task not found: {task_id}")
        return self._review(row)

    def enqueue_claim_review(self, claim_id: str, reason: str = "manual review requested") -> ReviewTask:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT extraction_confidence FROM claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"claim not found: {claim_id}")
        return self._create_review(
            task_type="claim", claim_id=claim_id, other_claim_id=None,
            proposed_relation=None, effective_at=None,
            confidence=float(row["extraction_confidence"]), reason=reason,
        )

    def pending_review_details(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT t.*, n.doc_id AS new_doc_id, n.version_id AS new_version_id,
                          n.source_chunk_id AS new_source_chunk_id,
                          n.subject AS new_subject, n.predicate AS new_predicate,
                          n.object AS new_object, n.quote AS new_quote, n.scope_json AS new_scope_json,
                          n.valid_from AS new_valid_from, n.valid_to AS new_valid_to,
                          n.published_at AS new_published_at, n.authority_level AS new_authority_level,
                          n.observed_at AS new_observed_at, n.market AS new_market,
                          n.platform AS new_platform, n.objective AS new_objective,
                          n.extraction_confidence AS new_extraction_confidence,
                          nd.name AS new_document_title, nv.content AS new_document_content,
                          o.doc_id AS old_doc_id, o.version_id AS old_version_id,
                          o.source_chunk_id AS old_source_chunk_id,
                          o.subject AS old_subject, o.predicate AS old_predicate, o.object AS old_object,
                          o.quote AS old_quote, o.scope_json AS old_scope_json,
                          o.valid_from AS old_valid_from, o.valid_to AS old_valid_to,
                          o.published_at AS old_published_at, o.authority_level AS old_authority_level,
                          o.observed_at AS old_observed_at, o.market AS old_market,
                          o.platform AS old_platform, o.objective AS old_objective,
                          o.extraction_confidence AS old_extraction_confidence,
                          od.name AS old_document_title, ov.content AS old_document_content
                   FROM review_tasks t JOIN claims n ON n.claim_id = t.claim_id
                   JOIN documents nd ON nd.doc_id = n.doc_id
                   JOIN document_versions nv ON nv.version_id = n.version_id
                   LEFT JOIN claims o ON o.claim_id = t.other_claim_id
                   LEFT JOIN documents od ON od.doc_id = o.doc_id
                   LEFT JOIN document_versions ov ON ov.version_id = o.version_id
                   WHERE t.status = 'pending' ORDER BY t.created_at, t.task_id LIMIT ?""",
                (limit,),
            ).fetchall()
        details: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for prefix in ("new", "old"):
                scope_key = f"{prefix}_scope_json"
                raw_scope = item.pop(scope_key, None)
                if raw_scope is not None:
                    try:
                        item[f"{prefix}_scope"] = json.loads(raw_scope)
                    except (TypeError, ValueError):
                        item[f"{prefix}_scope"] = {}
            details.append(item)
        return details

    def _insert_claim(
        self,
        *,
        doc_id: str,
        version_id: str,
        chunk_id: str,
        item: dict[str, Any],
        extracted_at: str,
    ) -> ClaimRecord:
        required = ("subject", "predicate", "object", "quote")
        if any(not isinstance(item.get(field), str) or not item[field].strip() for field in required):
            raise ClaimExtractionError("claim needs non-empty subject, predicate, object, and quote")
        if item["quote"] not in item.get("_source_chunk", ""):
            raise ClaimExtractionError("claim quote is not an exact excerpt from the source chunk")
        confidence = item.get("confidence", 0.5)
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            raise ClaimExtractionError("claim confidence must be between 0 and 1")
        scope = item.get("scope") or {}
        if not isinstance(scope, dict):
            raise ClaimExtractionError("claim scope must be a JSON object")
        scope_json = json.dumps(scope, ensure_ascii=False, sort_keys=True)
        valid_from = _normalize_date(item.get("valid_from"), "valid_from")
        valid_to = _normalize_date(item.get("valid_to"), "valid_to")
        if valid_from and valid_to and valid_from > valid_to:
            raise ClaimExtractionError("valid_from cannot be later than valid_to")
        identity = "\0".join((version_id, chunk_id, item["quote"], item["subject"].strip(),
                               item["predicate"].strip(), item["object"].strip()))
        claim_id = "claim_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        values = (
            claim_id, doc_id, version_id, chunk_id, item["quote"], item["subject"].strip(),
            item["predicate"].strip(), item["object"].strip(), scope_json,
            self._optional_text(item.get("market")), self._optional_text(item.get("platform")),
            self._optional_text(item.get("objective")),
            _comparison_key(
                item["subject"].strip(), item["predicate"].strip(),
                self._optional_text(item.get("market")),
                self._optional_text(item.get("platform")),
                self._optional_text(item.get("objective")),
            ),
            valid_from,
            valid_to,
            _normalize_date(item.get("published_at"), "published_at"),
            _normalize_date(item.get("observed_at"), "observed_at"),
            _normalize_date(item.get("_decay_anchor"), "decay_anchor"),
            str(item.get("_decay_anchor_source") or "unknown"),
            str(item.get("authority_level") or "unknown"), float(confidence), "active", "unverified",
            _normalize_date(item.get("review_at"), "review_at"), str(item.get("notes") or ""), extracted_at,
        )
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO claims
                (claim_id, doc_id, version_id, source_chunk_id, quote, subject, predicate, object,
                 scope_json, market, platform, objective, comparison_key, valid_from, valid_to, published_at,
                 observed_at, decay_anchor, decay_anchor_source, authority_level, extraction_confidence, lifecycle_status,
                 verification_status, review_at, notes, extracted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING""",
                values,
            )
            row = connection.execute(
                """SELECT c.*, v.created_at AS document_created_at FROM claims c
                   JOIN document_versions v ON v.version_id = c.version_id
                   WHERE c.version_id = ? AND c.source_chunk_id = ? AND c.quote = ?
                     AND c.subject = ? AND c.predicate = ? AND c.object = ?""",
                (version_id, chunk_id, item["quote"], item["subject"].strip(),
                 item["predicate"].strip(), item["object"].strip()),
            ).fetchone()
        assert row is not None
        return self._claim(row)

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ClaimExtractionError("optional scope values must be text or null")
        return value.strip()

    def _create_review(
        self,
        *,
        task_type: str,
        claim_id: str,
        other_claim_id: str | None,
        proposed_relation: str | None,
        effective_at: str | None,
        confidence: float,
        reason: str,
    ) -> ReviewTask:
        task_id = "review_" + uuid.uuid4().hex
        created_at = utc_now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO review_tasks
                (task_id, task_type, claim_id, other_claim_id, proposed_relation, effective_at,
                 confidence, reason, status, resolution, created_at, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, NULL)
                ON CONFLICT DO NOTHING""",
                (task_id, task_type, claim_id, other_claim_id, proposed_relation, effective_at,
                 confidence, reason, created_at),
            )
            if task_type == "relation":
                row = connection.execute(
                    """SELECT * FROM review_tasks WHERE task_type = 'relation' AND status = 'pending'
                       AND claim_id = ? AND other_claim_id = ? AND proposed_relation = ?""",
                    (claim_id, other_claim_id, proposed_relation),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM review_tasks WHERE task_type = 'claim' AND status = 'pending' AND claim_id = ?",
                    (claim_id,),
                ).fetchone()
        assert row is not None
        return self._review(row)

    def add_relation(
        self,
        source_claim_id: str,
        target_claim_id: str,
        relation: str,
        confidence: float,
        reason: str,
    ) -> None:
        if relation not in RELATIONS - {"none"}:
            raise ValueError("invalid relation")
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO claim_relations
                (relation_id, source_claim_id, target_claim_id, relation_type, confidence, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING""",
                ("rel_" + uuid.uuid4().hex, source_claim_id, target_claim_id, relation,
                 confidence, reason, utc_now()),
            )

    def relations_for(self, claim_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT r.*, c.subject AS related_subject, c.predicate AS related_predicate,
                          c.object AS related_object, c.quote AS related_quote,
                          c.doc_id AS related_doc_id, c.version_id AS related_version_id,
                          d.name AS related_document_title, v.content AS related_document_content
                   FROM claim_relations r JOIN claims c
                     ON c.claim_id = CASE WHEN r.source_claim_id = ? THEN r.target_claim_id ELSE r.source_claim_id END
                   JOIN documents d ON d.doc_id = c.doc_id
                   JOIN document_versions v ON v.version_id = c.version_id
                   WHERE r.source_claim_id = ? OR r.target_claim_id = ?""",
                (claim_id, claim_id, claim_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_review_claim_ids(self) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT claim_id, other_claim_id FROM review_tasks WHERE status = 'pending'"
            ).fetchall()
        ids: set[str] = set()
        for row in rows:
            ids.add(row["claim_id"])
            if row["other_claim_id"]:
                ids.add(row["other_claim_id"])
        return ids

    def conflict_claim_ids(self) -> set[str]:
        with self._connect() as connection:
            relation_rows = connection.execute(
                """SELECT r.source_claim_id, r.target_claim_id FROM claim_relations r
                   JOIN claims s ON s.claim_id = r.source_claim_id
                   JOIN claims t ON t.claim_id = r.target_claim_id
                   JOIN claim_extractions sx ON sx.version_id = s.version_id
                   JOIN claim_extractions tx ON tx.version_id = t.version_id
                   WHERE r.relation_type = 'contradicts'"""
            ).fetchall()
            task_rows = connection.execute(
                """SELECT r.claim_id, r.other_claim_id FROM review_tasks r
                   JOIN claims s ON s.claim_id = r.claim_id
                   JOIN claims t ON t.claim_id = r.other_claim_id
                   JOIN claim_extractions sx ON sx.version_id = s.version_id
                   JOIN claim_extractions tx ON tx.version_id = t.version_id
                   WHERE r.status = 'pending' AND r.proposed_relation = 'contradicts'"""
            ).fetchall()
        ids: set[str] = set()
        for row in (*relation_rows, *task_rows):
            keys = set(row.keys())
            ids.add(row["source_claim_id"] if "source_claim_id" in keys else row["claim_id"])
            ids.add(row["target_claim_id"] if "target_claim_id" in keys else row["other_claim_id"])
        return ids

    def decide_review(self, task_id: str, decision: str) -> ReviewTask:
        now = utc_now()
        with self._connect() as connection:
            task = connection.execute(
                "SELECT * FROM review_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise KeyError(f"review task not found: {task_id}")
            if task["status"] != "pending":
                raise ValueError("review task has already been resolved")
            if task["task_type"] == "claim":
                if decision not in {"verify", "reject", "dismiss"}:
                    raise ValueError("claim review decision must be verify, reject, or dismiss")
                if decision == "verify":
                    connection.execute(
                        "UPDATE claims SET verification_status = 'verified' WHERE claim_id = ?",
                        (task["claim_id"],),
                    )
                elif decision == "reject":
                    connection.execute(
                        "UPDATE claims SET lifecycle_status = 'retracted' WHERE claim_id = ?",
                        (task["claim_id"],),
                    )
            else:
                if decision not in {"confirm", "dismiss"}:
                    raise ValueError("relation review decision must be confirm or dismiss")
                if decision == "confirm":
                    relation = task["proposed_relation"]
                    connection.execute(
                        """INSERT INTO claim_relations
                        (relation_id, source_claim_id, target_claim_id, relation_type, confidence, reason, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT DO NOTHING""",
                        ("rel_" + uuid.uuid4().hex, task["claim_id"], task["other_claim_id"], relation,
                         task["confidence"], task["reason"], now),
                    )
                    if relation == "contradicts":
                        connection.execute(
                            "UPDATE claims SET verification_status = 'contested' WHERE claim_id IN (?, ?)",
                            (task["claim_id"], task["other_claim_id"]),
                        )
                    elif relation == "supersedes":
                        connection.execute(
                            "UPDATE claims SET lifecycle_status = 'superseded' WHERE claim_id = ?",
                            (task["other_claim_id"],),
                        )
                        connection.execute(
                            "UPDATE claims SET verification_status = 'verified' WHERE claim_id = ?",
                            (task["claim_id"],),
                        )
                        effective_at = task["effective_at"]
                        if effective_at:
                            old_end = (date.fromisoformat(effective_at) - timedelta(days=1)).isoformat()
                            connection.execute(
                                """UPDATE claims SET valid_to = CASE
                                   WHEN valid_to IS NULL OR valid_to > ? THEN ? ELSE valid_to END
                                   WHERE claim_id = ?""",
                                (old_end, old_end, task["other_claim_id"]),
                            )
                            connection.execute(
                                "UPDATE claims SET valid_from = COALESCE(valid_from, ?) WHERE claim_id = ?",
                                (effective_at, task["claim_id"]),
                            )
                else:
                    # A provisional edge is kept while pending so the
                    # semantic diff can show evidence. Dismissing it must
                    # remove the edge and its derived label as well.
                    connection.execute(
                        "DELETE FROM claim_relations WHERE source_claim_id = ? AND target_claim_id = ? AND relation_type = ?",
                        (task["claim_id"], task["other_claim_id"], task["proposed_relation"]),
                    )
            status = "dismissed" if decision == "dismiss" else "confirmed"
            connection.execute(
                "UPDATE review_tasks SET status = ?, resolution = ?, resolved_at = ? WHERE task_id = ?",
                (status, decision, now, task_id),
            )
            row = connection.execute("SELECT * FROM review_tasks WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return self._review(row)

    def expire_claims(self, as_of: date | None = None) -> int:
        threshold = (as_of or date.today()).isoformat()
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE claims SET lifecycle_status = 'historical'
                   WHERE lifecycle_status = 'active' AND valid_to IS NOT NULL AND valid_to < ?""",
                (threshold,),
            )
            return cursor.rowcount

    def rank_claims(
        self,
        query: str,
        *,
        intent: str = "current",
        as_of: date | None = None,
        market: str | None = None,
        platform: str | None = None,
        objective: str | None = None,
        half_life_days: int = 365,
        limit: int = 10,
    ) -> list[RankedClaim]:
        if intent not in {"current", "historical", "compare", "conflict"}:
            raise ValueError("intent must be current, historical, compare, or conflict")
        if intent == "historical" and as_of is None:
            raise ValueError("historical queries require --as-of YYYY-MM-DD")
        if half_life_days < 1:
            raise ValueError("half_life_days must be positive")
        if limit < 1:
            raise ValueError("limit must be positive")
        query_terms = _terms(query)
        if not query_terms:
            return []
        target_date = (as_of or date.today()).isoformat()
        if intent == "current":
            statuses = {"active"}
        elif intent == "historical":
            statuses = {"active", "historical", "superseded"}
        else:
            statuses = {"active", "historical", "superseded"}
        candidates = self.list_claims(limit=100000)
        pending = self.pending_review_claim_ids()
        conflict_ids = self.conflict_claim_ids() if intent == "conflict" else set()
        ranked: list[RankedClaim] = []
        for claim in candidates:
            if claim.document_lifecycle == "deleted":
                continue
            if claim.notes.startswith("系统占位审核项："):
                continue
            if not claim.extraction_complete:
                continue
            if claim.lifecycle_status not in statuses:
                continue
            if intent in {"current", "historical", "conflict"}:
                if claim.valid_from and claim.valid_from > target_date:
                    continue
                if claim.valid_to and claim.valid_to < target_date:
                    continue
            if intent == "current" and claim.lifecycle_status != "active":
                continue
            if intent == "conflict" and claim.claim_id not in conflict_ids:
                continue
            scope_penalty = self._scope_penalty(claim, market, platform, objective)
            if scope_penalty is None:
                continue
            claim_terms = _terms(
                " ".join((claim.subject, claim.predicate, claim.object, claim.quote,
                          claim.market or "", claim.platform or "", claim.objective or ""))
            )
            overlap = len(query_terms & claim_terms)
            if overlap == 0:
                continue
            coverage = overlap / len(query_terms)
            jaccard = overlap / len(query_terms | claim_terms)
            relevance = min(1.0, 0.75 * coverage + 0.25 * min(1.0, jaccard * 4))
            if claim.verification_status == "unverified":
                relevance *= 0.82
            elif claim.verification_status == "contested":
                relevance *= 0.92
            source_date = claim.decay_anchor
            decay = 1.0
            if source_date:
                try:
                    age_days = max(0, (date.fromisoformat(target_date) - date.fromisoformat(source_date[:10])).days)
                    decay = 0.5 ** (age_days / half_life_days)
                except ValueError:
                    decay = 1.0
            authority = {
                "official": 1.0,
                "primary": 0.97,
                "research": 0.93,
                "media": 0.82,
                "expert": 0.78,
                "opinion": 0.62,
                "unknown": 0.72,
            }.get(claim.authority_level.casefold(), 0.72)
            final_score = relevance * (0.5 + 0.5 * decay) * authority * scope_penalty
            ranked.append(RankedClaim(
                claim, relevance, decay, authority, final_score, claim.claim_id in pending
            ))
        ranked.sort(key=lambda item: (-item.final_score, item.claim.claim_id))
        return ranked[:limit]

    @staticmethod
    def _scope_penalty(
        claim: ClaimRecord,
        market: str | None,
        platform: str | None,
        objective: str | None,
    ) -> float | None:
        penalty = 1.0
        for expected, actual in ((market, claim.market), (platform, claim.platform), (objective, claim.objective)):
            if expected is None:
                continue
            if actual is not None and actual.casefold() != expected.casefold():
                return None
            if actual is None:
                penalty *= 0.85
        return penalty


class MaintenancePipeline:
    def __init__(self, catalog: LocalDocumentCatalog, store: MaintenanceStore, agent: ClaimAgent) -> None:
        self.catalog = catalog
        self.store = store
        self.agent = agent

    def extract_document(self, doc_id: str, *, skip_relations: bool = False) -> dict[str, Any]:
        version_id = self.catalog.current_version_id(doc_id)
        record = self.catalog.get(doc_id)
        text = self.catalog.read_version(version_id)
        extracted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        document_metadata = dict(record.metadata)
        document_metadata.setdefault("doc_id", record.doc_id)
        document_metadata.setdefault("filename", record.name)
        domain_relevant = _has_domain_signal(text, document_metadata)
        if self.store.has_claims(version_id) and (
            domain_relevant
            or self.store.has_only_placeholder_claims(version_id)
            or document_metadata.get("maintenance_manual_label_version") == record.version
        ):
            return {
                "doc_id": doc_id,
                "version_id": version_id,
                "created": 0,
                "skipped": True,
                "reason": "claims already extracted for this document version",
                "claim_ids": [],
                "pending_reviews": 0,
            }
        if not domain_relevant:
            self.store.invalidate_version_claims(version_id)
        filename_anchor = _filename_date(record.name)
        if filename_anchor:
            document_metadata.setdefault("filename_date_candidate", filename_anchor)
        mtime_anchor = datetime.fromtimestamp(
            record.mtime_ns / 1_000_000_000, timezone.utc
        ).date().isoformat()
        new_claims: list[ClaimRecord] = []
        chunks = chunk_document(text) if domain_relevant else []
        for chunk_id, chunk in chunks:
            raw_claims = self.agent.extract_claims(chunk, document_metadata)
            for raw in raw_claims:
                if not isinstance(raw, dict):
                    continue
                if _claim_quality_reason(raw):
                    continue
                confidence, evidence_support = _evidence_confidence(raw, chunk)
                if raw.get("observed_at"):
                    decay_anchor, decay_anchor_source = raw["observed_at"], "observed_at"
                elif raw.get("published_at"):
                    decay_anchor, decay_anchor_source = raw["published_at"], "published_at"
                elif filename_anchor:
                    decay_anchor, decay_anchor_source = filename_anchor, "filename_date"
                else:
                    decay_anchor, decay_anchor_source = mtime_anchor, "file_mtime"
                item = {
                    **raw,
                    "confidence": confidence,
                    "notes": (
                        f"{str(raw.get('notes') or '').strip()}；"
                        f"证据校验支持度={evidence_support:.2f}，引用与原文精确匹配"
                    ).lstrip("；"),
                    "_source_chunk": chunk,
                    "_decay_anchor": decay_anchor,
                    "_decay_anchor_source": decay_anchor_source,
                }
                new_claims.append(self.store._insert_claim(
                    doc_id=doc_id,
                    version_id=version_id,
                    chunk_id=chunk_id,
                    item=item,
                    extracted_at=extracted_at,
                ))

        fallback_claim_id: str | None = None
        if not new_claims:
            # 没有抽取出声明不能等同于“正常”。生成一条不可检索的审核占位项，
            # 让人工确认文章是否应该保留、删除或标记为其他状态。
            fallback_chunks = chunk_document(text)
            fallback_chunk_id, fallback_chunk = (
                fallback_chunks[0] if fallback_chunks else ("chunk_0001", "（空文档）")
            )
            fallback_claim = self.store._insert_claim(
                doc_id=doc_id,
                version_id=version_id,
                chunk_id=fallback_chunk_id,
                item={
                    "subject": "文档内容",
                    "predicate": "可维护性",
                    "object": "未能抽取可信声明",
                    "quote": fallback_chunk,
                    "_source_chunk": fallback_chunk,
                    "confidence": 0.0,
                    "authority_level": "unknown",
                    "notes": "系统占位审核项：原文未抽取出可验证声明，不参与知识检索。",
                },
                extracted_at=extracted_at,
            )
            new_claims.append(fallback_claim)
            fallback_claim_id = fallback_claim.claim_id

        pairs: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for claim in new_claims:
            if claim.notes.startswith("系统占位审核项："):
                continue
            scored: list[tuple[float, ClaimRecord]] = []
            new_text = _claim_comparison_text(claim)
            # Do not let an unresolved *new* article become a comparison
            # baseline for the next article. The older side of that review is
            # still an approved baseline and must remain comparable.
            pending_claim_ids = (
                {task.claim_id for task in self.store.pending_reviews(limit=100000)}
                if not skip_relations else set()
            )
            existing = [
                old for old in self.store.comparison_candidates(claim)
                if old.claim_id not in pending_claim_ids
            ]
            for old in existing:
                if old.claim_id == claim.claim_id:
                    continue
                pair_key = tuple(sorted((claim.claim_id, old.claim_id)))
                if pair_key in seen_pairs:
                    continue
                old_text = _claim_comparison_text(old)
                if not _relation_candidate(claim, old):
                    continue
                score = _similarity(new_text, old_text)
                if score >= 0.12:
                    scored.append((score, old))
            for score, old in sorted(scored, key=lambda row: (-row[0], row[1].claim_id))[:5]:
                seen_pairs.add(tuple(sorted((claim.claim_id, old.claim_id))))
                pairs.append({
                    "pair_id": f"pair_{len(pairs) + 1}",
                    "candidate_score": round(score, 4),
                    "new": self._claim_payload(claim),
                    "existing": self._claim_payload(old),
                })

        pending_count, uncertain_claims = self._classify_pairs(pairs)

        for claim in new_claims:
            review_reason = uncertain_claims.get(claim.claim_id)
            if claim.claim_id == fallback_claim_id:
                review_reason = "原文未能抽取可信声明，需人工确认文章是否保留"
            if claim.extraction_confidence < REVIEW_THRESHOLD:
                review_reason = review_reason or "extraction confidence is below the review threshold"
            if review_reason:
                self.store._create_review(
                    task_type="claim", claim_id=claim.claim_id, other_claim_id=None,
                    proposed_relation=None, effective_at=None,
                    confidence=claim.extraction_confidence,
                    reason=review_reason,
                )
                pending_count += 1
        self.store.mark_extracted(version_id, len(new_claims), extracted_at)
        return {
            "doc_id": doc_id,
            "version_id": version_id,
            "created": len(new_claims),
            "skipped": False,
            "claim_ids": [claim.claim_id for claim in new_claims],
            "fallback_review": fallback_claim_id is not None,
            "candidate_pairs": len(pairs),
            "pending_reviews": pending_count,
        }

    def reconcile_document_relations(self, doc_id: str) -> dict[str, int]:
        """Recheck relations after a full scan has inserted all current claims."""

        new_claims = [claim for claim in self.store.list_claims(doc_id=doc_id, limit=100000)
                      if claim.lifecycle_status == "active"
                      and claim.document_lifecycle != "deleted"
                      and not claim.notes.startswith("系统占位审核项：")]
        pairs: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for claim in new_claims:
            scored: list[tuple[float, ClaimRecord]] = []
            new_text = _claim_comparison_text(claim)
            existing = self.store.comparison_candidates(claim)
            for old in existing:
                if old.claim_id == claim.claim_id:
                    continue
                if claim.claim_id > old.claim_id:
                    continue
                pair_key = tuple(sorted((claim.claim_id, old.claim_id)))
                if pair_key in seen_pairs:
                    continue
                old_text = _claim_comparison_text(old)
                if not _relation_candidate(claim, old):
                    continue
                score = _similarity(new_text, old_text)
                if score >= 0.12:
                    scored.append((score, old))
            for score, old in sorted(scored, key=lambda row: (-row[0], row[1].claim_id))[:5]:
                seen_pairs.add(tuple(sorted((claim.claim_id, old.claim_id))))
                pairs.append({
                    "pair_id": f"pair_{len(pairs) + 1}",
                    "candidate_score": round(score, 4),
                    "new": self._claim_payload(claim),
                    "existing": self._claim_payload(old),
                })
        pending, uncertain = self._classify_pairs(pairs)
        for claim_id, reason in uncertain.items():
            claim = next((item for item in new_claims if item.claim_id == claim_id), None)
            if claim is not None:
                self.store.enqueue_claim_review(claim.claim_id, reason)
                pending += 1
        return {"candidate_pairs": len(pairs), "pending_reviews": pending}

    def _classify_pairs(self, pairs: list[dict[str, Any]]) -> tuple[int, dict[str, str]]:
        pending_count = 0
        uncertain_claims: dict[str, str] = {}
        if not pairs:
            return pending_count, uncertain_claims
        results: list[dict[str, Any]] = []
        for start in range(0, len(pairs), 20):
            results.extend(self.agent.classify_relations(pairs[start:start + 20]))
        pair_by_id = {pair["pair_id"]: pair for pair in pairs}
        classified_pair_ids: set[str] = set()
        for result in results:
            pair = pair_by_id.get(result.get("pair_id"))
            relation = result.get("relation")
            confidence = result.get("confidence", 0)
            if pair is None:
                continue
            new_id = pair["new"]["claim_id"]
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
                uncertain_claims[new_id] = "关系分类置信度无效，需要人工确认"
                continue
            if relation not in RELATIONS:
                uncertain_claims[new_id] = "关系分类没有得到确定结论"
                continue
            new_payload = pair["new"]
            old_payload = pair["existing"]
            scope_conflict = any(
                left and right and str(left).casefold() != str(right).casefold()
                for left, right in (
                    (new_payload.get("market"), old_payload.get("market")),
                    (new_payload.get("platform"), old_payload.get("platform")),
                    (new_payload.get("objective"), old_payload.get("objective")),
                )
            )
            object_similarity = _similarity(
                str(new_payload.get("object") or ""),
                str(old_payload.get("object") or ""),
            )
            if relation in {"contradicts", "supersedes"} and scope_conflict:
                relation = "none"
            elif relation == "contradicts" and object_similarity >= 0.8:
                relation = "duplicate"
            elif relation == "duplicate" and object_similarity < 0.35:
                uncertain_claims[new_id] = "重复关系缺少对象一致性证据，需要人工确认"
                continue
            classified_pair_ids.add(pair["pair_id"])
            if relation == "none":
                continue
            reason = str(result.get("reason") or "")
            old_id = pair["existing"]["claim_id"]
            effective_at = _normalize_date(result.get("effective_at"), "effective_at")
            explicit = result.get("explicit_supersession") is True
            if relation == "supersedes" and explicit and confidence >= 0.9 and effective_at:
                self.store.add_relation(new_id, old_id, relation, float(confidence), reason)
                with self.store._connect() as connection:
                    old_end = (date.fromisoformat(effective_at) - timedelta(days=1)).isoformat()
                    connection.execute(
                        """UPDATE claims SET lifecycle_status = 'superseded',
                           valid_to = CASE WHEN valid_to IS NULL OR valid_to > ? THEN ? ELSE valid_to END
                           WHERE claim_id = ?""",
                        (old_end, old_end, old_id),
                    )
                    connection.execute(
                        "UPDATE claims SET valid_from = COALESCE(valid_from, ?), verification_status = 'verified' WHERE claim_id = ?",
                        (effective_at, new_id),
                    )
            elif relation in {"contradicts", "supersedes"}:
                self.store._create_review(
                    task_type="relation", claim_id=new_id, other_claim_id=old_id,
                    proposed_relation=relation, effective_at=effective_at,
                    confidence=float(confidence), reason=reason or "关系需要人工确认",
                )
                pending_count += 1
            elif relation in {"duplicate", "supports", "qualifies"} and confidence >= AUTO_RELATION_THRESHOLD:
                same_document = new_payload.get("doc_id") == old_payload.get("doc_id")
                if relation == "duplicate" and same_document:
                    # A repeated claim across versions is version history, not
                    # a duplicate article. The old version is already marked
                    # historical by mark_extracted().
                    classified_pair_ids.add(pair["pair_id"])
                    continue
                self.store.add_relation(new_id, old_id, relation, float(confidence), reason)
                # Keep duplicate evidence visible while requiring a human
                # decision before the document is treated as normal.
                if relation == "duplicate":
                    self.store._create_review(
                        task_type="relation", claim_id=new_id, other_claim_id=old_id,
                        proposed_relation=relation, effective_at=effective_at,
                        confidence=float(confidence), reason=reason or "重复关系需要人工确认",
                    )
                    pending_count += 1
            else:
                uncertain_claims[new_id] = "关系分类置信度不足，需要人工确认"
        for pair in pairs:
            if pair["pair_id"] not in classified_pair_ids:
                uncertain_claims.setdefault(pair["new"]["claim_id"], "关系分类没有返回有效结果，需要人工确认")
        return pending_count, uncertain_claims

    @staticmethod
    def _claim_payload(claim: ClaimRecord) -> dict[str, Any]:
        return {
            "claim_id": claim.claim_id,
            "doc_id": claim.doc_id,
            "version_id": claim.version_id,
            "subject": claim.subject,
            "predicate": claim.predicate,
            "object": claim.object,
            "scope": claim.scope,
            "market": claim.market,
            "platform": claim.platform,
            "objective": claim.objective,
            "valid_from": claim.valid_from,
            "valid_to": claim.valid_to,
            "published_at": claim.published_at,
            "observed_at": claim.observed_at,
            "decay_anchor": claim.decay_anchor,
            "decay_anchor_source": claim.decay_anchor_source,
            "authority_level": claim.authority_level,
            "quote": claim.quote,
        }


def claim_json(claim: ClaimRecord) -> str:
    return json.dumps(asdict(claim), ensure_ascii=False, indent=2)


def review_json(task: ReviewTask) -> str:
    return json.dumps(asdict(task), ensure_ascii=False, indent=2)


def ranked_claim_json(item: RankedClaim, store: MaintenanceStore) -> dict[str, Any]:
    return {
        "claim": asdict(item.claim),
        "score": round(item.final_score, 6),
        "relevance": round(item.relevance, 6),
        "time_decay": round(item.decay, 6),
        "authority_weight": item.authority_weight,
        "pending_review": item.pending_review,
        "relations": store.relations_for(item.claim.claim_id),
    }
