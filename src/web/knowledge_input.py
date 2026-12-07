"""Normalize knowledge uploads and retain their original bytes in the database."""

from __future__ import annotations

from pathlib import Path

from web.word_conversion import word_markdown


def knowledge_filename(filename: str) -> str:
    name = Path(filename.replace("\\", "/")).name.strip()
    return str(Path(name).with_suffix(".md")) if Path(name).suffix.casefold() in {".doc", ".docx"} else name


def knowledge_text(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.casefold()
    if suffix in {".md", ".txt"}:
        return content.decode("utf-8-sig", "replace")
    if suffix not in {".doc", ".docx"}:
        raise ValueError("知识库入口支持 MD、TXT、DOC 和 DOCX")
    return word_markdown(content)
