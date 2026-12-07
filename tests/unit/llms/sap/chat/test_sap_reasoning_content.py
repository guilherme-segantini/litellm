"""Regression tests for list-shaped ``reasoning_content`` on SAP orchestration.

SAP Generative AI Hub orchestration returns ``reasoning_content`` as a *list* of
reasoning blocks (e.g. ``[{"content": "...", "signature": "rs_..."}]``) for some
models such as ``gpt-6.1-sol``. LiteLLM's canonical schema and OpenAI-compatible
clients expect ``reasoning_content`` to be a *string*, with structured blocks in a
separate ``thinking_blocks`` list.

Passing the list through verbatim breaks two paths:

1. ``stream_chunk_builder`` -> ``get_combined_content`` does ``"".join(...)`` and
   raises ``TypeError: sequence item 0: expected str instance, list found``.
2. OpenAI-compatible clients reject ``delta.reasoning_content`` as an array.

Upstream normalizes this in ``litellm/llms/sap/chat/reasoning.py``
(``normalize_stream_event`` for the stream path, ``normalize_reasoning_blocks``
for the non-stream path), joining block text with ``"\\n"`` and preserving the
structured blocks in ``thinking_blocks``. These tests keep the gpt-6.1-sol case
covered against that implementation.
"""

import litellm
from litellm.llms.sap.chat.handler import _StreamParser
from litellm.llms.sap.chat.reasoning import normalize_reasoning_blocks, normalize_stream_event


def _orc_event(delta):
    return {
        "request_id": "req-1",
        "orchestration_result": {
            "id": "orc-1",
            "object": "chat.completion.chunk",
            "created": 1_790_000_000,
            "model": "gpt-6.1-sol",
            "choices": [
                {"index": 0, "delta": delta, "finish_reason": None}
            ],
        },
    }


def _chunk_from_event(evt):
    return _StreamParser.to_openai_chunk(dict(normalize_stream_event(evt)))


def test_streaming_delta_list_reasoning_normalized_to_string():
    evt = _orc_event(
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": [
                {"content": "let me ", "signature": "rs_a"},
                {"content": "think", "signature": "rs_b"},
            ],
        }
    )
    chunk = _chunk_from_event(evt)
    assert chunk is not None
    delta = chunk.choices[0].delta
    # reasoning_content collapsed to the joined string (upstream joins with "\n")
    assert delta.reasoning_content == "let me \nthink"
    # structured blocks preserved with signatures
    blocks = delta.thinking_blocks
    assert blocks is not None
    assert [b["thinking"] for b in blocks] == ["let me ", "think"]
    assert [b["signature"] for b in blocks] == ["rs_a", "rs_b"]


def test_streaming_chunk_serializes_cleanly():
    evt = _orc_event({"reasoning_content": [{"content": "x", "signature": "rs_a"}]})
    chunk = _chunk_from_event(evt)
    assert chunk is not None
    # must not raise on serialization
    chunk.model_dump()


def test_stream_chunk_builder_combines_without_typeerror():
    """The exact prod failure: combining list-shaped reasoning deltas crashed."""
    chunks = [
        _chunk_from_event(
            _orc_event({"reasoning_content": [{"content": "let me ", "signature": "rs_a"}]})
        ).model_dump(),
        _chunk_from_event(
            _orc_event({"reasoning_content": [{"content": "think", "signature": "rs_b"}]})
        ).model_dump(),
    ]
    # stream_chunk_builder previously raised:
    #   TypeError: sequence item 0: expected str instance, list found
    built = litellm.stream_chunk_builder(chunks)
    assert built is not None
    # the combined reasoning is a string (exact spacing is upstream's concern)
    assert isinstance(built.choices[0].message.reasoning_content, str)
    assert "let me " in built.choices[0].message.reasoning_content
    assert "think" in built.choices[0].message.reasoning_content


def test_non_stream_message_list_reasoning_normalized():
    payload = {
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "answer",
                    "reasoning_content": [{"content": "reasoned", "signature": "rs_x"}],
                },
            }
        ],
    }
    out = normalize_reasoning_blocks(payload, "message")
    msg = out["choices"][0]["message"]
    assert msg["reasoning_content"] == "reasoned"
    assert msg["thinking_blocks"][0]["signature"] == "rs_x"


def test_empty_blocks_reasoning_becomes_none():
    payload = {
        "object": "chat.completion.chunk",
        "choices": [
            {"index": 0, "delta": {"reasoning_content": [{"content": "", "signature": "rs_a"}]}}
        ],
    }
    out = normalize_reasoning_blocks(payload, "delta")
    delta = out["choices"][0]["delta"]
    # joined empty text -> None, not ""
    assert delta["reasoning_content"] is None
    # block still preserved (signature carries it even with empty content)
    assert delta["thinking_blocks"][0]["signature"] == "rs_a"


def test_transform_response_normalizes_list_reasoning():
    """The non-stream path must also flatten a list-shaped reasoning_content."""
    from unittest.mock import MagicMock

    from litellm.llms.sap.chat.transformation import GenAIHubOrchestrationConfig
    from litellm.types.utils import ModelResponse

    final_result = {
        "id": "resp_1",
        "object": "chat.completion",
        "created": 1_790_000_000,
        "model": "gpt-6.1-sol",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "answer",
                    "reasoning_content": [{"content": "reasoned", "signature": "rs_x"}],
                },
            }
        ],
    }
    raw_response = MagicMock()
    raw_response.json.return_value = {"final_result": final_result}
    raw_response.text = "{}"
    logging_obj = MagicMock()

    config = GenAIHubOrchestrationConfig()
    response = config.transform_response(
        model="gpt-6.1-sol",
        raw_response=raw_response,
        model_response=ModelResponse(),
        logging_obj=logging_obj,
        request_data={},
        messages=[],
        optional_params={},
        litellm_params={},
        encoding=None,
    )

    message = response.choices[0].message
    assert message.reasoning_content == "reasoned"
    # serializes cleanly
    response.model_dump()
