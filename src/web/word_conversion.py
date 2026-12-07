"""Identify Word containers and normalize legacy uploads without changing originals."""

from __future__ import annotations

import io
import os
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import olefile

_CONVERSION_LOCK = threading.Lock()
_TIMEOUT_SECONDS = 120
_OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_DOCUMENT_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "application/vnd.ms-word.document.main+xml",
}


class WordConversionError(ValueError):
    """A user-readable format or conversion failure."""


def word_format(content: bytes) -> str:
    """Return doc/docx from container contents, never from the upload suffix."""
    if content.startswith(_OLE_MAGIC):
        try:
            with olefile.OleFileIO(io.BytesIO(content)) as document:
                if document.exists("EncryptedPackage") or document.exists("EncryptionInfo"):
                    raise WordConversionError("Word 文件受密码保护，请解除密码后重新上传")
                if not document.exists("WordDocument"):
                    raise WordConversionError("文件是 OLE 容器，但内容不是支持的 Word 文档")
                header = document.openstream("WordDocument").read(32)
                if len(header) < 32 or struct.unpack_from("<H", header)[0] != 0xA5EC:
                    raise WordConversionError("旧版 DOC 文档结构损坏，无法解析")
                flags = struct.unpack_from("<H", header, 10)[0]
                if flags & (0x0100 | 0x8000):
                    raise WordConversionError("Word 文件受密码保护，请解除密码后重新上传")
                table = "1Table" if flags & 0x0200 else "0Table"
                if struct.unpack_from("<H", header, 2)[0] >= 0x00C1 and not document.exists(table):
                    raise WordConversionError("旧版 DOC 缺少正文表，文件可能已损坏")
                return "doc"
        except WordConversionError:
            raise
        except (OSError, ValueError, struct.error) as exc:
            raise WordConversionError("旧版 DOC 容器损坏，无法解析") from exc
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as document:
            names = set(document.namelist())
            if not {"[Content_Types].xml", "word/document.xml"} <= names:
                raise WordConversionError("文件是 ZIP 容器，但内容不是 DOCX Word 文档")
            if sum(item.file_size for item in document.infolist()) > 200 * 1024 * 1024:
                raise WordConversionError("DOCX 解压后内容过大，无法解析")
            if any(item.flag_bits & 1 for item in document.infolist()):
                raise WordConversionError("Word 文件受密码保护，请解除密码后重新上传")
            types = ElementTree.fromstring(document.read("[Content_Types].xml"))
            if not any(item.get("PartName") == "/word/document.xml"
                       and item.get("ContentType") in _DOCUMENT_TYPES for item in types):
                raise WordConversionError("DOCX 正文类型无效或不是支持的 Word 文档")
            body = ElementTree.fromstring(document.read("word/document.xml"))
            if body.tag not in {
                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}document",
                "{http://purl.oclc.org/ooxml/wordprocessingml/main}document",
            }:
                raise WordConversionError("DOCX 正文结构无效，文件可能已损坏")
            return "docx"
    except WordConversionError:
        raise
    except (zipfile.BadZipFile, OSError, KeyError, ElementTree.ParseError, RuntimeError, ValueError) as exc:
        raise WordConversionError("文件不是有效的 DOC/DOCX，或 Word 文档已损坏") from exc


def soffice_command() -> str:
    configured = os.environ.get("SOFFICE_CMD", "").strip()
    candidates = [configured] if configured else ["soffice", "libreoffice"]
    if not configured and os.name == "nt":
        candidates += [str(Path(os.environ.get(variable, default)) / "LibreOffice/program/soffice.exe")
                       for variable, default in (("ProgramFiles", "C:/Program Files"),
                                                 ("ProgramFiles(x86)", "C:/Program Files (x86)"))]
        if os.environ.get("LOCALAPPDATA"):
            candidates.append(str(Path(os.environ["LOCALAPPDATA"]) / "DocFlow/LibreOffice/program/soffice.exe"))
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    raise WordConversionError("旧版 DOC 自动转换需要 LibreOffice；请安装后重试，或通过 SOFFICE_CMD 指定 soffice 路径")


def _convert_legacy(content: bytes) -> bytes:
    command = soffice_command()
    with _CONVERSION_LOCK, tempfile.TemporaryDirectory(prefix="docflow-word-") as directory:
        root = Path(directory)
        source = root / "source.doc"
        source.write_bytes(content)
        output = root / "converted"
        output.mkdir()
        profile = root / "profile"
        (profile / "user").mkdir(parents=True)
        (profile / "user/registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
            '</item></oor:items>', encoding="utf-8",
        )
        args = [command, f"-env:UserInstallation={profile.as_uri()}", "--headless", "--nologo",
                "--nodefault", "--norestore", "--convert-to", "docx:Office Open XML Text",
                "--outdir", str(output), str(source)]
        try:
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=os.name != "nt",
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except OSError as exc:
            raise WordConversionError("无法启动 LibreOffice，请检查安装和 SOFFICE_CMD 路径") from exc
        try:
            process.communicate(timeout=_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.kill()
            process.communicate()
            raise WordConversionError("旧版 DOC 转换超时（120 秒），请检查文件后重试") from exc
        converted = output / "source.docx"
        if process.returncode or not converted.is_file():
            raise WordConversionError("旧版 DOC 转换失败，文件可能损坏或受密码保护，请确认可正常打开后重试")
        result = converted.read_bytes()
        if word_format(result) != "docx":
            raise WordConversionError("旧版 DOC 转换未生成有效的 DOCX，请检查文件后重试")
        return result


def word_markdown(content: bytes) -> str:
    from markitdown import MarkItDown, StreamInfo

    normalized = _convert_legacy(content) if word_format(content) == "doc" else content
    with zipfile.ZipFile(io.BytesIO(normalized)) as document:
        body = ElementTree.fromstring(document.read("word/document.xml"))
        has_text = any(element.tag.rsplit("}", 1)[-1] == "t" and (element.text or "").strip()
                       for element in body.iter())
    if not has_text:
        raise WordConversionError("Word 没有可读取的文本；扫描图片型 Word 需要先做 OCR")
    try:
        text = MarkItDown().convert_stream(
            io.BytesIO(normalized), stream_info=StreamInfo(extension=".docx"),
        ).text_content.strip()
    except Exception as exc:
        raise WordConversionError("Word 正文解析失败，文件可能已损坏，请确认可正常打开后重试") from exc
    if not text:
        raise WordConversionError("Word 没有可读取的文本；扫描图片型 Word 需要先做 OCR")
    return text
