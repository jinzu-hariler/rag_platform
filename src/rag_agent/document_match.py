"""Body-based candidate recall, shared by media and knowledge maintenance."""
from __future__ import annotations

import difflib
import json
import re
import unicodedata


def document_body(text: str) -> str:
    """Read the Markdown payload of knowledge exports without changing originals."""
    if text.lstrip("\ufeff \t\r\n").startswith("{"):
        try:
            payload = json.loads(text.lstrip("\ufeff"))
        except ValueError:
            return text
        if isinstance(payload, dict) and isinstance(payload.get("markdown"), str):
            return payload["markdown"]
    return text


def normalized_body(text: str) -> str:
    # Keep dates, prices, units and table values; ignore presentation whitespace.
    return re.sub(r"[\s#*_`|]+", "", unicodedata.normalize("NFKC", document_body(text)).casefold())


def changed_quotes(left: str, right: str) -> tuple[str, str] | None:
    left, right = document_body(left), document_body(right)
    first = [line.strip() for line in left.splitlines() if line.strip()]
    second = [line.strip() for line in right.splitlines() if line.strip()]
    if not first or not second:
        return None
    for tag, a, b, c, d in difflib.SequenceMatcher(None, first, second, autojunk=False).get_opcodes():
        if tag != "equal":
            return first[a] if a < b else first[max(0, a - 1)], second[c] if c < d else second[max(0, c - 1)]
    return None


def compare_bodies(left: str, right: str) -> dict:
    left, right = document_body(left), document_body(right)
    a, b = normalized_body(left), normalized_body(right)
    if min(len(a), len(b)) < 60:
        return {"score": 0.0, "relation": "insufficient_text", "reason": "有效正文不足，无法可靠比较"}
    # Full overlapping shingles avoid sensitivity to inserted headings/offsets.
    def shingles(value):
        return {value[i:i + 12] for i in range(len(value) - 11)}
    first, second = shingles(a), shingles(b)
    score = len(first & second) / max(1, min(len(first), len(second)))
    same = a == b
    differences = list(difflib.unified_diff(left.splitlines(), right.splitlines(), n=2))[:100] if score >= .35 else []
    return {
        "algorithm": "body-shingles-v1", "score": round(score, 4),
        "relation": "content_duplicate" if same else "similar" if score >= .35 else "independent",
        "reason": "规范正文一致" if same else "正文片段相似，需核对增删及关键值",
        "numeric_difference": sorted(set(re.findall(r"\d+(?:\.\d+)?", left)) ^ set(re.findall(r"\d+(?:\.\d+)?", right))),
        "diff": "\n".join(differences),
    }
