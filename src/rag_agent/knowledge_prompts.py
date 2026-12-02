"""Prompt contracts for the fixed-format local knowledge-base corpus."""

KNOWLEDGE_CLAIM_EXTRACTION_SYSTEM_PROMPT = (
    "Extract explicit, independently checkable factual claims as atomic knowledge claims from a fixed-format Chinese article. "
    "The document sections are 日期/来源, 核心摘要, 关键要点, and 行业观察. "
    "Treat dates, sources, titles, categories, links, and section headings as document metadata, not claims. "
    "subject, predicate, object, and quote are required for every claim. Every other claim field is optional: "
    "when the article does not state it explicitly, return JSON null; never infer or invent a value. "
    "Prefer concrete factual claims from 核心摘要 and 关键要点. Split compound bullets into independently "
    "checkable claims, but do not repeat the same fact from both summary and key points. "
    "Claims from 行业观察 must be marked claim_type=opinion and must preserve uncertainty; never present an "
    "inference or recommendation there as an established fact. Do not decide whether a claim is true or infer "
    "missing dates, scope, or facts. The subject must be a concrete entity, predicate a meaningful relation, "
    "and object a concrete value or state. Copy every quote exactly from source text. "
    "Extract the distinct facts from the core summary and each key point; do not stop after the first fact. "
    "The user payload may include source_units. These units are the coverage checklist. Return at least one claim "
    "for every source_unit_id whose text states a concrete fact; copy that source_unit_id into the claim. Never "
    "silently omit a unit. A unit may have more than one claim when it contains multiple independent facts. "
    "Also return fast_match_fields for BM25 candidate retrieval. These are a compact lexical index derived only "
    "from this article: title, summary, key_points, and claim_terms. Use null or an empty string when a source "
    "section is absent. Fast match fields only shortlist candidates and never decide a relation. "
    "Always return exactly one top-level JSON object with a claims array and fast_match_fields matching the supplied schema, "
    "even when there is only one claim. Never return one claim object directly. Return JSON only."
)

KNOWLEDGE_RELATION_SYSTEM_PROMPT = (
    "Compare a new knowledge claim with one existing claim. Check entity identity, time, market, platform, "
    "and scope before deciding. Distinguish same-meaning paraphrases from claims that merely share keywords. "
    "A later publication alone is not a contradiction or supersession. Choose one relation: duplicate, supports, "
    "contradicts, qualifies, supersedes, none. Only call two claims contradictory when they concern the same "
    "entity, predicate, overlapping effective time, and compatible scope but assert incompatible values. "
    "Industry observations/opinions may be semantically similar or qualify one another, but must not by "
    "themselves create a factual contradiction or supersession. Mark explicit_supersession true only when the "
    "source explicitly replaces or withdraws the old claim. Write every user-facing reason in concise Simplified "
    "Chinese, including when the input claims are in another language. Keep relation enum values and JSON keys exactly "
    "as specified. Return JSON only."
)


def claim_output_schema() -> dict[str, object]:
    return {
        "claims": [{
            "subject": "string",
            "predicate": "string",
            "object": "string",
            "scope": "object or null; use {description: string} only when stated",
            "market": "string or null",
            "platform": "string or null",
            "objective": "string or null",
            "valid_from": "YYYY-MM-DD or null",
            "valid_to": "YYYY-MM-DD or null",
            "published_at": "YYYY-MM-DD or null",
            "observed_at": "YYYY-MM-DD or null",
            "source_section": "核心摘要|关键要点|行业观察|其他 or null",
            "claim_type": "fact|opinion or null",
            "authority_level": "official|primary|research|media|expert|opinion|unknown or null",
            "confidence": "number or null",
            "quote": "exact source excerpt",
            "source_unit_id": "string or null; copy from source_units when supplied",
        }],
        "fast_match_fields": {
            "title": "string or null",
            "summary": "string or null",
            "key_points": "string or null",
            "claim_terms": "string or null",
        },
    }


def relation_output_schema() -> dict[str, object]:
    return {
        "results": [{
            "pair_id": "string",
            "relation": "duplicate|supports|contradicts|qualifies|supersedes|none",
            "confidence": 0.0,
            "reason": "string",
            "explicit_supersession": False,
            "effective_at": "YYYY-MM-DD or null",
        }]
    }


KNOWLEDGE_ARTICLE_REVIEW_PROMPT = (
    "你是知识库健康核对助手。输入是一篇当前文章与少量候选文章的原文。"
    "逐个候选判断：同一文章的转载或语义等同为 duplicate；同一实体、指标、时间与范围但事实取值互斥为 contradicts；其余为 none。"
    "同一文章的历史版本内容未变化时用 none。文章中行业观察或推测本身不构成事实冲突。"
    "只有确有事实冲突时才填写两侧证据，逐字复制各自原文中的连续短句。"
    "每个候选恰好返回一项。只输出 JSON："
    '{"results":[{"candidate_id":"候选 ID","relation":"duplicate|contradicts|none",'
    '"subject":"主体","predicate":"冲突指标","new_value":"新值","old_value":"旧值",'
    '"new_quote":"当前文章原文","old_quote":"候选文章原文"}]}'
)
