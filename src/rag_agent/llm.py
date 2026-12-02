from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .knowledge_prompts import (
    KNOWLEDGE_ARTICLE_REVIEW_PROMPT,
    KNOWLEDGE_CLAIM_EXTRACTION_SYSTEM_PROMPT,
    KNOWLEDGE_RELATION_SYSTEM_PROMPT,
    claim_output_schema,
    relation_output_schema,
)


class ModelConfigurationError(RuntimeError):
    pass


class ModelRequestError(RuntimeError):
    pass


def load_env_file(path: str | Path | None) -> None:
    """Load simple KEY=VALUE entries without overwriting the process environment."""

    if path is None:
        return
    env_path = Path(path).expanduser()
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        key, separator, value = stripped.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


@dataclass(frozen=True)
class ModelSettings:
    base_url: str
    api_key: str
    model: str
    wire_api: str = "auto"
    timeout_seconds: int = 90
    extract_model: str | None = None
    review_model: str | None = None
    extract_max_tokens: int = 1600
    review_max_tokens: int = 1800
    extract_timeout_seconds: int = 30

    @classmethod
    def from_environment(cls, env_file: str | Path | None = ".env") -> "ModelSettings":
        load_env_file(env_file)
        missing = [
            name for name in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL")
            if not os.environ.get(name)
        ]
        if missing:
            raise ModelConfigurationError(
                "missing model configuration: " + ", ".join(missing)
            )
        model = os.environ["OPENAI_MODEL"]

        def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
            try:
                value = int(os.environ.get(name, str(default)))
            except ValueError:
                value = default
            return max(minimum, min(maximum, value))

        return cls(
            base_url=os.environ["OPENAI_BASE_URL"].rstrip("/"),
            api_key=os.environ["OPENAI_API_KEY"],
            model=model,
            wire_api=os.environ.get("OPENAI_WIRE_API", "auto").strip().casefold(),
            timeout_seconds=env_int("OPENAI_TIMEOUT_SECONDS", 90, 10, 600),
            extract_model=os.environ.get("OPENAI_EXTRACT_MODEL") or model,
            review_model=os.environ.get("OPENAI_REVIEW_MODEL") or model,
            extract_max_tokens=env_int("OPENAI_EXTRACT_MAX_TOKENS", 1600, 400, 8000),
            review_max_tokens=env_int("OPENAI_REVIEW_MAX_TOKENS", 1800, 400, 8000),
            extract_timeout_seconds=env_int("OPENAI_EXTRACT_TIMEOUT_SECONDS", 30, 30, 30),
        )


class OpenAICompatibleClient:
    """Small stdlib client for OpenAI-compatible chat-completions APIs."""

    def __init__(self, settings: ModelSettings) -> None:
        self.settings = settings

    @classmethod
    def from_environment(cls, env_file: str | Path | None = ".env") -> "OpenAICompatibleClient":
        return cls(ModelSettings.from_environment(env_file))

    def _endpoint(self, wire_api: str | None = None) -> str:
        base = self.settings.base_url
        if (wire_api or self._wire_api()) == "responses":
            if base.endswith("/responses"):
                return base
            if base.endswith("/v1"):
                return base + "/responses"
            return base + "/v1/responses"
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def _wire_api(self, model: str | None = None) -> str:
        configured = self.settings.wire_api
        if configured in {"responses", "chat", "chat_completions", "chat-completions"}:
            return "responses" if configured == "responses" else "chat_completions"
        selected_model = model or self.settings.model
        return "responses" if selected_model.casefold().startswith(("gpt-5", "gpt-6")) else "chat_completions"

    @staticmethod
    def _responses_input(system: str, user: str) -> list[dict[str, Any]]:
        return [
            {"role": "system", "content": [{"type": "input_text", "text": system}]},
            {"role": "user", "content": [{"type": "input_text", "text": user}]},
        ]

    def complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 3000,
        model_name: str | None = None,
        request_timeout_seconds: int | None = None,
    ) -> str:
        selected_model = model_name or self.settings.model
        model = selected_model.casefold()
        wire_api = self._wire_api(selected_model)
        endpoint = self._endpoint(wire_api)
        if wire_api == "responses":
            request_body: dict[str, Any] = {
                "model": selected_model,
                "input": self._responses_input(system, user),
                "max_output_tokens": max_tokens,
                "stream": True,
                "store": False,
                "text": {"format": {"type": "json_object"}},
            }
        else:
            request_body = {
                "model": selected_model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
            if model.startswith(("gpt-5", "gpt-6")):
                request_body["max_completion_tokens"] = max_tokens
            else:
                request_body["temperature"] = 0
                request_body["max_tokens"] = max_tokens
            if model.startswith("deepseek"):
                # DeepSeek may spend a short request's entire budget on reasoning,
                # leaving message.content empty instead of returning the JSON result.
                request_body["thinking"] = {"type": "disabled"}
        body = json.dumps(request_body).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {self.settings.api_key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if wire_api == "responses" else "application/json",
                "User-Agent": "rag-agent-maintenance/0.1",
            },
            method="POST",
        )
        try:
            request_timeout = request_timeout_seconds or self.settings.timeout_seconds
            with urllib.request.urlopen(request, timeout=request_timeout) as response:
                if wire_api == "responses":
                    return self._read_responses_stream(response)
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = self._http_error_detail(exc)
            raise ModelRequestError(f"model endpoint {endpoint} returned HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            request_timeout = request_timeout_seconds or self.settings.timeout_seconds
            reason = exc.reason
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).casefold():
                raise ModelRequestError(f"model endpoint request timed out after {request_timeout} seconds") from None
            raise ModelRequestError(f"model endpoint connection failed: {exc.reason}") from None
        except TimeoutError:
            request_timeout = request_timeout_seconds or self.settings.timeout_seconds
            raise ModelRequestError(f"model endpoint request timed out after {request_timeout} seconds") from None
        except json.JSONDecodeError:
            raise ModelRequestError("invalid model response: response body is not valid JSON") from None
        if wire_api == "responses":
            content = payload.get("output_text")
            if not isinstance(content, str):
                output = payload.get("output")
                if isinstance(output, list):
                    parts = []
                    for item in output:
                        for content_item in item.get("content", []) if isinstance(item, dict) else []:
                            if isinstance(content_item, dict) and isinstance(content_item.get("text"), str):
                                parts.append(content_item["text"])
                    content = "".join(parts)
        else:
            try:
                content = payload["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                content = None
        if not isinstance(content, str):
            raise ModelRequestError("model response did not contain usable response text")
        return content.strip()

    @staticmethod
    def _read_responses_stream(response: Any) -> str:
        """Read the provider's Server-Sent Events response into plain text."""

        deltas: list[str] = []
        completed_text: str | None = None
        completed_error: str | None = None
        for raw_line in response:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue
            event_type = event.get("type")
            if event_type == "response.output_text.delta" and isinstance(event.get("delta"), str):
                deltas.append(event["delta"])
            elif event_type == "response.output_text.done" and isinstance(event.get("text"), str):
                completed_text = event["text"]
            elif event_type == "response.completed":
                response_data = event.get("response") or {}
                error = response_data.get("error") if isinstance(response_data, dict) else None
                if error:
                    completed_error = str(error.get("message") if isinstance(error, dict) else error)
        content = completed_text or "".join(deltas)
        if not content:
            if completed_error:
                raise ModelRequestError(f"model response completed with an error: {completed_error[:300]}")
            raise ModelRequestError("model stream did not contain response text")
        return content.strip()

    def _http_error_detail(self, error: urllib.error.HTTPError) -> str:
        raw = error.read(2048).decode("utf-8", "replace").strip()
        if not raw:
            return "empty error response"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            detail = re.sub(r"<[^>]*>", " ", raw)
            detail = re.sub(r"\s+", " ", detail).strip()
        else:
            if isinstance(payload, dict):
                error_value = payload.get("error", payload)
                if isinstance(error_value, dict):
                    detail = str(error_value.get("message") or error_value.get("code") or error_value)
                else:
                    detail = str(error_value)
            else:
                detail = str(payload)
        if self.settings.api_key:
            detail = detail.replace(self.settings.api_key, "[REDACTED]")
        detail = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [REDACTED]", detail)
        detail = re.sub(r"\s+", " ", detail).strip()
        return detail[:300] or "unspecified provider error"

    @staticmethod
    def _json_object(text: str) -> dict[str, Any]:
        candidate = text.strip()
        if candidate.startswith("```"):
            candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.I)
        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", candidate):
            try:
                parsed, _ = decoder.raw_decode(candidate[match.start():])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        excerpt = candidate[:240].replace("\n", "\\n")
        raise ModelRequestError(f"model response did not contain a JSON object: {excerpt!r}")

    def test_connection(self) -> str:
        result = self.complete(
            "Return only the exact JSON object requested by the user.",
            'Return {"ok":true}.',
            max_tokens=30,
        )
        parsed = self._json_object(result)
        if parsed.get("ok") is not True:
            raise ModelRequestError("model connection check returned an unexpected result")
        return result

    def extract_claim_bundle(
        self, chunk: str, metadata: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        user = json.dumps({
            "output_schema": claim_output_schema(),
            "document_metadata": metadata,
            "source_text": chunk,
        }, ensure_ascii=False)
        parsed = self._json_object(self.complete(
            KNOWLEDGE_CLAIM_EXTRACTION_SYSTEM_PROMPT,
            user,
            max_tokens=self.settings.extract_max_tokens,
            model_name=self.settings.extract_model,
            request_timeout_seconds=min(self.settings.extract_timeout_seconds, 30),
        ))
        claims = parsed.get("claims")
        if isinstance(claims, list):
            items = claims
        elif all(isinstance(parsed.get(field), str) for field in ("subject", "predicate", "object", "quote")):
            # Some compatible providers return the one requested claim directly
            # instead of wrapping it in {"claims": [...]}.
            items = [parsed]
        else:
            raise ModelRequestError("claim extraction response has neither a claims array nor one valid claim")
        normalized = [
            normalized for item in items
            if isinstance(item, dict)
            and (normalized := self._normalize_claim_output(item, chunk)) is not None
        ]
        fast_raw = parsed.get("fast_match_fields")
        fast_fields = {
            key: str(fast_raw.get(key) or "").strip()
            for key in ("title", "summary", "key_points", "claim_terms")
        } if isinstance(fast_raw, dict) else {}
        return normalized, fast_fields

    def extract_claims(self, chunk: str, metadata: dict[str, Any]) -> list[dict[str, Any]]:
        claims, _fast_fields = self.extract_claim_bundle(chunk, metadata)
        return claims

    @staticmethod
    def _normalize_claim_output(item: dict[str, Any], source_text: str) -> dict[str, Any] | None:
        required = ("subject", "predicate", "object", "quote")
        if any(not isinstance(item.get(field), str) or not item[field].strip() for field in required):
            return None
        if item["quote"] not in source_text:
            return None
        normalized = dict(item)
        normalized["subject"] = item["subject"].strip()
        normalized["predicate"] = item["predicate"].strip()
        normalized["object"] = item["object"].strip()
        normalized["quote"] = item["quote"].strip()
        if not isinstance(item.get("source_unit_id"), str) or not item["source_unit_id"].strip():
            normalized["source_unit_id"] = None
        else:
            normalized["source_unit_id"] = item["source_unit_id"].strip()
        confidence = item.get("confidence", 0.0)
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            confidence = 0.0
        normalized["confidence"] = float(confidence)
        normalized["scope"] = item.get("scope") if isinstance(item.get("scope"), dict) else {}
        for field in ("market", "platform", "objective"):
            if not isinstance(item.get(field), str):
                normalized[field] = None
        for field in ("valid_from", "valid_to", "published_at", "observed_at"):
            value = item.get(field)
            if value in (None, ""):
                normalized[field] = None
                continue
            if not isinstance(value, str):
                normalized[field] = None
                continue
            try:
                normalized[field] = date.fromisoformat(value[:10]).isoformat()
            except ValueError:
                normalized[field] = None
        if normalized.get("valid_from") and normalized.get("valid_to") and normalized["valid_from"] > normalized["valid_to"]:
            normalized["valid_from"] = None
            normalized["valid_to"] = None
        if normalized.get("claim_type") not in {"fact", "opinion"}:
            normalized["claim_type"] = "fact"
        if normalized.get("source_section") not in {"核心摘要", "关键要点", "行业观察", "其他"}:
            normalized["source_section"] = "其他"
        if normalized.get("authority_level") not in {"official", "primary", "research", "media", "expert", "opinion", "unknown"}:
            normalized["authority_level"] = "unknown"
        return normalized

    def classify_relations(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not pairs:
            return []
        user = json.dumps({
            "pairs": pairs,
            "output_schema": relation_output_schema(),
        }, ensure_ascii=False)
        parsed = None
        for attempt in range(3):
            try:
                parsed = self._json_object(self.complete(
                    KNOWLEDGE_RELATION_SYSTEM_PROMPT,
                    user,
                    max_tokens=self.settings.review_max_tokens,
                    model_name=self.settings.review_model,
                ))
                break
            except ModelRequestError:
                if attempt == 2:
                    raise
                time.sleep(0.8 * (attempt + 1))
        assert parsed is not None
        results = parsed.get("results")
        if not isinstance(results, list):
            raise ModelRequestError("relation classification response has no results array")
        return [item for item in results if isinstance(item, dict)]

    def review_knowledge_article(self, text: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = self._json_object(self.complete(
            KNOWLEDGE_ARTICLE_REVIEW_PROMPT,
            json.dumps({"article": text, "candidates": candidates}, ensure_ascii=False),
            max_tokens=1200,
            model_name=self.settings.review_model,
            request_timeout_seconds=min(25, self.settings.timeout_seconds),
        )).get("results")
        if not isinstance(result, list):
            raise ModelRequestError("知识库健康核对未返回候选结果")
        return result
