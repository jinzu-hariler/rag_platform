"""Media-level extraction contract, evidence checks and delivery fields."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


MEDIA_EXTRACTION_PROMPT_FILE = "long_text_99026681-D7DC-4680-8BC5-235984497F05.txt"
MEDIA_INFO_FIELDS = (
    "media", "Group", "media type", "publisher_type", "interest", "Brand match",
    "region", "Demographics", "Currency", "Discount", "description", "shelf_status",
    "website", "domain", "featured_industry", "featured_brands", "remark",
)
NULL_MEDIA_FIELDS = {"Discount", "shelf_status", "featured_brands"}


def media_extraction_instructions() -> str:
    path = Path(__file__).resolve().parents[2] / "resources" / MEDIA_EXTRACTION_PROMPT_FILE
    reference = path.read_text(encoding="utf-8")
    section = re.search(r"^### 媒体信息表\s*\n(.*?)(?=^### |\Z)", reference, re.MULTILINE | re.DOTALL)
    return (
        "\nAlso return media_fields as an array of {field,value,evidence} for the media_info contract below. "
        "These facts describe the whole media entity, never an individual placement. "
        "Use exactly the contract field names. Every non-empty value needs an exact quote from the source; "
        "omit unsupported fields. Keep the required-null fields absent. domain is derived by the application "
        "from a verified website, so do not extract domain. Do not copy a placement's region, currency, "
        "audience, discount or restrictions into media_fields without explicit media-wide evidence. "
        "These rules define field semantics, not a different response structure.\n"
        + (section.group(1).strip() if section else ", ".join(MEDIA_INFO_FIELDS))
    )


def root_domain(hostname: str) -> str:
    host = hostname.casefold().strip(".")
    pieces = host.split(".")
    multipart_suffixes = {
        "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "org.au", "co.nz",
        "com.br", "com.cn", "com.sg", "co.jp", "co.in",
    }
    if len(pieces) >= 3 and ".".join(pieces[-2:]) in multipart_suffixes:
        return ".".join(pieces[-3:])
    return ".".join(pieces[-2:]) if len(pieces) >= 2 else host


def validated_media_fields(items: Any, source_text: str) -> list[dict[str, str]]:
    source = re.sub(r"\s+", " ", source_text).strip().casefold()
    result = []
    if not isinstance(items, list):
        return result
    for item in items:
        if not isinstance(item, dict):
            continue
        field = item.get("field")
        if not isinstance(field, str):
            continue
        field = re.sub(r"\s+", " ", field).strip()
        if field not in MEDIA_INFO_FIELDS or field in NULL_MEDIA_FIELDS | {"domain"}:
            continue
        value, evidence = item.get("value"), item.get("evidence")
        if not isinstance(value, str) or not isinstance(evidence, str):
            continue
        value = re.sub(r"\s+", " ", value).strip()
        evidence = re.sub(r"\s+", " ", evidence).strip()
        if value.casefold() in {"", "null", "none", "n/a", "unknown"} or not evidence or evidence.casefold() not in source:
            continue
        if field == "Currency":
            value = value.upper()
            if not re.fullmatch(r"[A-Z]{3}", value):
                continue
        if field == "website":
            try:
                host = urlsplit(value if "://" in value else "https://" + value).hostname
            except ValueError:
                continue
            if not host or "." not in host or "@" in value or host.casefold() not in evidence.casefold():
                continue
        result.append({"field": field, "value": value, "evidence": evidence})
    return result


def build_media_info(fields: list[dict[str, Any]], media_name: str | None) -> dict[str, Any]:
    info = dict.fromkeys(MEDIA_INFO_FIELDS)
    for item in fields:
        field = item["field"]
        if field in info and field not in NULL_MEDIA_FIELDS | {"domain"} and info[field] is None:
            info[field] = item["value"]
    info["media"] = media_name or info["media"]
    if info["website"]:
        website = info["website"]
        host = urlsplit(website if "://" in website else "https://" + website).hostname
        if host:
            info["domain"] = root_domain(host)
    return info


def with_media_info(payload: dict[str, Any], media_name: str | None) -> dict[str, Any]:
    """Add the contract to newly created versions of legacy media snapshots."""
    if "media_info" in payload:
        return payload
    return {"media_info": build_media_info([], media_name), **payload}


def validate_media_info(info: Any) -> None:
    if not isinstance(info, dict) or set(info) != set(MEDIA_INFO_FIELDS):
        raise ValueError("media_info 字段不完整或包含未知字段")
    for field, value in info.items():
        if field in NULL_MEDIA_FIELDS:
            if value is not None:
                raise ValueError(f"media_info.{field} 必须为 null")
        elif value is not None and (
            not isinstance(value, str) or value.strip().casefold() in {"", "null", "none", "n/a", "unknown"}
        ):
            raise ValueError(f"media_info.{field} 必须为非空字符串或 null")
