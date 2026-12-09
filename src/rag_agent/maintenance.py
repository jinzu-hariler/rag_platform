from __future__ import annotations

import json
import hashlib
import math
import os
import re
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .catalog import ConcurrentModificationError, LocalDocumentCatalog, utc_now
from .database import Database, DatabaseConnection
from .document_match import document_body, normalized_body
from .knowledge_health import needs_health_scan, recall_body_reviews


RELATIONS = {"supports", "contradicts", "supersedes", "qualifies", "duplicate", "none"}
LIFECYCLE_STATUSES = {"active", "historical", "superseded", "retracted"}
VERIFICATION_STATUSES = {"verified", "unverified", "contested"}
AUTO_RELATION_THRESHOLD = 0.82
REVIEW_THRESHOLD = 0.65
CONFLICT_REVIEW_REASON = "检测到冲突，缺少足够信息确定哪一项正确"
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

    def review_knowledge_article(self, text: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ClaimRecord:
    claim_id: str
    doc_id: str
    version_id: str
    source_chunk_id: str
    source_section: str
    claim_type: str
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


def _fixed_format_article_metadata(text: str, filename: str, relative_path: str) -> dict[str, Any]:
    """Read stable wrapper fields from the local knowledge Markdown format."""

    text = document_body(text)

    def section(name: str) -> str:
        match = re.search(
            rf"(?ms)^##\s*{re.escape(name)}\s*\n(.*?)(?=^##\s+|\Z)", text,
        )
        return match.group(1).strip() if match else ""

    def bold_field(name: str) -> str | None:
        match = re.search(rf"(?m)^\*\*{re.escape(name)}\*\*\s*[：:]\s*(.+?)\s*$", text)
        return match.group(1).strip() if match else None

    title_match = re.search(r"(?m)^#\s+(.+?)\s*$", text)
    title = title_match.group(1).strip() if title_match else Path(filename).stem
    category = Path(filename).stem.split("_", 1)[0] if "_" in Path(filename).stem else None
    published = bold_field("发布日期") or section("发布日期")
    published_at = None
    if published:
        iso_match = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", published)
        short_match = re.search(r"\b(\d{2})-(\d{1,2})-(\d{1,2})\b", published)
        chinese_match = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", published)
        try:
            if iso_match:
                published_at = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))).isoformat()
            elif chinese_match:
                published_at = date(*(int(value) for value in chinese_match.groups())).isoformat()
            elif short_match:
                short_year = int(short_match.group(1))
                year = 2000 + short_year if short_year < 70 else 1900 + short_year
                published_at = date(year, int(short_match.group(2)), int(short_match.group(3))).isoformat()
        except ValueError:
            published_at = None

    metadata = {
        "knowledge_title": title,
        "knowledge_category": category,
        "knowledge_source": bold_field("来源") or section("来源"),
        "knowledge_published_at": published_at,
        "knowledge_source_url": bold_field("原文链接") or section("原文链接"),
        "knowledge_summary": section("核心摘要"),
        "knowledge_relative_path": relative_path,
    }
    return {key: value for key, value in metadata.items() if value not in (None, "")}


def _knowledge_fast_match_fields(
    text: str, metadata: dict[str, Any], claims: list[ClaimRecord] | list[dict[str, Any]],
) -> dict[str, str]:
    match = re.search(r"(?ms)^##[ \t]*关键要点[ \t]*\n(.*?)(?=^##[ \t]+|\Z)", text)
    claim_terms = []
    for claim in claims:
        if isinstance(claim, dict):
            values = (claim.get("subject"), claim.get("predicate"), claim.get("object"))
        else:
            values = (claim.subject, claim.predicate, claim.object)
        claim_terms.extend(str(value) for value in values if value)
    return {
        "title": str(metadata.get("knowledge_title") or ""),
        "summary": str(metadata.get("knowledge_summary") or ""),
        "key_points": match.group(1) if match else "",
        "claim_terms": " ".join(claim_terms),
    }


def _knowledge_core_units(text: str) -> list[dict[str, str]]:
    """Split the fixed knowledge article into independently checkable units.

    Key-point bullets are the primary units because they are authored as the
    article's explicit facts. Summary sentences are added when they contain
    information not already represented by a key point. Industry observation
    is intentionally excluded from the coverage denominator because it is
    analysis rather than source fact.
    """

    section_matches = list(re.finditer(
        r"(?ms)^##[ \t]*(核心摘要|关键要点|行业观察)[ \t]*$\n(.*?)(?=^##[ \t]+|\Z)",
        text,
    ))
    sections = {match.group(1): match.group(2).strip() for match in section_matches}

    def clean(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip(" \t-*•")

    def split_sentences(value: str) -> list[str]:
        return [clean(part) for part in re.split(r"(?<=[。！？；!?;])\s*|\n+", value) if clean(part)]

    def bullets(value: str) -> list[str]:
        rows: list[str] = []
        current = ""
        for line in value.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            is_start = bool(re.match(r"^(?:[-*+•]|\d+[.)、]|[一二三四五六七八九十]+[、.)])\s*", stripped))
            if is_start:
                if current:
                    rows.append(clean(current))
                current = re.sub(
                    r"^(?:[-*+•]|\d+[.)、]|[一二三四五六七八九十]+[、.)])\s*", "", stripped,
                )
            elif current:
                current += " " + stripped
            else:
                rows.append(stripped)
        if current:
            rows.append(current)
        return [clean(row) for row in rows if clean(row)]

    candidates: list[tuple[str, str]] = []
    for sentence in split_sentences(sections.get("核心摘要", "")):
        candidates.append(("核心摘要", sentence))
    key_points = bullets(sections.get("关键要点", ""))
    if not key_points:
        key_points = split_sentences(sections.get("关键要点", ""))
    candidates.extend(("关键要点", point) for point in key_points)

    units: list[dict[str, str]] = []
    for section, value in candidates:
        if len(value) < 8:
            continue
        # A summary often repeats the following bullets verbatim. Keep the
        # bullet as the canonical unit and only retain genuinely new summary
        # facts. Lexical overlap is intentionally conservative here.
        if section == "核心摘要" and any(_similarity(value, other["text"]) >= 0.62 for other in units):
            continue
        units.append({
            "source_unit_id": f"unit_{len(units) + 1:04d}",
            "source_section": section,
            "text": value,
        })
    return units


def _source_unit_coverage(units: list[dict[str, str]], claims: list[Any]) -> set[str]:
    covered: set[str] = set()
    for unit in units:
        unit_id = unit["source_unit_id"]
        unit_text = unit["text"]
        for claim in claims:
            if isinstance(claim, dict):
                quote = str(claim.get("quote") or "")
                source_unit_id = str(claim.get("source_unit_id") or "")
            else:
                quote = str(claim.quote or "")
                scope = claim.scope if isinstance(getattr(claim, "scope", None), dict) else {}
                source_unit_id = str(scope.get("source_unit_id") or "")
            if not source_unit_id and isinstance(claim, dict):
                scope = claim.get("scope")
                if isinstance(scope, dict):
                    source_unit_id = str(scope.get("source_unit_id") or "")
            if source_unit_id == unit_id or unit_text in quote or quote in unit_text:
                covered.add(unit_id)
                break
            if _similarity(unit_text, quote) >= 0.52:
                covered.add(unit_id)
                break
    return covered


def _fallback_source_unit_claim(
    unit: dict[str, str], metadata: dict[str, Any], filename: str,
) -> dict[str, Any]:
    """Keep a missed source unit searchable without inventing a conclusion."""

    text = unit["text"]
    title = str(metadata.get("knowledge_title") or Path(filename).stem)
    # Use the first concrete clause as a stable subject. The full unit remains
    # in object and quote, so no source detail is discarded when this fallback
    # is later reviewed or compared by the health agent.
    subject = re.split(r"[，,：:；;]|\s+(?:在|于|将|并|表示|称|推出|宣布|请求|计划)", text, maxsplit=1)[0].strip()
    if len(subject) < 2 or subject in GENERIC_SUBJECTS:
        subject = title
    referential = text.startswith(("该", "此", "上述")) or (
        text.startswith("其") and not text.startswith(("其他", "其余", "其中"))
    )
    if referential:
        subject = title
    claim_type = "opinion" if unit["source_section"] == "行业观察" else "fact"
    return {
        "subject": subject[:200],
        "predicate": "原文陈述",
        "object": f"{title}：{text}" if referential else text,
        "quote": text,
        "source_section": unit["source_section"],
        "claim_type": claim_type,
        "source_unit_id": unit["source_unit_id"],
        "scope": {"coverage_status": "fallback_source_unit"},
        "confidence": 0.55,
        "authority_level": "unknown",
        "notes": "模型未返回该核心事实单元，保留原文作为可核对声明。",
    }


def _fixed_format_quote_section(text: str, quote: str) -> str | None:
    if not quote:
        return None
    matches = list(re.finditer(r"(?m)^##\s*(核心摘要|关键要点|行业观察)\s*$", text))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        if quote in text[match.end():end]:
            return match.group(1)
    return None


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


def _bm25_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for term in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.casefold()):
        if re.fullmatch(r"[\u3400-\u9fff]+", term):
            tokens.extend(term[index:index + 2] for index in range(len(term) - 1))
            tokens.extend(term[index:index + 3] for index in range(len(term) - 2))
        else:
            tokens.append(term)
    return tokens


def _weighted_knowledge_fast_text(fields: dict[str, str]) -> str:
    return " ".join(
        str(fields.get(key, ""))
        for key, weight in (("title", 3), ("claim_terms", 3), ("summary", 2), ("key_points", 2))
        for _ in range(weight)
    )


def _similarity(left: str, right: str) -> float:
    left_terms = _terms(left)
    right_terms = _terms(right)
    if not left_terms or not right_terms:
        return 0.0
    return len(left_terms & right_terms) / len(left_terms | right_terms)


def _comparison_value(value: str | None) -> str:
    """Normalize a core comparison field while preserving original text."""

    return re.sub(r"[\s\W_]+", "", str(value or "").casefold())


def _knowledge_fact_text(text: str) -> str:
    """Only factual sections can create a same-article version conflict."""
    parts = []
    for section in ("核心摘要", "关键要点"):
        match = re.search(
            rf"(?ms)^##[ \t]*{section}[ \t]*\n(.*?)(?=^##[ \t]+|\Z)", text,
        )
        if match:
            parts.append(match.group(1))
    return _comparison_value("\n".join(parts))


def _changed_fact_quotes(new_text: str, old_text: str) -> tuple[str, str] | None:
    """Find a similar but changed sentence in the factual Markdown sections."""

    def sentences(text: str) -> list[str]:
        result = []
        for section in ("核心摘要", "关键要点"):
            match = re.search(
                rf"(?ms)^##[ \t]*{re.escape(section)}[ \t]*\n(.*?)(?=^##[ \t]+|\Z)", text,
            )
            if not match:
                continue
            for line in match.group(1).splitlines():
                line = re.sub(r"^\s*[-*+]\s*", "", line).strip()
                for part in re.findall(r"[^。！？!?；;\n]+[。！？!?；;]?", line):
                    if part.strip():
                        result.append(part.strip())
        return result

    new_sentences = sentences(new_text)
    old_sentences = sentences(old_text)
    matches = [
        (_similarity(new, old), new, old)
        for new in new_sentences
        for old in old_sentences
        if _comparison_value(new) != _comparison_value(old)
    ]
    if not matches:
        return None
    score, new_quote, old_quote = max(matches)
    return (new_quote, old_quote) if score >= 0.25 else None


def _canonical_scope(value: Any) -> Any:
    """Normalize whitespace and casing in scope values without dropping meaning."""

    if isinstance(value, dict):
        return {str(key): _canonical_scope(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [_canonical_scope(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip().casefold()
    return value


def _identity_text(value: str | None) -> str:
    """Normalize case and spacing while preserving punctuation that can encode values."""

    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _claim_identity(
    *,
    version_id: str,
    subject: str,
    predicate: str,
    object_: str,
    scope: dict[str, Any],
    market: str | None,
    platform: str | None,
    objective: str | None,
    valid_from: str | None,
    valid_to: str | None,
    published_at: str | None,
    observed_at: str | None,
) -> str:
    """Identify a fact within one version; quotes remain evidence, not identity."""

    identity = {
        "version_id": version_id,
        "subject": _identity_text(subject),
        "predicate": _identity_text(predicate),
        "object": _identity_text(object_),
        "scope": _canonical_scope(scope),
        "market": _identity_text(market),
        "platform": _identity_text(platform),
        "objective": _identity_text(objective),
        "valid_from": valid_from,
        "valid_to": valid_to,
        "published_at": published_at,
        "observed_at": observed_at,
    }
    return json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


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


def _review_case_id(new_doc_id: str, new_version_id: str, old_doc_id: str, old_version_id: str) -> str:
    if new_doc_id == old_doc_id:
        identity = "\0".join((new_doc_id, *sorted((new_version_id, old_version_id))))
    else:
        identity = "\0".join(sorted((
            f"{new_doc_id}:{new_version_id}", f"{old_doc_id}:{old_version_id}",
        )))
    return "case_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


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
            connection.execute(
                """CREATE TABLE IF NOT EXISTS knowledge_fast_match_fields (
                    doc_id TEXT NOT NULL,
                    version_id TEXT PRIMARY KEY,
                    fields_json TEXT NOT NULL,
                    token_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_fast_match_doc ON knowledge_fast_match_fields(doc_id)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS claim_changes (
                    change_id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE CASCADE,
                    version_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    before_json TEXT NOT NULL,
                    after_json TEXT NOT NULL,
                    invalidated_json TEXT NOT NULL,
                    changed_at TEXT NOT NULL
                )"""
            )
            connection.execute("CREATE INDEX IF NOT EXISTS idx_claim_changes_version ON claim_changes(version_id)")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_claim_changes_claim ON claim_changes(claim_id, changed_at)")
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

    def manual_claim_quotes(self, version_id: str) -> set[str]:
        """Protect both original and edited evidence from automatic re-extraction."""
        with self._connect() as connection:
            changes = connection.execute(
                "SELECT before_json, after_json FROM claim_changes WHERE version_id = ?", (version_id,),
            ).fetchall()
        return {
            snapshot["quote"]
            for change in changes for field in ("before_json", "after_json")
            if (snapshot := json.loads(change[field])) and snapshot.get("quote")
        }

    def upsert_knowledge_fast_match_fields(
        self, doc_id: str, version_id: str, fields: dict[str, str],
    ) -> None:
        serialized = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        weighted = _weighted_knowledge_fast_text(fields)
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO knowledge_fast_match_fields(doc_id, version_id, fields_json, token_count, updated_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(version_id) DO UPDATE SET
                     doc_id=excluded.doc_id, fields_json=excluded.fields_json,
                     token_count=excluded.token_count, updated_at=excluded.updated_at""",
                (doc_id, version_id, serialized, len(_bm25_tokens(weighted)), now),
            )

    def has_knowledge_fast_match_fields(self, version_id: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM knowledge_fast_match_fields WHERE version_id = ?", (version_id,),
            ).fetchone() is not None

    def rank_knowledge_fast_match_fields(
        self,
        query_fields: dict[str, str],
        *,
        candidate_version_ids: set[tuple[str, str]] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        query_text = _weighted_knowledge_fast_text(query_fields)
        query_terms = Counter(_bm25_tokens(query_text))
        if not query_terms:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT doc_id, version_id, fields_json, token_count FROM knowledge_fast_match_fields"
            ).fetchall()
        if not rows:
            return []
        documents = []
        for row in rows:
            version_key = (row["doc_id"], row["version_id"])
            if candidate_version_ids is not None and version_key not in candidate_version_ids:
                continue
            try:
                fields = json.loads(row["fields_json"])
            except (TypeError, ValueError):
                fields = {}
            weighted = _weighted_knowledge_fast_text(fields)
            tokens = Counter(_bm25_tokens(weighted))
            documents.append((row["doc_id"], row["version_id"], tokens, int(row["token_count"] or 0)))
        if not documents:
            return []
        avg_length = sum(length for _, _, _, length in documents) / len(documents) or 1
        doc_frequency = {
            term: sum(term in tokens for _, _, tokens, _ in documents)
            for term in query_terms
        }
        ranked = []
        for doc_id, version_id, tokens, stored_length in documents:
            length = stored_length or sum(tokens.values())
            score = 0.0
            for term, query_frequency in query_terms.items():
                term_frequency = tokens.get(term, 0)
                if not term_frequency:
                    continue
                idf = math.log(1 + (len(documents) - doc_frequency[term] + 0.5) / (doc_frequency[term] + 0.5))
                denominator = term_frequency + 1.5 * (1 - 0.75 + 0.75 * length / avg_length)
                score += idf * term_frequency * 2.5 / denominator * min(query_frequency, 3)
            if score > 0:
                ranked.append({"doc_id": doc_id, "version_id": version_id, "score": score})
        return sorted(ranked, key=lambda item: (-item["score"], item["doc_id"], item["version_id"]))[:limit]

    def deduplicate_version_claims(self, version_id: str) -> int:
        """Merge duplicate claims for an already-extracted version, preserving evidence and edges."""

        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM claims WHERE version_id = ? AND lifecycle_status <> 'retracted' "
                "ORDER BY extracted_at, claim_id",
                (version_id,),
            ).fetchall()
            maintained = {row["claim_id"] for row in connection.execute(
                "SELECT DISTINCT claim_id FROM claim_changes WHERE version_id = ?", (version_id,),
            ).fetchall()}
            groups: dict[str, list[Any]] = {}
            for row in rows:
                # Manual statements keep their stable identity and recorded content.
                if row["claim_id"] in maintained:
                    continue
                item = dict(row)
                if str(item.get("notes") or "").startswith("系统占位审核项："):
                    continue
                try:
                    scope = json.loads(item.get("scope_json") or "{}")
                except (TypeError, ValueError):
                    scope = {}
                if not isinstance(scope, dict):
                    scope = {}
                identity = _claim_identity(
                    version_id=version_id,
                    subject=item["subject"],
                    predicate=item["predicate"],
                    object_=item["object"],
                    scope=scope,
                    market=item.get("market"),
                    platform=item.get("platform"),
                    objective=item.get("objective"),
                    valid_from=item.get("valid_from"),
                    valid_to=item.get("valid_to"),
                    published_at=item.get("published_at"),
                    observed_at=item.get("observed_at"),
                )
                groups.setdefault(identity, []).append(row)

            duplicate_groups = [group for group in groups.values() if len(group) > 1]
            if not duplicate_groups:
                count = len(rows)
                connection.execute(
                    "UPDATE claim_extractions SET claim_count = ? WHERE version_id = ?",
                    (count, version_id),
                )
                return 0

            redirects: dict[str, str] = {}
            for group in duplicate_groups:
                # Prefer reviewed/grounded claims, then the more useful citation;
                # extraction time and ID make ties stable across retries.
                ordered = sorted(group, key=lambda row: (
                    row["verification_status"] != "verified",
                    row["lifecycle_status"] != "active",
                    -float(row["extraction_confidence"]),
                    -len(str(row["quote"] or "")),
                    row["extracted_at"],
                    row["claim_id"],
                ))
                primary = ordered[0]
                alternates = [row for row in ordered[1:] if row["quote"] != primary["quote"]]
                if alternates:
                    note = "重复抽取归并；保留的其他原文引句：" + " | ".join(
                        dict.fromkeys(str(row["quote"]) for row in alternates)
                    )
                    prior_notes = str(primary["notes"] or "").strip()
                    merged_notes = f"{prior_notes}\n{note}".strip()
                    connection.execute(
                        "UPDATE claims SET notes = ? WHERE claim_id = ?",
                        (merged_notes, primary["claim_id"]),
                    )
                for duplicate in ordered[1:]:
                    redirects[duplicate["claim_id"]] = primary["claim_id"]

            if not redirects:
                return 0

            placeholders = ", ".join("?" for _ in redirects)
            params = tuple(redirects)
            relation_rows = connection.execute(
                f"SELECT * FROM claim_relations WHERE source_claim_id IN ({placeholders}) "
                f"OR target_claim_id IN ({placeholders})",
                (*params, *params),
            ).fetchall()
            connection.execute(
                f"DELETE FROM claim_relations WHERE source_claim_id IN ({placeholders}) "
                f"OR target_claim_id IN ({placeholders})",
                (*params, *params),
            )
            for relation in relation_rows:
                source = redirects.get(relation["source_claim_id"], relation["source_claim_id"])
                target = redirects.get(relation["target_claim_id"], relation["target_claim_id"])
                if source == target:
                    continue
                connection.execute(
                    """INSERT INTO claim_relations
                       (relation_id, source_claim_id, target_claim_id, relation_type, confidence, reason, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                    ("rel_" + uuid.uuid4().hex, source, target, relation["relation_type"],
                     relation["confidence"], relation["reason"], relation["created_at"]),
                )

            task_rows = connection.execute(
                f"SELECT * FROM review_tasks WHERE claim_id IN ({placeholders}) "
                f"OR other_claim_id IN ({placeholders}) ORDER BY created_at, task_id",
                (*params, *params),
            ).fetchall()
            # Free the partial unique indexes before rewriting references.
            pending = [row for row in task_rows if row["status"] == "pending"]
            for task in pending:
                connection.execute(
                    "UPDATE review_tasks SET status = 'dismissed', resolution = 'duplicate_claim_merge', resolved_at = ? WHERE task_id = ?",
                    (utc_now(), task["task_id"]),
                )
            kept_pending: set[tuple[Any, ...]] = set()
            for task in task_rows:
                claim_id = redirects.get(task["claim_id"], task["claim_id"])
                other_id = redirects.get(task["other_claim_id"], task["other_claim_id"])
                status = task["status"]
                resolution = task["resolution"]
                resolved_at = task["resolved_at"]
                key = (task["task_type"], claim_id, other_id, task["proposed_relation"])
                if status == "pending":
                    if claim_id == other_id or key in kept_pending:
                        status = "dismissed"
                        resolution = "duplicate_claim_merge"
                        resolved_at = utc_now()
                    else:
                        kept_pending.add(key)
                        status = "pending"
                        resolution = task["resolution"]
                        resolved_at = None
                elif claim_id == other_id:
                    other_id = None
                connection.execute(
                    """UPDATE review_tasks SET claim_id = ?, other_claim_id = ?, status = ?,
                       resolution = ?, resolved_at = ? WHERE task_id = ?""",
                    (claim_id, other_id, status, resolution, resolved_at, task["task_id"]),
                )

            for duplicate_id, primary_id in redirects.items():
                connection.execute(
                    "UPDATE claims SET lifecycle_status = 'retracted', notes = ? WHERE claim_id = ?",
                    (f"重复声明已并入 {primary_id}；原引文仍保留在本记录及主声明审计备注中。", duplicate_id),
                )
            remaining = connection.execute(
                "SELECT COUNT(*) AS count FROM claims WHERE version_id = ? AND lifecycle_status <> 'retracted'",
                (version_id,),
            ).fetchone()
            connection.execute(
                "UPDATE claim_extractions SET claim_count = ? WHERE version_id = ?",
                (remaining["count"], version_id),
            )
        return len(redirects)

    def has_only_placeholder_claims(self, version_id: str) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT notes FROM claims WHERE version_id = ?", (version_id,)
            ).fetchall()
        return bool(rows) and all(
            str(row["notes"] or "").startswith("系统占位审核项：") for row in rows
        )

    def invalidate_version_claims(self, version_id: str) -> int:
        """Retract automatic claims outside the domain, preserving manual decisions."""

        with self._connect() as connection:
            rows = connection.execute(
                """SELECT claim_id FROM claims WHERE version_id = ?
                   AND NOT EXISTS (SELECT 1 FROM claim_changes h WHERE h.claim_id = claims.claim_id)""", (version_id,)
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
        include_deleted_documents: bool = False,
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
        if not include_deleted_documents:
            conditions.append("d.lifecycle <> 'deleted'")
        if lifecycle_status is None:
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
        """Retract malformed automatic claims without overriding manual maintenance."""

        with self._connect() as connection:
            rows = connection.execute(
                """SELECT c.*, d.name AS document_name, v.content AS version_content
                   FROM claims c
                   JOIN documents d ON d.doc_id = c.doc_id
                   JOIN document_versions v ON v.version_id = c.version_id
                   WHERE c.lifecycle_status <> 'retracted'
                     AND NOT EXISTS (SELECT 1 FROM claim_changes h WHERE h.claim_id = c.claim_id)"""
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

    def pending_review_details(self, *, limit: int = 1000, version_id: str | None = None) -> list[dict[str, Any]]:
        filters = ["t.status = 'pending'", "nd.lifecycle = 'active'", "nv.version = nd.version",
                   "(od.doc_id IS NULL OR (od.lifecycle = 'active' AND (od.doc_id = nd.doc_id OR ov.version = od.version)))"]
        params: list[Any] = []
        if version_id is not None:
            filters.append("(n.version_id = ? OR o.version_id = ?)")
            params.extend((version_id, version_id))
        where = " AND ".join(filters)
        with self._connect() as connection:
            rows = connection.execute(
                f"""SELECT t.*, n.doc_id AS new_doc_id, n.version_id AS new_version_id,
                          n.source_chunk_id AS new_source_chunk_id,
                          n.subject AS new_subject, n.predicate AS new_predicate,
                          n.object AS new_object, n.quote AS new_quote, n.scope_json AS new_scope_json,
                          n.valid_from AS new_valid_from, n.valid_to AS new_valid_to,
                          n.published_at AS new_published_at, n.authority_level AS new_authority_level,
                          n.observed_at AS new_observed_at, n.market AS new_market,
                          n.platform AS new_platform, n.objective AS new_objective,
                          n.extraction_confidence AS new_extraction_confidence,
                          nd.name AS new_document_title, nv.content AS new_document_content,
                          nv.version AS new_version_number,
                          o.doc_id AS old_doc_id, o.version_id AS old_version_id,
                          o.source_chunk_id AS old_source_chunk_id,
                          o.subject AS old_subject, o.predicate AS old_predicate, o.object AS old_object,
                          o.quote AS old_quote, o.scope_json AS old_scope_json,
                          o.valid_from AS old_valid_from, o.valid_to AS old_valid_to,
                          o.published_at AS old_published_at, o.authority_level AS old_authority_level,
                          o.observed_at AS old_observed_at, o.market AS old_market,
                          o.platform AS old_platform, o.objective AS old_objective,
                          o.extraction_confidence AS old_extraction_confidence,
                          od.name AS old_document_title, ov.content AS old_document_content,
                          ov.version AS old_version_number
                   FROM review_tasks t JOIN claims n ON n.claim_id = t.claim_id
                   JOIN documents nd ON nd.doc_id = n.doc_id
                   JOIN document_versions nv ON nv.version_id = n.version_id
                   LEFT JOIN claims o ON o.claim_id = t.other_claim_id
                   LEFT JOIN documents od ON od.doc_id = o.doc_id
                   LEFT JOIN document_versions ov ON ov.version_id = o.version_id
                   WHERE {where} ORDER BY t.created_at, t.task_id LIMIT ?""",
                (*params, limit),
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
            if item.get("old_doc_id"):
                if item["new_doc_id"] == item["old_doc_id"]:
                    item["case_type"] = "same_document_versions"
                else:
                    item["case_type"] = "different_documents"
                item["case_id"] = _review_case_id(
                    item["new_doc_id"], item["new_version_id"],
                    item["old_doc_id"], item["old_version_id"],
                )
                item["case_title"] = f"{item.get('new_document_title') or '文章'} 与 {item.get('old_document_title') or '文章'}"
            else:
                item["case_type"] = "article"
                item["case_id"] = f"article_{item['new_doc_id']}"
                item["case_title"] = item.get("new_document_title") or "文章待核验"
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
        subject = item["subject"].strip()
        predicate = item["predicate"].strip()
        object_ = item["object"].strip()
        market = self._optional_text(item.get("market"))
        platform = self._optional_text(item.get("platform"))
        objective = self._optional_text(item.get("objective"))
        identity = _claim_identity(
            version_id=version_id,
            subject=subject,
            predicate=predicate,
            object_=object_,
            scope=scope,
            market=market,
            platform=platform,
            objective=objective,
            valid_from=valid_from,
            valid_to=valid_to,
            published_at=_normalize_date(item.get("published_at"), "published_at"),
            observed_at=_normalize_date(item.get("observed_at"), "observed_at"),
        )
        claim_id = "claim_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        source_section = str(item.get("source_section") or "其他")
        if source_section not in {"核心摘要", "关键要点", "行业观察", "其他"}:
            source_section = "其他"
        claim_type = str(item.get("claim_type") or "fact")
        if source_section == "行业观察":
            claim_type = "opinion"
        if claim_type not in {"fact", "opinion"}:
            raise ClaimExtractionError("claim_type must be fact or opinion")
        values = (
            claim_id, doc_id, version_id, chunk_id, source_section, claim_type,
            item["quote"], subject, predicate, object_, scope_json,
            market, platform, objective,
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
                (claim_id, doc_id, version_id, source_chunk_id, source_section, claim_type,
                 quote, subject, predicate, object, scope_json, market, platform, objective,
                 comparison_key, valid_from, valid_to, published_at,
                 observed_at, decay_anchor, decay_anchor_source, authority_level, extraction_confidence, lifecycle_status,
                 verification_status, review_at, notes, extracted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING""",
                values,
            )
            row = connection.execute(
                """SELECT c.*, v.created_at AS document_created_at FROM claims c
                   JOIN document_versions v ON v.version_id = c.version_id
                   WHERE c.claim_id = ?""",
                (claim_id,),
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
            if task is None and task_id.startswith("case_"):
                candidates = connection.execute(
                    """SELECT t.*, n.doc_id AS new_doc_id, n.version_id AS new_version_id,
                              o.doc_id AS old_doc_id, o.version_id AS old_version_id
                       FROM review_tasks t JOIN claims n ON n.claim_id = t.claim_id
                       JOIN claims o ON o.claim_id = t.other_claim_id
                       WHERE t.status = 'pending' AND t.task_type = 'relation'
                         AND t.proposed_relation = 'contradicts'
                       ORDER BY t.created_at, t.task_id"""
                ).fetchall()
                task = next((
                    candidate for candidate in candidates
                    if _review_case_id(
                        candidate["new_doc_id"], candidate["new_version_id"],
                        candidate["old_doc_id"], candidate["old_version_id"],
                    ) == task_id
                ), None)
            if task is None:
                raise KeyError(f"review task or case not found: {task_id}")
            resolved_task_id = task["task_id"]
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
                if decision not in {"confirm", "dismiss", "keep_new", "keep_existing"}:
                    raise ValueError("relation review decision must be confirm, dismiss, keep_new, or keep_existing")
                if decision in {"keep_new", "keep_existing"}:
                    if task["proposed_relation"] not in {"contradicts", "supersedes", "needs_review"}:
                        raise ValueError("keep decisions require an unresolved document comparison")
                    new_claim = connection.execute(
                        "SELECT doc_id, version_id FROM claims WHERE claim_id = ?", (task["claim_id"],)
                    ).fetchone()
                    old_claim = connection.execute(
                        "SELECT doc_id, version_id FROM claims WHERE claim_id = ?", (task["other_claim_id"],)
                    ).fetchone()
                    if new_claim is None or old_claim is None:
                        raise KeyError("one side of the conflict no longer exists")
                    winner = new_claim if decision == "keep_new" else old_claim
                    loser = old_claim if decision == "keep_new" else new_claim
                    connection.execute(
                        "UPDATE claims SET verification_status = 'verified' WHERE doc_id = ? AND version_id = ? AND lifecycle_status <> 'retracted'",
                        (winner["doc_id"], winner["version_id"]),
                    )
                    connection.execute(
                        "UPDATE claims SET lifecycle_status = 'historical', notes = ? WHERE doc_id = ? AND version_id = ? AND lifecycle_status <> 'retracted'",
                        ("人工冲突裁定：此版本未被保留；原文和版本记录仍保留，可恢复。", loser["doc_id"], loser["version_id"]),
                    )
                    if winner["doc_id"] != loser["doc_id"]:
                        connection.execute(
                            """UPDATE documents SET lifecycle = 'deleted', deleted_at = ?,
                               updated_at = ?, last_seen_at = NULL WHERE doc_id = ? AND lifecycle <> 'deleted'""",
                            (now, now, loser["doc_id"]),
                        )
                        connection.execute(
                            "UPDATE claims SET lifecycle_status = 'historical' WHERE doc_id = ? AND lifecycle_status <> 'retracted'",
                            (loser["doc_id"],),
                        )
                    # Resolve every field-level task for this same article/version case.
                    case_tasks = connection.execute(
                        """SELECT t.task_id FROM review_tasks t
                           JOIN claims n ON n.claim_id = t.claim_id
                           JOIN claims o ON o.claim_id = t.other_claim_id
                           WHERE t.status = 'pending' AND t.task_type = 'relation'
                             AND t.proposed_relation IN ('contradicts', 'supersedes', 'needs_review')
                             AND ((n.doc_id = ? AND n.version_id = ? AND o.doc_id = ? AND o.version_id = ?)
                               OR (n.doc_id = ? AND n.version_id = ? AND o.doc_id = ? AND o.version_id = ?))""",
                        (new_claim["doc_id"], new_claim["version_id"], old_claim["doc_id"], old_claim["version_id"],
                         old_claim["doc_id"], old_claim["version_id"], new_claim["doc_id"], new_claim["version_id"]),
                    ).fetchall()
                    for case_task in case_tasks:
                        connection.execute(
                            "UPDATE review_tasks SET status = 'confirmed', resolution = ?, resolved_at = ? WHERE task_id = ?",
                            (decision, now, case_task["task_id"]),
                        )
                    connection.execute(
                        """UPDATE claim_relations SET reason = ? WHERE relation_type = 'contradicts'
                           AND ((source_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ? AND version_id = ?)
                             AND target_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ? AND version_id = ?))
                            OR (source_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ? AND version_id = ?)
                             AND target_claim_id IN (SELECT claim_id FROM claims WHERE doc_id = ? AND version_id = ?)))""",
                        ("人工已选择保留一方；冲突另一方已软撤回。", new_claim["doc_id"], new_claim["version_id"], old_claim["doc_id"], old_claim["version_id"],
                         old_claim["doc_id"], old_claim["version_id"], new_claim["doc_id"], new_claim["version_id"]),
                    )
                    winner_doc = connection.execute(
                        "SELECT metadata_json FROM documents WHERE doc_id = ?", (winner["doc_id"],)
                    ).fetchone()
                    if winner_doc is not None:
                        try:
                            metadata = json.loads(winner_doc["metadata_json"] or "{}")
                        except (TypeError, ValueError):
                            metadata = {}
                        metadata.update({
                            "maintenance_labels": ["normal"],
                            "maintenance_status": "normal",
                            "maintenance_gate": "ready",
                            "maintenance_manual_label": "manually_handled",
                            "maintenance_handled_at": now,
                            "maintenance_resolution": decision,
                            "resolution_status": "human_processed",
                        })
                        connection.execute(
                            "UPDATE documents SET metadata_json = ?, updated_at = ? WHERE doc_id = ?",
                            (json.dumps(metadata, ensure_ascii=False, sort_keys=True), now, winner["doc_id"]),
                        )
                elif decision == "confirm":
                    relation = task["proposed_relation"]
                    if relation not in RELATIONS - {"none"}:
                        raise ValueError("尚未确定的关系请先核对原文，选择保留的文档或两份都保留")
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
            if decision not in {"keep_new", "keep_existing"}:
                status = "dismissed" if decision == "dismiss" else "confirmed"
                connection.execute(
                    "UPDATE review_tasks SET status = ?, resolution = ?, resolved_at = ? WHERE task_id = ?",
                    (status, decision, now, task_id),
                )
            row = connection.execute(
                "SELECT * FROM review_tasks WHERE task_id = ?", (resolved_task_id,)
            ).fetchone()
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
    def __init__(
        self,
        catalog: LocalDocumentCatalog,
        store: MaintenanceStore,
        agent: ClaimAgent,
        *,
        candidate_version_ids: set[tuple[str, str]] | None = None,
    ) -> None:
        self.catalog = catalog
        self.store = store
        self.agent = agent
        self.candidate_version_ids = candidate_version_ids

    def _is_comparison_candidate(self, claim: ClaimRecord) -> bool:
        if self.candidate_version_ids is None:
            return True
        return (claim.doc_id, claim.version_id) in self.candidate_version_ids

    def _has_pending_article_peer(self, record: Any) -> bool:
        title = str(record.metadata.get("knowledge_title") or "").strip().casefold()
        if not title:
            text = self.catalog.read_version(f"{record.doc_id}:v{record.version}")
            title = str(_fixed_format_article_metadata(text, record.name, record.relative_path)
                        .get("knowledge_title") or "").strip().casefold()
        if not title:
            return False
        return any(
            other.doc_id != record.doc_id
            and str(other.metadata.get("knowledge_title") or Path(other.name).stem).strip().casefold() == title
            and other.metadata.get("maintenance_status") == "pending_review"
            and other.metadata.get("maintenance_version") == other.version
            and other.metadata.get("maintenance_needs_scan") is not True
            for other in self.catalog.list(lifecycle="active")
        )

    def extract_document(
        self, doc_id: str, *, skip_relations: bool = False,
        fast_markdown: bool = False,
        stage_callback: Callable[[str, str, int], None] | None = None,
    ) -> dict[str, Any]:
        record = self.catalog.get(doc_id)
        version_id = f"{doc_id}:v{record.version}"
        if (fast_markdown and not needs_health_scan(record)
                and not self._has_pending_article_peer(record)):
            return {
                "doc_id": doc_id, "version_id": version_id, "created": 0,
                "skipped": True, "reason": "maintenance scan already completed for this version",
                "claim_ids": [], "pending_reviews": record.metadata.get("pending_review_count", 0),
            }
        text = document_body(self.catalog.read_version(version_id))
        if not text.strip():
            raise ClaimExtractionError("文档正文为空，无法完成健康检查")
        if stage_callback:
            stage_callback("screening", "正在比对文章标题与核心摘要", 20)
        fixed_markdown = record.name.casefold().endswith(".md") and bool(
            _fixed_format_article_metadata(text, record.name, record.relative_path).get("knowledge_summary")
            and re.search(r"(?m)^##[ \t]*关键要点[ \t]*$", text)
        )
        # Fixed-format knowledge articles have a dedicated article-level
        # scanner. Reusing the old claim-by-claim pipeline here is both slower
        # and unnecessary: it can issue one model request per chunk even when
        # the version has already been scanned before.
        if fast_markdown and fixed_markdown:
            return self._scan_markdown_article(record, version_id, text, stage_callback)
        self.store.deduplicate_version_claims(version_id)
        extracted_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        document_metadata = dict(record.metadata)
        document_metadata.setdefault("doc_id", record.doc_id)
        document_metadata.setdefault("filename", record.name)
        article_metadata = _fixed_format_article_metadata(text, record.name, record.relative_path)
        if article_metadata:
            merged_metadata = {**record.metadata, **article_metadata}
            document_metadata.update(article_metadata)
            if any(record.metadata.get(key) != value for key, value in article_metadata.items()):
                record = self.catalog.update_metadata(record.doc_id, merged_metadata)
        domain_relevant = _has_domain_signal(text, document_metadata)
        protected_quotes = self.store.manual_claim_quotes(version_id)
        body_pending = recall_body_reviews(self.catalog, self.store, record, text)
        if self.store.has_claims(version_id) and (
            domain_relevant
            or protected_quotes
            or self.store.has_only_placeholder_claims(version_id)
            or document_metadata.get("maintenance_manual_label_version") == record.version
        ):
            return {
                "doc_id": doc_id,
                "version_id": version_id,
                "created": 0,
                "skipped": True,
                "reason": "claims reused; full-body health comparison completed",
                "claim_ids": [],
                "pending_reviews": body_pending,
            }
        if not domain_relevant:
            self.store.invalidate_version_claims(version_id)
        filename_anchor = _filename_date(record.name)
        if filename_anchor:
            document_metadata.setdefault("filename_date_candidate", filename_anchor)
        mtime_anchor = datetime.fromtimestamp(
            record.mtime_ns / 1_000_000_000, timezone.utc
        ).date().isoformat()
        new_claims = [claim for claim in self.store.list_claims(doc_id=doc_id, limit=10000)
                      if claim.version_id == version_id] if protected_quotes else []
        new_claim_ids = {claim.claim_id for claim in new_claims}
        chunks = chunk_document(text) if domain_relevant else []
        if stage_callback:
            stage_callback("extracting", "发现可能相关内容，健康 Agent 正在核对", 40)
        for chunk_id, chunk in chunks:
            raw_claims = self.agent.extract_claims(chunk, document_metadata)
            for raw in raw_claims:
                if not isinstance(raw, dict):
                    continue
                quote = str(raw.get("quote") or "")
                if quote and any(quote in saved or saved in quote for saved in protected_quotes):
                    continue
                source_section = _fixed_format_quote_section(text, str(raw.get("quote") or ""))
                if source_section:
                    raw = {**raw, "source_section": source_section}
                    if source_section == "行业观察":
                        raw["claim_type"] = "opinion"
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
                try:
                    claim = self.store._insert_claim(
                        doc_id=doc_id,
                        version_id=version_id,
                        chunk_id=chunk_id,
                        item=item,
                        extracted_at=extracted_at,
                    )
                except ClaimExtractionError:
                    # A single malformed model item should not fail every
                    # otherwise valid claim extracted from this article.
                    continue
                if claim.lifecycle_status != "retracted" and claim.claim_id not in new_claim_ids:
                    new_claims.append(claim)
                    new_claim_ids.add(claim.claim_id)

        fallback_claim_id: str | None = None
        if not new_claims and not protected_quotes:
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
                if old.claim_id not in pending_claim_ids and self._is_comparison_candidate(old)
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

        if stage_callback:
            stage_callback("classifying", "正在判断候选内容是否冲突", 75)
        pending_count, uncertain_claims = self._classify_pairs(pairs)

        self.store.mark_extracted(version_id, len(new_claims), extracted_at)
        if stage_callback:
            stage_callback("saving", "正在保存扫描结果", 90)
        return {
            "doc_id": doc_id,
            "version_id": version_id,
            "created": len(new_claims),
            "skipped": False,
            "claim_ids": [claim.claim_id for claim in new_claims],
            "fallback_review": fallback_claim_id is not None,
            "candidate_pairs": len(pairs),
            "pending_reviews": pending_count + body_pending,
        }

    def _extract_markdown_claims(
        self, record: Any, version_id: str, text: str, metadata: dict[str, Any],
    ) -> list[ClaimRecord]:
        self._last_model_fast_fields = {}
        existing = [claim for claim in self.store.list_claims(doc_id=record.doc_id, limit=10000)
                    if claim.version_id == version_id]
        core_units = _knowledge_core_units(text)
        protected_quotes = self.store.manual_claim_quotes(version_id)

        def manually_maintained_quote(quote):
            return bool(quote) and any(quote in saved or saved in quote for saved in protected_quotes)

        if self.store.has_claims(version_id):
            covered = _source_unit_coverage(core_units, existing)
            # Coverage repair must not recreate statements the user deliberately removed.
            if protected_quotes or not core_units or len(covered) / len(core_units) >= 0.8:
                self._last_knowledge_coverage = {
                    "core_units_total": len(core_units),
                    "core_units_covered": len(covered),
                    "coverage_ratio": round(len(covered) / len(core_units), 4) if core_units else 1.0,
                    "fallback_count": 0,
                }
                return existing
            # Existing versions created by the earlier one-claim extractor can
            # be repaired without paying for another model request. Preserve
            # every model claim and add only the uncovered source units.
            repaired: list[ClaimRecord] = list(existing)
            filename_anchor = _filename_date(record.name)
            extracted_at = utc_now()
            for unit in core_units:
                if unit["source_unit_id"] in covered:
                    continue
                item = _fallback_source_unit_claim(unit, metadata, record.name)
                item.update({
                    "_source_chunk": unit["text"],
                    "_decay_anchor": filename_anchor,
                    "_decay_anchor_source": "filename_date" if filename_anchor else "unknown",
                })
                try:
                    repaired.append(self.store._insert_claim(
                        doc_id=record.doc_id, version_id=version_id,
                        chunk_id=unit["source_unit_id"], item=item, extracted_at=extracted_at,
                    ))
                except ClaimExtractionError:
                    continue
            self.store.mark_extracted(version_id, len(repaired), extracted_at)
            covered = _source_unit_coverage(core_units, repaired)
            self._last_knowledge_coverage = {
                "core_units_total": len(core_units),
                "core_units_covered": len(covered),
                "coverage_ratio": round(len(covered) / len(core_units), 4) if core_units else 1.0,
                "fallback_count": max(0, len(repaired) - len(existing)),
            }
            return repaired
        extractor = getattr(self.agent, "extract_claims", None)
        if not callable(extractor):
            return existing
        extracted_at = utc_now()
        raw_claims: list[tuple[str, str, dict[str, Any]]] = []
        model_fast_fields: dict[str, str] = {}
        # Keep each model response small enough to avoid truncated JSON on long
        # articles. Collect all responses before writing so a failed chunk does
        # not leave a partial version that looks fully extracted on retry.
        for chunk_id, chunk in chunk_document(text):
            chunk_units = [unit for unit in core_units if unit["text"] in chunk or _similarity(unit["text"], chunk) >= 0.35]
            request_metadata = {**metadata, "source_units": chunk_units} if chunk_units else metadata
            bundle_extractor = getattr(self.agent, "extract_claim_bundle", None)
            if callable(bundle_extractor):
                chunk_claims, chunk_fast_fields = bundle_extractor(chunk, request_metadata)
                if isinstance(chunk_fast_fields, dict):
                    for key, value in chunk_fast_fields.items():
                        if value:
                            model_fast_fields[key] = f"{model_fast_fields.get(key, '')} {value}".strip()
            else:
                chunk_claims = extractor(chunk, request_metadata)
            if not isinstance(chunk_claims, list):
                raise ValueError("知识声明抽取未返回列表")
            raw_claims.extend(
                (chunk_id, chunk, raw) for raw in chunk_claims if isinstance(raw, dict)
            )
        filename_anchor = _filename_date(record.name)
        inserted: list[ClaimRecord] = list(existing)
        valid_unit_ids = {unit["source_unit_id"] for unit in core_units}
        for chunk_id, chunk, raw in raw_claims:
            quote = str(raw.get("quote") or "")
            # A user may maintain statements before the first extraction completes.
            # Extract the remaining source without recreating their edits/deletions.
            if manually_maintained_quote(quote):
                continue
            source_section = _fixed_format_quote_section(text, quote)
            item = {**raw, "source_section": source_section or "其他"}
            if source_section == "行业观察":
                item["claim_type"] = "opinion"
            if _claim_quality_reason(item):
                continue
            source_unit_id = str(item.get("source_unit_id") or "").strip()
            if source_unit_id not in valid_unit_ids:
                source_unit_id = next(
                    (unit["source_unit_id"] for unit in core_units
                     if unit["text"] in quote or _similarity(unit["text"], quote) >= 0.52),
                    "",
                )
            if source_unit_id:
                scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
                # Keep the unit ID in the extraction payload for coverage
                # accounting, but do not add it to scope. Scope participates
                # in claim identity and would turn repeated summary/bullet
                # facts into duplicate database claims.
                item["scope"] = scope
            confidence, evidence_support = _evidence_confidence(item, text)
            item.update({
                "confidence": confidence,
                "notes": (f"{str(raw.get('notes') or '').strip()}；声明引文已在知识库原文中核验，支持度={evidence_support:.2f}").lstrip("；"),
                "_source_chunk": chunk,
                "_decay_anchor": raw.get("observed_at") or raw.get("published_at") or filename_anchor,
                "_decay_anchor_source": (
                    "observed_at" if raw.get("observed_at") else "published_at"
                    if raw.get("published_at") else "filename_date" if filename_anchor else "unknown"
                ),
            })
            try:
                inserted.append(self.store._insert_claim(
                    doc_id=record.doc_id, version_id=version_id,
                    chunk_id=chunk_id, item=item, extracted_at=extracted_at,
                ))
            except ClaimExtractionError:
                continue
        covered = _source_unit_coverage(core_units, inserted)
        fallback_count = 0
        filename_anchor = _filename_date(record.name)
        for unit in core_units:
            if unit["source_unit_id"] in covered or manually_maintained_quote(unit["text"]):
                continue
            item = _fallback_source_unit_claim(unit, metadata, record.name)
            item.update({
                "_source_chunk": unit["text"],
                "_decay_anchor": filename_anchor,
                "_decay_anchor_source": "filename_date" if filename_anchor else "unknown",
            })
            try:
                inserted.append(self.store._insert_claim(
                    doc_id=record.doc_id, version_id=version_id,
                    chunk_id=unit["source_unit_id"], item=item, extracted_at=extracted_at,
                ))
                fallback_count += 1
            except ClaimExtractionError:
                continue
        inserted = list({claim.claim_id: claim for claim in inserted if claim.lifecycle_status != "retracted"}.values())
        covered = _source_unit_coverage(core_units, inserted)
        self.store.mark_extracted(version_id, len(inserted), extracted_at)
        self._last_model_fast_fields = model_fast_fields
        self._last_knowledge_coverage = {
            "core_units_total": len(core_units),
            "core_units_covered": len(covered),
            "coverage_ratio": round(len(covered) / len(core_units), 4) if core_units else 1.0,
            "fallback_count": fallback_count,
        }
        return inserted

    def prepare_knowledge_index(self, doc_id: str) -> dict[str, Any]:
        """Persist claims and compact BM25 fields before article maintenance scans."""
        record = self.catalog.get(doc_id)
        version_id = f"{doc_id}:v{record.version}"
        claims_ready = self.store.has_claims(version_id)
        fields_ready = self.store.has_knowledge_fast_match_fields(version_id)
        if claims_ready and fields_ready:
            text = document_body(self.catalog.read_version(version_id))
            core_units = _knowledge_core_units(text)
            claims = [claim for claim in self.store.list_claims(doc_id=doc_id, limit=10000)
                      if claim.version_id == version_id]
            covered = _source_unit_coverage(core_units, claims)
            if not core_units or len(covered) / len(core_units) >= 0.8:
                return {
                    "doc_id": doc_id, "version_id": version_id,
                    "claim_count": len(claims), "fast_match_ready": True, "prepared": False,
                    "core_units_total": len(core_units), "core_units_covered": len(covered),
                    "coverage_ratio": round(len(covered) / len(core_units), 4) if core_units else 1.0,
                    "fallback_count": 0,
                }

        text = document_body(self.catalog.read_version(version_id))
        metadata = _fixed_format_article_metadata(text, record.name, record.relative_path)
        claims = self._extract_markdown_claims(record, version_id, text, metadata)
        model_fast_fields = getattr(self, "_last_model_fast_fields", {})
        # Rebuild the compact index whenever this path had to repair an
        # under-covered version. This keeps fallback claims available to the
        # fast matcher instead of leaving an older fields_json snapshot.
        generated_fields = _knowledge_fast_match_fields(text, metadata, claims)
        if isinstance(model_fast_fields, dict):
            generated_fields.update({
                key: value for key, value in model_fast_fields.items()
                if isinstance(value, str) and value.strip()
            })
        self.store.upsert_knowledge_fast_match_fields(
            doc_id, version_id, generated_fields,
        )
        return {
            "doc_id": doc_id, "version_id": version_id,
            "claim_count": len(claims),
            "fast_match_ready": self.store.has_knowledge_fast_match_fields(version_id),
            "prepared": True,
            **getattr(self, "_last_knowledge_coverage", {
                "core_units_total": 0, "core_units_covered": 0,
                "coverage_ratio": 1.0, "fallback_count": 0,
            }),
        }

    def _scan_markdown_article(
        self, record: Any, version_id: str, text: str,
        stage_callback: Callable[[str, str, int], None] | None,
    ) -> dict[str, Any]:
        metadata = _fixed_format_article_metadata(text, record.name, record.relative_path)
        self.prepare_knowledge_index(record.doc_id)
        extracted_claims = [claim for claim in self.store.list_claims(doc_id=record.doc_id, limit=10000)
                            if claim.version_id == version_id]
        match_fields = _knowledge_fast_match_fields(text, metadata, extracted_claims)
        title = metadata["knowledge_title"].split("_", 1)[-1]
        source_url = str(metadata.get("knowledge_source_url") or "").strip("<>").rstrip("/")
        ranked: list[tuple[float, str, str]] = []
        exact_duplicate = False
        active_records = self.catalog.list(lifecycle="active")
        same_title_pending = [
            other for other in active_records
            if other.doc_id != record.doc_id
            and str(other.metadata.get("knowledge_title") or Path(other.name).stem).strip().casefold()
                == title.strip().casefold()
            and other.metadata.get("maintenance_status") == "pending_review"
            and other.metadata.get("maintenance_version") == other.version
            and other.metadata.get("maintenance_needs_scan") is not True
        ]
        preferred_pending = max(same_title_pending, key=lambda item: item.updated_at) if same_title_pending else None
        eligible: dict[tuple[str, str], Any] = {}
        from rag_agent.document_match import compare_bodies, changed_quotes
        body_matches = {}
        for other in active_records:
            if other.doc_id == record.doc_id:
                continue
            other_meta = other.metadata
            other_version_id = f"{other.doc_id}:v{other.version}"
            body_match = compare_bodies(text, self.catalog.read_version(other_version_id))
            if body_match["score"] >= .35:
                body_matches[(other.doc_id, other_version_id)] = body_match
            if body_match["relation"] == "content_duplicate":
                exact_duplicate |= (other.created_at, other.doc_id) < (record.created_at, record.doc_id)
                continue
            other_title = str(other_meta.get("knowledge_title") or Path(other.name).stem).split("_", 1)[-1]
            same_title = other_title.strip().casefold() == title.strip().casefold()
            is_preferred_pending = bool(preferred_pending and preferred_pending.doc_id == other.doc_id)
            if preferred_pending and same_title and not is_preferred_pending and body_match["score"] < .35:
                continue
            if not is_preferred_pending:
                candidate_key = (other.doc_id, f"{other.doc_id}:v{other.version}")
                if self.candidate_version_ids is not None:
                    if candidate_key not in self.candidate_version_ids and body_match["score"] < .35:
                        continue
                elif (other_meta.get("maintenance_version") != other.version
                        or other_meta.get("maintenance_gate") != "ready"
                        or other_meta.get("maintenance_needs_scan") is True) and body_match["score"] < .35:
                    continue
            other_version_id = f"{other.doc_id}:v{other.version}"
            if not self.store.has_knowledge_fast_match_fields(other_version_id):
                other_text = document_body(self.catalog.read_version(other_version_id))
                other_article_metadata = _fixed_format_article_metadata(
                    other_text, other.name, other.relative_path,
                )
                other_claims = [claim for claim in self.store.list_claims(doc_id=other.doc_id, limit=10000)
                                if claim.version_id == other_version_id]
                self.store.upsert_knowledge_fast_match_fields(
                    other.doc_id, other_version_id,
                    _knowledge_fast_match_fields(other_text, other_article_metadata, other_claims),
                )
            eligible[(other.doc_id, other_version_id)] = other

        bm25_matches = self.store.rank_knowledge_fast_match_fields(
            match_fields, candidate_version_ids=set(eligible), limit=20,
        )
        bm25_scores = {
            (item["doc_id"], item["version_id"]): float(item["score"])
            for item in bm25_matches
        }
        for (candidate_doc_id, candidate_version_id), other in eligible.items():
            other_meta = other.metadata
            other_url = str(other_meta.get("knowledge_source_url") or "").strip("<>").rstrip("/")
            if source_url and source_url == other_url:
                score = 2.0
            else:
                score = max(bm25_scores.get((candidate_doc_id, candidate_version_id), 0.0),
                            body_matches.get((candidate_doc_id, candidate_version_id), {}).get("score", 0.0))
                if score <= 0:
                    continue
            ranked.append((score, candidate_doc_id, candidate_version_id))

        parent_id = record.metadata.get("parent_version_id")
        if parent_id:
            parent = next((item for item in self.catalog.list_versions(record.doc_id) if item["version_id"] == parent_id), None)
            if parent and parent["content_hash"] != record.content_hash:
                body_matches[(record.doc_id, parent_id)] = compare_bodies(text, self.catalog.read_version(parent_id))
                ranked.append((3.0, record.doc_id, parent_id))
        if record.version > 1 and not exact_duplicate and not parent_id:
            for previous in self.catalog.list_versions(record.doc_id):
                if previous["version_id"] == version_id:
                    continue
                previous_meta = previous.get("metadata", {})
                if previous_meta.get("maintenance_gate") == "ready" and previous_meta.get("maintenance_version") == previous["version"]:
                    if (self.candidate_version_ids is not None
                            and (record.doc_id, previous["version_id"]) not in self.candidate_version_ids):
                        break
                    if previous["content_hash"] != record.content_hash:
                        previous_text = document_body(self.catalog.read_version(previous["version_id"]))
                        if _knowledge_fact_text(previous_text) != _knowledge_fact_text(text):
                            ranked.append((3.0, record.doc_id, previous["version_id"]))
                    break

        candidates = []
        seen_bodies = set()
        for _, candidate_doc_id, candidate_id in sorted(
            ranked, key=lambda item: (item[1] != record.doc_id, -item[0], self.catalog.get(item[1]).created_at, item[1], item[2]),
        ):
            # A copy in another document can block publishing, but cannot suppress the version diff.
            if exact_duplicate and candidate_doc_id != record.doc_id:
                continue
            candidate_text = document_body(self.catalog.read_version(candidate_id))
            body = normalized_body(candidate_text)
            if body in seen_bodies:
                continue
            seen_bodies.add(body)
            if candidate_doc_id != record.doc_id or _comparison_value(candidate_text) != _comparison_value(text):
                candidates.append({
                    "candidate_id": candidate_id, "doc_id": candidate_doc_id,
                    "text": candidate_text,
                })
                if len(candidates) == 3:
                    break

        extracted_at = utc_now()
        prepared_conflicts = []
        duplicate = exact_duplicate
        model_candidates = []
        for candidate in candidates:
            other_text = candidate["text"]
            body_match = body_matches.get((candidate["doc_id"], candidate["candidate_id"]))
            changed = (
                _changed_fact_quotes(text, other_text) or changed_quotes(text, other_text)
            ) if body_match and body_match["relation"] == "similar" else None
            if changed:
                prepared_conflicts.append((candidate, [
                    {"subject": title, "predicate": "正文差异", "object": quote,
                     "quote": quote, "_source_chunk": source, "source_section": "正文", "confidence": .85}
                    for quote, source in zip(changed, (text, other_text))
                ]))
            else:
                model_candidates.append(candidate)
        if model_candidates:
            if stage_callback:
                stage_callback("classifying", "发现相似文章，健康 Agent 正在核对", 55)
            results = self.agent.review_knowledge_article(text, model_candidates)
            if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
                raise ValueError("健康 Agent 返回的核对结果格式无效")
            by_id = {item.get("candidate_id"): item for item in results
                     if isinstance(item.get("candidate_id"), str)}
            for candidate in model_candidates:
                result = by_id.get(candidate["candidate_id"], {})
                relation = result.get("relation")
                if relation not in ("none", "duplicate", "contradicts"):
                    raise ValueError("健康 Agent 未完成候选核对")
                other_text = candidate["text"]
                other_article_title = _fixed_format_article_metadata(
                    other_text, candidate["doc_id"], "",
                ).get("knowledge_title", "")
                same_article = _comparison_value(title) == _comparison_value(
                    str(other_article_title).split("_", 1)[-1]
                )
                if relation != "contradicts" and same_article:
                    changed_fact_pair = _changed_fact_quotes(text, other_text)
                    if changed_fact_pair:
                        new_quote, old_quote = changed_fact_pair
                        prepared_conflicts.append((candidate, [
                            {
                                "subject": title, "predicate": "核心事实", "object": new_quote,
                                "quote": new_quote, "_source_chunk": text[:7000],
                                "source_section": _fixed_format_quote_section(text, new_quote) or "核心摘要",
                                "confidence": 0.85,
                            },
                            {
                                "subject": title, "predicate": "核心事实", "object": old_quote,
                                "quote": old_quote, "_source_chunk": other_text,
                                "source_section": _fixed_format_quote_section(other_text, old_quote) or "核心摘要",
                                "confidence": 0.85,
                            },
                        ]))
                        continue
                if relation == "duplicate" and candidate["doc_id"] != record.doc_id:
                    duplicate = True
                if relation != "contradicts":
                    continue
                pair = []
                for side, source in (("new", text[:7000]), ("old", candidate["text"])):
                    subject, predicate, value, quote = (
                        result.get("subject"), result.get("predicate"),
                        result.get(f"{side}_value"), result.get(f"{side}_quote"),
                    )
                    if any(not isinstance(field, str) or not field.strip() for field in (subject, predicate, value, quote)):
                        raise ValueError("健康 Agent 返回的冲突证据不完整")
                    section = _fixed_format_quote_section(source, quote)
                    if quote not in source or _claim_quality_reason({
                        "subject": subject, "predicate": predicate, "object": value, "quote": quote,
                    }):
                        raise ValueError("健康 Agent 返回的冲突证据无法在原文核实")
                    pair.append({
                        "subject": subject, "predicate": predicate, "object": value, "quote": quote,
                        "_source_chunk": source, "source_section": section or "其他", "confidence": 0.85,
                    })
                if all(item["source_section"] != "行业观察" for item in pair) and (
                    _identity_text(pair[0]["object"]) != _identity_text(pair[1]["object"])
                ):
                    prepared_conflicts.append((candidate, pair))

        if stage_callback:
            stage_callback("saving", "正在保存维护结果" if candidates else "本地初筛完成，正在保存", 90)
        claim_ids: set[str] = set()
        for candidate, (new_item, old_item) in prepared_conflicts:
            new = self.store._insert_claim(
                doc_id=record.doc_id, version_id=version_id, chunk_id="article_review",
                item=new_item, extracted_at=extracted_at,
            )
            old = self.store._insert_claim(
                doc_id=candidate["doc_id"], version_id=candidate["candidate_id"], chunk_id="article_review",
                item=old_item, extracted_at=extracted_at,
            )
            claim_ids.add(new.claim_id)
            pair = [new, old]
            other_record = self.catalog.get(candidate["doc_id"])
            if (record.created_at, record.doc_id) < (other_record.created_at, other_record.doc_id):
                pair.reverse()
            self.store._create_review(
                task_type="relation", claim_id=pair[0].claim_id, other_claim_id=pair[1].claim_id,
                proposed_relation="contradicts", effective_at=None, confidence=0.85,
                reason=CONFLICT_REVIEW_REASON,
            )
        self.catalog.update_metadata(record.doc_id, {
            **record.metadata, **metadata, "article_duplicate_version": record.version if duplicate else None,
            "body_match_evidence": [{"document_id": key[0], "version_id": key[1], **value}
                                    for key, value in body_matches.items()],
        }, expected_version=record.version)
        persisted_claim_count = sum(
            claim.version_id == version_id
            for claim in self.store.list_claims(doc_id=record.doc_id, limit=10000)
        )
        self.store.mark_extracted(version_id, persisted_claim_count, extracted_at)
        return {
            "doc_id": record.doc_id, "version_id": version_id, "created": persisted_claim_count,
            "skipped": False, "claim_ids": sorted(claim_ids), "candidate_pairs": len(candidates),
            "pending_reviews": len(prepared_conflicts), "extracted_at": extracted_at,
            "screened_locally": not model_candidates,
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
                if not self._is_comparison_candidate(old):
                    continue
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
        return {"candidate_pairs": len(pairs), "pending_reviews": pending}

    def preflight_knowledge_upload(self, doc_id: str) -> dict[str, Any]:
        """Check a just-uploaded knowledge version without creating a scan run."""
        record = self.catalog.get(doc_id)
        if record.lifecycle != "active":
            raise ClaimExtractionError("待检查文档已删除，不能完成上传预检")
        version_id = f"{doc_id}:v{record.version}"
        body = self.catalog.read_version(version_id)
        body_review_count = recall_body_reviews(self.catalog, self.store, record, body)
        claims = [claim for claim in self.store.list_claims(doc_id=doc_id, limit=10000)
                  if claim.version_id == version_id and claim.lifecycle_status == "active"]
        if not claims and document_body(body).strip():
            raise ClaimExtractionError("没有可用于冲突校验的有效事实声明")

        pairs: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for claim in claims:
            new_text = _claim_comparison_text(claim)
            candidates = []
            for old in self.store.comparison_candidates(claim):
                if (old.claim_id == claim.claim_id or old.doc_id == doc_id
                        or old.document_lifecycle == "deleted" or not self._is_comparison_candidate(old)
                        or not _relation_candidate(claim, old)):
                    continue
                key = tuple(sorted((claim.claim_id, old.claim_id)))
                if key in seen_pairs:
                    continue
                score = _similarity(new_text, _claim_comparison_text(old))
                if score >= 0.12:
                    candidates.append((score, old))
            for score, old in sorted(candidates, key=lambda item: (-item[0], item[1].claim_id))[:5]:
                key = tuple(sorted((claim.claim_id, old.claim_id)))
                seen_pairs.add(key)
                pairs.append({
                    "pair_id": f"preflight_{len(pairs) + 1}",
                    "candidate_score": round(score, 4),
                    "new": self._claim_payload(claim),
                    "existing": self._claim_payload(old),
                })
        _pending, uncertain = self._classify_pairs(pairs, allow_supersession=False)
        for claim_id, reason in uncertain.items():
            pair = next(pair for pair in pairs if pair["new"]["claim_id"] == claim_id)
            self.store._create_review(
                task_type="relation", claim_id=claim_id, other_claim_id=pair["existing"]["claim_id"],
                proposed_relation="needs_review", effective_at=None, confidence=0.0, reason=reason,
            )
        current = self.catalog.get(doc_id)
        if current.version != record.version or current.lifecycle != "active":
            raise ConcurrentModificationError("预检过程中上传版本已变化，请重新提交检查")
        pending_details = self.store.pending_review_details(limit=100000, version_id=version_id)
        pending_count = len(pending_details)
        duplicate = current.metadata.get("article_duplicate_version") == record.version
        decision = "pending_review" if pending_count else "duplicate" if duplicate else "clear"
        from .workflow import _document_labels
        from .knowledge_health import HEALTH_SCAN_REVISION

        labels, _, pending_details = _document_labels(
            self.store, doc_id, "upload_preflight", {**current.metadata, "version": record.version},
        )
        metadata = {
            **current.metadata,
            "upload_preflight_version": record.version,
            "upload_preflight_status": decision,
            "upload_preflight_at": utc_now(),
            "upload_preflight_candidate_pairs": len(pairs),
            "upload_preflight_body_reviews": body_review_count,
            "maintenance_version": record.version,
            "maintenance_attempted_version": record.version,
            "maintenance_health_revision": HEALTH_SCAN_REVISION,
            "maintenance_scanned_at": utc_now(),
            "maintenance_run_id": None,
            "maintenance_labels": labels,
            "maintenance_gate": "pending_review" if pending_count else "blocked" if "duplicate" in labels else "ready",
            "maintenance_status": "pending_review" if pending_count else "duplicate" if "duplicate" in labels else "normal",
            "pending_review_count": pending_count,
        }
        metadata.pop("maintenance_needs_scan", None)
        metadata.pop("maintenance_error", None)
        changes = {key: value for key, value in metadata.items() if current.metadata.get(key) != value or key not in current.metadata}
        self.catalog.update_metadata(doc_id, changes, expected_version=record.version, merge=True,
                                     remove=("maintenance_needs_scan", "maintenance_error"))
        return {
            "status": "completed",
            "document_id": doc_id,
            "version_id": version_id,
            "claim_count": len(claims),
            "candidate_pairs": len(pairs),
            "pending_review_count": pending_count,
            "body_review_count": body_review_count,
            "decision": decision,
            "duplicate": duplicate,
            "scan_run_id": None,
        }

    def _classify_pairs(self, pairs: list[dict[str, Any]], *, allow_supersession: bool = True) -> tuple[int, dict[str, str]]:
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
            if allow_supersession and relation == "supersedes" and explicit and confidence >= 0.9 and effective_at:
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
                    confidence=float(confidence),
                    reason=(CONFLICT_REVIEW_REASON if relation == "contradicts" else reason or "检测到可能的事实更替，需要确认生效时间"),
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
            else:
                # Uncertain similarity is retained as evidence only when the
                # model identifies a real contradiction. Other unresolved
                # candidates are not promoted to individual human tasks.
                continue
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
            "source_section": claim.source_section,
            "claim_type": claim.claim_type,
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
