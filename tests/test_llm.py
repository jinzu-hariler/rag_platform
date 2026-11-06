from __future__ import annotations

import pytest

from rag_agent.llm import ModelRequestError, OpenAICompatibleClient


def test_json_object_accepts_fenced_or_prefaced_model_output() -> None:
    assert OpenAICompatibleClient._json_object('Here is the result: {"ok":true}') == {"ok": True}
    assert OpenAICompatibleClient._json_object('```json\n{"claims":[]}\n```') == {"claims": []}


def test_json_object_rejects_output_without_object() -> None:
    with pytest.raises(ModelRequestError):
        OpenAICompatibleClient._json_object("No structured response")
