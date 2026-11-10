from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
    timeout_seconds: int = 90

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
        return cls(
            base_url=os.environ["OPENAI_BASE_URL"].rstrip("/"),
            api_key=os.environ["OPENAI_API_KEY"],
            model=os.environ["OPENAI_MODEL"],
        )


class OpenAICompatibleClient:
    """Small stdlib client for OpenAI-compatible chat-completions APIs."""

    def __init__(self, settings: ModelSettings) -> None:
        self.settings = settings

    @classmethod
    def from_environment(cls, env_file: str | Path | None = ".env") -> "OpenAICompatibleClient":
        return cls(ModelSettings.from_environment(env_file))

    def _endpoint(self) -> str:
        base = self.settings.base_url
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def complete(self, system: str, user: str, *, max_tokens: int = 3000) -> str:
        model = self.settings.model.casefold()
        request_body: dict[str, Any] = {
            "model": self.settings.model,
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
        body = json.dumps(request_body).encode("utf-8")
        request = urllib.request.Request(
            self._endpoint(),
            data=body,
            headers={
                "Authorization": f"Bearer {self.settings.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = self._http_error_detail(exc)
            raise ModelRequestError(f"model endpoint returned HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise ModelRequestError(f"model endpoint connection failed: {exc.reason}") from None
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise ModelRequestError(f"invalid model response: {type(exc).__name__}") from None
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ModelRequestError("model response did not contain a chat completion") from None
        if not isinstance(content, str):
            raise ModelRequestError("model response content was not text")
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

    def extract_claims(self, chunk: str, metadata: dict[str, Any]) -> list[dict[str, Any]]:
        system = (
            "Extract explicit, independently checkable factual claims from the source. "
            "Do not decide whether they are true. Do not infer missing dates, scope, or facts. "
            "Return each fact once; do not emit both a broad summary and a detailed restatement "
            "of the same fact. Every quote must be copied exactly from the source text. Return JSON only."
        )
        schema = {
            "claims": [{
                "subject": "string",
                "predicate": "string",
                "object": "string",
                "scope": {"description": "string"},
                "market": "string or null",
                "platform": "string or null",
                "objective": "string or null",
                "valid_from": "YYYY-MM-DD or null",
                "valid_to": "YYYY-MM-DD or null",
                "published_at": "YYYY-MM-DD or null",
                "observed_at": "YYYY-MM-DD or null",
                "authority_level": "official|primary|research|media|expert|opinion|unknown",
                "confidence": 0.0,
                "quote": "exact source excerpt",
            }]
        }
        user = json.dumps({
            "output_schema": schema,
            "document_metadata": metadata,
            "source_text": chunk,
        }, ensure_ascii=False)
        parsed = None
        for attempt in range(3):
            try:
                parsed = self._json_object(self.complete(system, user))
                break
            except ModelRequestError:
                if attempt == 2:
                    raise
                time.sleep(0.8 * (attempt + 1))
        assert parsed is not None
        claims = parsed.get("claims")
        if not isinstance(claims, list):
            raise ModelRequestError("claim extraction response has no claims array")
        return [item for item in claims if isinstance(item, dict)]

    def classify_relations(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not pairs:
            return []
        system = (
            "Compare each new claim with one existing claim. Check time and scope before deciding. "
            "A later publication alone is not a contradiction or supersession. Choose one relation: "
            "duplicate, supports, contradicts, qualifies, supersedes, none. "
            "Mark explicit_supersession true only when the source explicitly says the old claim "
            "is replaced or no longer applies. Return JSON only."
        )
        user = json.dumps({
            "pairs": pairs,
            "output_schema": {
                "results": [{
                    "pair_id": "string",
                    "relation": "duplicate|supports|contradicts|qualifies|supersedes|none",
                    "confidence": 0.0,
                    "reason": "string",
                    "explicit_supersession": False,
                    "effective_at": "YYYY-MM-DD or null",
                }]
            },
        }, ensure_ascii=False)
        parsed = None
        for attempt in range(3):
            try:
                parsed = self._json_object(self.complete(system, user, max_tokens=3000))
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
