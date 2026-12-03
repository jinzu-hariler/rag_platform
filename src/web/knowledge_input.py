"""Normalize knowledge uploads while retaining the original DOCX source."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path


def knowledge_filename(filename: str) -> str:
    name = Path(filename.replace("\\", "/")).name.strip()
    return str(Path(name).with_suffix(".md")) if Path(name).suffix.casefold() == ".docx" else name


def knowledge_text(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.casefold()
    if suffix in {".md", ".txt"}:
        return content.decode("utf-8-sig", "replace")
    if suffix != ".docx":
        raise ValueError("知识库入口支持 MD、TXT 和 DOCX；旧版 DOC 请先转换为 DOCX 或 MD")
    if content.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        raise ValueError("文件虽以 DOCX 命名，内容实际是旧版 DOC；请用 Word/WPS 另存为真正的 DOCX 或 MD 后上传")
    from markitdown import MarkItDown, StreamInfo

    try:
        text = MarkItDown().convert_stream(
            io.BytesIO(content), stream_info=StreamInfo(extension=".docx"),
        ).text_content.strip()
    except Exception as exc:
        raise ValueError(f"DOCX 转换失败：{exc}") from exc
    if not text:
        raise ValueError("DOCX 没有可读取的文本；扫描图片型 Word 需要先做 OCR")
    return text


def source_path(root: Path, filename: str, digest: str) -> Path:
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("知识库源文件哈希无效")
    name = Path(filename.replace("\\", "/")).name
    if not name or name in {".", ".."}:
        raise ValueError("知识库源文件名无效")
    return root / ".knowledge-sources" / digest / name


def retain_source(root: Path, filename: str, content: bytes) -> dict[str, str]:
    digest = hashlib.sha256(content).hexdigest()
    path = source_path(root, filename, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with path.open("xb") as source:
            source.write(content)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("知识库原件缓存校验失败")
    return {"knowledge_source_filename": path.name, "knowledge_source_sha256": digest}
