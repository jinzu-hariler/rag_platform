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


def test_timeout_is_reported_as_request_timeout_not_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError(TimeoutError("socket timed out"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="test-key",
        model="gpt-6-sol",
    ))

    with pytest.raises(ModelRequestError, match="request timed out after 90 seconds"):
        client.complete("system", "user")


def test_claim_extraction_does_not_retry_past_single_request_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="test-key",
        model="gpt-6-sol",
    ))
    calls = 0

    def timeout_complete(*_args: object, **_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        raise ModelRequestError("model endpoint request timed out after 180 seconds")

    client.complete = timeout_complete  # type: ignore[method-assign]
    monkeypatch.setattr("rag_agent.llm.time.sleep", lambda _seconds: None)
    with pytest.raises(ModelRequestError, match="request timed out"):
        client.extract_claims("来源正文。", {})
    assert calls == 1


def test_claim_extraction_uses_thirty_second_single_request_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="test-key",
        model="gpt-6-sol",
        extract_timeout_seconds=240,
    ))
    calls: list[int | None] = []

    def fake_complete(
        _system: str,
        _user: str,
        *,
        max_tokens: int,
        model_name: str | None = None,
        request_timeout_seconds: int | None = None,
    ) -> str:
        calls.append(request_timeout_seconds)
        return '{"claims": []}'

    client.complete = fake_complete  # type: ignore[method-assign]
    assert client.extract_claims("来源正文。", {}) == []
    assert calls == [30]


def test_claim_extraction_accepts_single_claim_object_response() -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1", api_key="test-key", model="deepseek-flash",
    ))
    quote = "Christiane Amanpour 在节目结尾宣布将于六月离开 CNN。"
    claim = {
        "subject": "CNN", "predicate": "主播离职", "object": "Christiane Amanpour 将于六月离开",
        "quote": quote,
    }
    client.complete = lambda *_args, **_kwargs: json.dumps(claim, ensure_ascii=False)  # type: ignore[method-assign]

    result = client.extract_claims(quote, {"filename": "article.md"})

    assert len(result) == 1
    assert result[0]["subject"] == "CNN"
    assert result[0]["quote"] == quote


def test_claim_bundle_returns_claims_and_fast_match_fields() -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1", api_key="test-key", model="deepseek-flash",
    ))
    quote = "品牌发布活动。"
    client.complete = lambda *_args, **_kwargs: json.dumps({
        "claims": [{
            "subject": "品牌", "predicate": "发布", "object": "活动", "quote": quote,
            "scope": None, "market": None, "platform": None, "objective": None,
            "valid_from": None, "valid_to": None, "published_at": None,
            "observed_at": None, "source_section": "核心摘要", "claim_type": "fact",
            "authority_level": None, "confidence": None,
        }],
        "fast_match_fields": {
            "title": "品牌活动", "summary": "品牌发布活动。",
            "key_points": None, "claim_terms": "品牌 发布 活动",
        },
    }, ensure_ascii=False)  # type: ignore[method-assign]

    claims, fast_fields = client.extract_claim_bundle(quote, {})

    assert len(claims) == 1
    assert claims[0]["market"] is None
    assert fast_fields == {
        "title": "品牌活动", "summary": "品牌发布活动。",
        "key_points": "", "claim_terms": "品牌 发布 活动",
    }


def test_claim_extraction_drops_one_malformed_item_without_losing_valid_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OpenAICompatibleClient(ModelSettings(
        base_url="https://relay.example/v1",
        api_key="test-key",
        model="gpt-6-sol",
    ))
    client.complete = lambda *_args, **_kwargs: json.dumps({"claims": [
        {"subject": "品牌", "predicate": "发布", "object": "活动", "quote": "品牌发布活动。", "confidence": 0.9},
        {"subject": "无效", "predicate": "引用", "object": "不在原文", "quote": "不存在的引句。", "confidence": 0.9},
        {"subject": "日期有误", "predicate": "讨论", "object": "趋势", "quote": "品牌发布活动。", "confidence": 0.8, "published_at": "昨天"},
    ]})  # type: ignore[method-assign]

    claims = client.extract_claims("品牌发布活动。", {})

    assert len(claims) == 2
    assert claims[0]["confidence"] == 0.9
    assert claims[1]["published_at"] is None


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
    calls: list[tuple[str | None, int, int | None]] = []
    prompts: list[str] = []

    def fake_complete(
        system: str,
        user: str,
        *,
        max_tokens: int,
        model_name: str | None = None,
        request_timeout_seconds: int | None = None,
    ) -> str:
        calls.append((model_name, max_tokens, request_timeout_seconds))
        prompts.append(system)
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

    assert calls == [("fast-extract", 700, 30), ("gpt-6-sol", 900, None)]
    assert "Simplified Chinese" in prompts[1]
    assert "relation enum values and JSON keys exactly" in prompts[1]
