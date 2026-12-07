"""Regression tests for the MockValSer crash on SAP orchestration streams.

SAP orchestration stream chunks can carry nested openai-SDK objects whose
pydantic serializers are never built (left as ``MockValSer``): an empty
``ChoiceLogprobs(content=None, refusal=None)`` and a ``CompletionUsage``.
When the surrounding ``ModelResponseStream`` was later serialized with
``model_dump()`` it recursed into one of those objects and raised
``'MockValSer' object is not an instance of 'SchemaSerializer'``.

These tests verify that ``_StreamParser`` strips the empty logprobs and
normalizes usage into litellm's ``Usage`` type, so the resulting chunk
serializes cleanly.
"""

import litellm
from litellm.llms.sap.chat.handler import _StreamParser


def _base_chunk(**overrides):
    payload = {
        "id": "stream-chunk",
        "object": "chat.completion.chunk",
        "created": 1_790_000_000,
        "model": "anthropic--claude-4.8-opus",
        "choices": [
            {"index": 0, "delta": {"content": "hi"}, "finish_reason": None}
        ],
    }
    payload.update(overrides)
    return payload


def test_empty_logprobs_stripped():
    payload = _base_chunk()
    payload["choices"][0]["logprobs"] = {"content": None, "refusal": None}
    _StreamParser._strip_empty_logprobs(payload)
    assert "logprobs" not in payload["choices"][0]


def test_null_logprobs_stripped():
    payload = _base_chunk()
    payload["choices"][0]["logprobs"] = None
    _StreamParser._strip_empty_logprobs(payload)
    assert "logprobs" not in payload["choices"][0]


def test_non_empty_logprobs_preserved():
    payload = _base_chunk()
    payload["choices"][0]["logprobs"] = {
        "content": [{"token": "hi", "logprob": -0.1, "top_logprobs": []}],
        "refusal": None,
    }
    _StreamParser._strip_empty_logprobs(payload)
    assert payload["choices"][0]["logprobs"] is not None


def test_validate_chunk_with_empty_logprobs_serializes_cleanly():
    payload = _base_chunk()
    payload["choices"][0]["logprobs"] = {"content": None, "refusal": None}
    payload["usage"] = {
        "prompt_tokens": 3,
        "completion_tokens": 7,
        "total_tokens": 10,
    }

    chunk = _StreamParser._validate_chunk(payload)

    # usage normalized to litellm's own Usage type
    assert isinstance(chunk.usage, litellm.Usage)
    # the whole chunk serializes without raising the MockValSer error
    dumped = chunk.model_dump()
    assert dumped["usage"]["total_tokens"] == 10


def test_from_orchestration_result_serializes_cleanly():
    evt = {
        "request_id": "req-1",
        "orchestration_result": {
            "id": "orc-1",
            "object": "chat.completion.chunk",
            "created": 1_790_000_000,
            "model": "anthropic--claude-4.8-opus",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "hello"},
                    "finish_reason": None,
                    "logprobs": {"content": None, "refusal": None},
                }
            ],
        },
    }
    chunk = _StreamParser._from_orchestration_result(evt)
    assert chunk is not None
    # must not raise 'MockValSer' object is not an instance of 'SchemaSerializer'
    chunk.model_dump()
