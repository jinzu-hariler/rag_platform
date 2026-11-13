from __future__ import annotations

import io
import json
import urllib.error

import pytest

from rag_agent.llm import ModelRequestError, ModelSettings, OpenAICompatibleClient


def test_json_object_accepts_fenced_or_prefaced_model_output() -> None:
    assert OpenAICompatibleClient._json_object('Here is the result: {"ok":true}') == {"ok": True}
    assert OpenAICompatibleClient._json_object('```json\n{"claims":[]}\n```') == {"claims": []}


def test_json_object_rejects_output_without_object() -> None:
    with pytest.raises(ModelRequestError):
        OpenAICompatibleClient._json_object("No structured response")


def test_gpt6_uses_completion_token_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def fake_urlopen(request: object, timeout: int) -> Response:
        captured.update(json.loads(request.data))
        return Response(b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="secret-test-key",
        model="gpt-6-sol",
        wire_api="chat_completions",
    ))

    assert client.complete("system", "user", max_tokens=120) == '{"ok":true}'
    assert captured["max_completion_tokens"] == 120
    assert "max_tokens" not in captured
    assert "temperature" not in captured


def test_selected_chat_model_is_sent_to_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def fake_urlopen(request: object, timeout: int) -> Response:
        captured.update(json.loads(request.data))
        return Response(b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="secret-test-key",
        model="gpt-6-sol",
        wire_api="chat_completions",
    ))

    assert client.complete("system", "user", max_tokens=120, model_name="gpt-4o-mini") == '{"ok":true}'
    assert captured["model"] == "gpt-4o-mini"
    assert captured["max_tokens"] == 120


def test_deepseek_disables_thinking_for_structured_chat_output(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def fake_urlopen(request: object, timeout: int) -> Response:
        captured.update(json.loads(request.data))
        return Response(b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://api.deepseek.com",
        api_key="secret-test-key",
        model="deepseek-flash",
        wire_api="chat_completions",
    ))

    assert client.complete("system", "user", max_tokens=30) == '{"ok":true}'
    assert captured["thinking"] == {"type": "disabled"}


def test_responses_api_uses_official_wire_format(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class Response(io.BytesIO):
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def fake_urlopen(request: object, timeout: int) -> Response:
        captured["url"] = request.full_url
        captured["accept"] = request.headers.get("Accept")
        captured["user_agent"] = request.get_header("User-agent")
        captured.update(json.loads(request.data))
        return Response(
            b'event: response.output_text.delta\n'
            b'data: {"type":"response.output_text.delta","delta":"{\\"ok\\":"}\n\n'
            b'event: response.output_text.done\n'
            b'data: {"type":"response.output_text.done","text":"{\\"ok\\":true}"}\n\n'
            b'event: response.completed\n'
            b'data: {"type":"response.completed","response":{"error":null}}\n\n'
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example",
        api_key="secret-test-key",
        model="gpt-5.5",
        wire_api="responses",
    ))

    assert client.test_connection() == '{"ok":true}'
    assert captured["url"] == "https://relay.example/v1/responses"
    assert captured["max_output_tokens"] == 30
    assert captured["stream"] is True
    assert captured["store"] is False
    assert captured["accept"] == "text/event-stream"
    assert captured["user_agent"] == "rag-agent-maintenance/0.1"
    assert captured["input"][0]["role"] == "system"
    assert captured["text"]["format"]["type"] == "json_object"
    assert "messages" not in captured


def test_http_error_includes_provider_detail_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "secret-test-key"
    error = urllib.error.HTTPError(
        "https://relay.example/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(b'{"error":{"message":"denied secret-test-key"}}'),
    )

    def fake_urlopen(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key=secret,
        model="gpt-6-sol",
    ))

    with pytest.raises(ModelRequestError) as caught:
        client.complete("system", "user")
    assert "HTTP 403" in str(caught.value)
    assert "denied" in str(caught.value)
    assert secret not in str(caught.value)


def test_extraction_and_review_use_separate_models_and_limits() -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="secret-test-key",
        model="gpt-6-sol",
        extract_model="fast-extract",
        review_model="gpt-6-sol",
        extract_max_tokens=700,
        review_max_tokens=900,
    ))
    calls: list[tuple[str | None, int]] = []

    def fake_complete(system: str, user: str, *, max_tokens: int, model_name: str | None = None) -> str:
        calls.append((model_name, max_tokens))
        if "Extract explicit" in system:
            return '{"claims": []}'
        return '{"results": []}'

    client.complete = fake_complete  # type: ignore[method-assign]
    client.extract_claims("广告投放趋势是短视频。", {})
    client.classify_relations([{
        "pair_id": "pair_1",
        "new": {"claim_id": "new"},
        "existing": {"claim_id": "old"},
    }])

    assert calls == [("fast-extract", 700), ("gpt-6-sol", 900)]
