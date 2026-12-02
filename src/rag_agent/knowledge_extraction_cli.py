"""Interactive command-line runner for real knowledge-claim extraction tests."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .knowledge_extraction import extract_article_claims
from .llm import (
    ModelConfigurationError,
    ModelSettings,
    OpenAICompatibleClient,
    load_env_file,
)


def _client_from_environment(env_file: Path) -> OpenAICompatibleClient:
    load_env_file(env_file)
    settings = ModelSettings.from_environment(env_file)
    base_url = os.environ.get("DOCFLOW_PDF_LLM_BASE_URL", "").strip() or settings.base_url
    api_key = os.environ.get("DOCFLOW_PDF_LLM_API_KEY", "").strip() or settings.api_key
    model = (
        os.environ.get("DOCFLOW_PDF_LLM_MODEL", "").strip()
        or settings.extract_model
        or "deepseek-flash"
    )
    wire_api = os.environ.get("DOCFLOW_PDF_LLM_WIRE_API", "").strip()
    if not wire_api:
        wire_api = "chat_completions" if model.casefold().startswith("deepseek") else settings.wire_api
    try:
        timeout = int(os.environ.get("DOCFLOW_PDF_LLM_TIMEOUT_SECONDS", "60"))
    except ValueError:
        timeout = 60
    timeout = max(30, min(timeout, 60))
    return OpenAICompatibleClient(ModelSettings(
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        model=model,
        wire_api=wire_api,
        timeout_seconds=timeout,
        extract_model=model,
        review_model=model,
        extract_max_tokens=settings.extract_max_tokens,
        review_max_tokens=settings.review_max_tokens,
        extract_timeout_seconds=timeout,
    ))


def _format_value(value: object) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None or value == "":
        return "null"
    return str(value)


def _print_result(result: dict[str, object]) -> None:
    coverage = float(result["core_coverage"])
    field_coverage = float(result["schema_field_coverage"])
    print(f"\n文件：{result['filename']}")
    print(f"模型：{result['model']}")
    print(f"耗时：{result.get('elapsed_seconds', '未知')} 秒")
    print(
        f"核心单元覆盖：{result['core_units_covered']}/{result['core_units_total']} "
        f"({coverage:.0%}) | 声明 schema 字段键覆盖：{field_coverage:.0%}"
    )
    claims = result["claims"]
    assert isinstance(claims, list)
    for index, claim in enumerate(claims, 1):
        assert isinstance(claim, dict)
        print(f"\n[{index}] {claim.get('source_unit_id', '')} | {claim.get('source_section') or '章节未知'}")
        print(f"主体：{_format_value(claim.get('subject'))}")
        print(f"关系：{_format_value(claim.get('predicate'))}")
        print(f"对象：{_format_value(claim.get('object'))}")
        print(f"原文引句：{_format_value(claim.get('quote'))}")
        extra = {
            key: value for key, value in claim.items()
            if key not in {"subject", "predicate", "object", "quote", "source_unit_id"}
            and value not in (None, "", {}, [])
        }
        if extra:
            print("补充字段：" + _format_value(extra))

    errors = result["errors"]
    assert isinstance(errors, list)
    if errors:
        print("\n未覆盖单元 / 请求错误：")
        for item in errors:
            assert isinstance(item, dict)
            print(f"- {item.get('source_unit_id')}: {item.get('error')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rag-knowledge-extract-test",
        description="用真实 DeepSeek 请求测试一篇固定格式知识库 Markdown 的声明抽取。",
    )
    parser.add_argument("path", nargs="?", type=Path, help="Markdown 文件路径；省略后交互输入")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="模型配置文件，默认 .env")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = args.path
    if path is None:
        try:
            value = input("请输入 Markdown 文档路径（输入 q 退出）：").strip()
        except EOFError:
            print("未收到文件路径。", file=sys.stderr)
            return 2
        if value.casefold() in {"q", "quit", "exit"}:
            return 0
        if not value:
            print("文件路径不能为空。", file=sys.stderr)
            return 2
        path = Path(value)

    path = path.expanduser().resolve()
    if path.suffix.casefold() != ".md":
        print("仅支持 .md 文件。", file=sys.stderr)
        return 2
    if not path.is_file():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 2

    try:
        text = path.read_text(encoding="utf-8-sig")
        client = _client_from_environment(args.env_file)
        print(f"正在向 {client.settings.model} 发送真实抽取请求：{path}", flush=True)
        started = time.monotonic()
        result = extract_article_claims(
            client,
            text,
            path.name,
            progress_callback=lambda message: print(message, flush=True),
        )
        result["elapsed_seconds"] = round(time.monotonic() - started, 2)
    except (OSError, UnicodeError, ModelConfigurationError) as exc:
        print(f"无法开始抽取：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"抽取失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    _print_result(result)
    return 0 if float(result["core_coverage"]) >= 0.8 and float(result["schema_field_coverage"]) >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
