"""Standalone, model-only extraction for evaluating fixed-format articles.

This module deliberately does not persist claims or participate in catalog,
maintenance, or ingestion workflows. It is used to test extraction quality
against real source documents.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from .knowledge_prompts import claim_output_schema
from .llm import OpenAICompatibleClient
from .maintenance import _fixed_format_article_metadata, _knowledge_core_units


KNOWLEDGE_UNIT_EXTRACTION_PROMPT = """
你是中文知识库事实声明抽取器。输入包含一篇文章中的多个核心事实单元，请逐个处理。

抽取要求：
1. 每个 source_unit_id 恰好返回一条最能代表该单元核心事实的声明。只抽事实，不抽职位、渠道、身份等孤立背景信息。
2. subject 是实施行为或被描述的具体主体；predicate 是明确、具体的关系或行为；object 是该关系对应的取值、结果或状态。三者必须语义完整，不能把原句机械拆成无关字段。
3. 允许 object 保留原文中的限定条件、时间、数量和并列事实，确保声明单独阅读时仍准确。
4. quote 必须是 source_text 中逐字连续的完整原文句子或要点，不得改写、拼接或省略关键限定。
5. 除 subject、predicate、object、quote 外，输出 schema 中的每个键都必须返回。原文或文档元数据没有明确依据时返回 null，不得猜测。source_section、claim_type、authority_level、confidence 也必须按 schema 返回。
6. source_unit_id 原样返回。不要补充单元之外的信息，不要判断声明真伪。

只输出 JSON：{"claims":[{...}]}。不要输出解释或 Markdown。
""".strip()


def extract_article_claims(
    client: OpenAICompatibleClient,
    text: str,
    filename: str,
    *,
    retry_once: bool = True,
    progress_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Extract model-only claims for all source units in one real model request.

    A failed or incomplete model response is reported as missing coverage. No
    fallback claim is synthesized and no database is read or written.
    """

    metadata = _fixed_format_article_metadata(text, filename, filename)
    units = _knowledge_core_units(text)
    expected_fields = set(claim_output_schema()["claims"][0])
    claims: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    field_rows: list[dict[str, Any]] = []
    if not units:
        return {
            "filename": filename, "model": client.settings.extract_model,
            "core_units_total": 0, "core_units_covered": 0, "core_coverage": 1.0,
            "model_claim_count": 0, "claims": [], "schema_field_coverage": 1.0,
            "schema_fields_expected": len(expected_fields), "errors": [],
        }

    request = json.dumps({
        "document_metadata": metadata,
        "source_units": units,
        "source_text": "\n\n".join(
            f"[{unit['source_unit_id']}] {unit['text']}" for unit in units
        ),
        "output_schema": {"claims": [claim_output_schema()["claims"][0]]},
    }, ensure_ascii=False)
    attempts = 2 if retry_once else 1
    response: dict[str, Any] | None = None
    last_error: Exception | None = None
    for attempt in range(attempts):
        if progress_callback:
            progress_callback(
                f"正在请求 DeepSeek 抽取 {len(units)} 个核心单元"
                + ("（重试）" if attempt else "")
            )
        try:
            raw = client.complete(
                KNOWLEDGE_UNIT_EXTRACTION_PROMPT,
                request,
                max_tokens=6000,
                model_name=client.settings.extract_model,
                request_timeout_seconds=min(client.settings.timeout_seconds, 20),
            )
            response = client._json_object(raw)
            break
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.5)
    if response is None:
        errors.extend({
            "source_unit_id": unit["source_unit_id"],
            "error": str(last_error or "model request failed"),
        } for unit in units)
    else:
        rows = response.get("claims")
        if not isinstance(rows, list):
            errors.extend({
                "source_unit_id": unit["source_unit_id"], "error": "missing claims array",
            } for unit in units)
        else:
            units_by_id = {unit["source_unit_id"]: unit for unit in units}
            covered: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                present_fields = expected_fields.intersection(row)
                field_rows.append({"present": len(present_fields), "expected": len(expected_fields)})
                unit_id = row.get("source_unit_id")
                unit = units_by_id.get(unit_id) if isinstance(unit_id, str) else None
                if unit is None or unit_id in covered:
                    continue
                if any(not isinstance(row.get(key), str) or not row[key].strip()
                       for key in ("subject", "predicate", "object", "quote")):
                    continue
                if row["quote"] not in unit["text"]:
                    continue
                claims.append(row)
                covered.add(unit_id)
            errors.extend({
                "source_unit_id": unit["source_unit_id"],
                "error": "no claim with complete core fields and an exact source quote",
            } for unit in units if unit["source_unit_id"] not in covered)

    covered = {claim["source_unit_id"] for claim in claims}
    total_fields = sum(item["expected"] for item in field_rows)
    present_fields = sum(item["present"] for item in field_rows)
    return {
        "filename": filename,
        "model": client.settings.extract_model,
        "core_units_total": len(units),
        "core_units_covered": len(covered),
        "core_coverage": len(covered) / len(units) if units else 1.0,
        "model_claim_count": len(claims),
        "claims": claims,
        "schema_field_coverage": present_fields / total_fields if total_fields else 1.0,
        "schema_fields_expected": len(expected_fields),
        "errors": errors,
    }
