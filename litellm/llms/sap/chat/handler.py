from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Iterator
from typing import Final

import httpx
from pydantic import TypeAdapter

import litellm
from litellm.litellm_core_utils.core_helpers import iter_items, json_contains, require_get, set_item, subscript
from litellm.llms.base_llm.chat.transformation import BaseConfig, BaseLLMException
from litellm.types.llms.openai import OpenAIChatCompletionChunk

from ...custom_httpx.llm_http_handler import BaseLLMHTTPHandler
from .reasoning import normalize_stream_event


# -------------------------------
# Errors
# -------------------------------
class GenAIHubOrchestrationError(BaseLLMException):
    def __init__(self, status_code: int, message: str):
        super().__init__(status_code=status_code, message=message)
        self.status_code = status_code
        self.message = message


def _raise_sap_stream_error(raw_json_str: str) -> None:
    """Raise the appropriate litellm exception for an in-stream SAP error event.

    ``to_openai_chunk`` raises ``ValueError(json.dumps(event_obj))`` for in-stream
    error objects. This maps that payload to a typed litellm exception: a context
    window error when SAP reports the prompt is too long, otherwise a generic
    orchestration error.
    """
    try:
        event = json.loads(raw_json_str)
    except Exception:
        event = {}
    message = raw_json_str
    if isinstance(event, dict):
        err = event.get("error") or {}
        if isinstance(err, dict):
            message = err.get("message", raw_json_str)

    if "prompt is too long" in message.lower():
        raise litellm.ContextWindowExceededError(
            message=message,
            model="",
            llm_provider="sap",
        )
    raise GenAIHubOrchestrationError(502, message)


# -------------------------------
# Stream parsing helpers
# -------------------------------


_DECODED_JSON: Final = TypeAdapter(object)


def _now_ts() -> int:
    return int(time.time())


def _is_terminal_chunk(chunk: OpenAIChatCompletionChunk) -> bool:
    """OpenAI-shaped chunk is terminal if any choice has a non-None finish_reason."""
    try:
        for ch in chunk.choices or []:
            if ch.finish_reason is not None:
                return True
    except Exception:
        pass
    return False


class _StreamParser:
    """Normalize orchestration streaming events into OpenAI-like chunks."""

    @staticmethod
    def _strip_empty_logprobs(payload: dict) -> None:
        """Drop empty ``logprobs`` objects from each choice before validation.

        SAP orchestration chunks often carry ``logprobs`` with all-null content
        (e.g. ``{"content": null, "refusal": null}``). Validating that into an
        openai-SDK ``ChoiceLogprobs`` produces a nested Pydantic model whose
        serializer is left unbuilt (``MockValSer``). When the surrounding
        ``ModelResponseStream`` is later serialized with ``model_dump()`` it
        recurses into that object and raises
        ``'MockValSer' object is not an instance of 'SchemaSerializer'``.
        Removing the empty logprobs avoids creating that object at all.
        """
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            lp = choice.get("logprobs")
            # Treat None or an all-null/empty logprobs mapping as "not present".
            if lp is None or (isinstance(lp, dict) and not any(v is not None for v in lp.values())):
                choice.pop("logprobs", None)

    @staticmethod
    def _validate_chunk(payload: object) -> OpenAIChatCompletionChunk:
        """Build an OpenAIChatCompletionChunk with problem fields normalized.

        Strips empty ``logprobs`` (see ``_strip_empty_logprobs``) and normalizes
        the ``usage`` object into litellm's ``Usage`` type. Both the raw
        openai-SDK ``ChoiceLogprobs`` and ``CompletionUsage`` objects carry an
        unbuilt serializer that crashes the downstream ``model_dump()``.
        """
        if isinstance(payload, dict):
            _StreamParser._strip_empty_logprobs(payload)
        chunk = OpenAIChatCompletionChunk.model_validate(payload)
        if chunk.usage is not None:
            chunk.usage = litellm.Usage(**chunk.usage.model_dump())
        return chunk

    @staticmethod
    def _from_orchestration_result(evt: object) -> OpenAIChatCompletionChunk | None:
        """
        Accepts orchestration_result shape and maps it to an OpenAI-like *chunk*.
        """
        event: Final = require_get(evt)
        orc_value: Final = event.get("orchestration_result")
        if not orc_value:
            return None
        orc: Final = require_get(orc_value)

        return _StreamParser._validate_chunk(
            {
                "id": orc.get("id") or event.get("request_id") or "stream-chunk",
                "object": orc.get("object") or "chat.completion.chunk",
                "created": orc.get("created") or event.get("created") or _now_ts(),
                "model": orc.get("model") or "unknown",
                "choices": [
                    {
                        "index": c.get("index", 0),
                        "delta": c.get("delta") or {},
                        "finish_reason": c.get("finish_reason"),
                    }
                    for c in map(require_get, iter_items(orc.get("choices") or []))
                ],
            }
        )

    @staticmethod
    def to_openai_chunk(event_obj: object) -> OpenAIChatCompletionChunk | None:
        """
        Accepts:
          - {"final_result": <openai-style CHUNK>}   (IMPORTANT: this is just another chunk, NOT terminal)
          - {"orchestration_result": {...}}          (map to chunk)
          - already-openai-shaped chunks
          - other events (ignored)
        Raises:
          - ValueError for in-stream error objects
        """
        # In-stream error per spec (surface as exception)
        if json_contains(event_obj, "code") or json_contains(event_obj, "error"):
            raise ValueError(json.dumps(event_obj))

        # FINAL RESULT IS *NOT* TERMINAL: treat it as the next chunk
        if json_contains(event_obj, "final_result"):
            fr: Final[object] = subscript(event_obj, "final_result") or {}
            # ensure it looks like an OpenAI chunk
            if not json_contains(fr, "object"):
                set_item(fr, "object", "chat.completion.chunk")
            return _StreamParser._validate_chunk(fr)

        # Orchestration incremental delta
        if json_contains(event_obj, "orchestration_result"):
            return _StreamParser._from_orchestration_result(event_obj)

        # Already an OpenAI-like chunk
        if json_contains(event_obj, "choices") and json_contains(event_obj, "object"):
            return _StreamParser._validate_chunk(event_obj)

        # Unknown / heartbeat / metrics
        return None


# -------------------------------
# Iterators
# -------------------------------
class SAPStreamIterator:
    """
    Sync iterator over an httpx streaming response that yields OpenAIChatCompletionChunk.
    Accepts both SSE `data: ...` and raw JSON lines. Closes on terminal chunk or [DONE].
    """

    def __init__(
        self,
        response: Iterator[str],
        event_prefix: str = "data: ",
        final_msg: str = "[DONE]",
    ):
        self._resp = response
        self._iter = response
        self._prefix = event_prefix
        self._final = final_msg
        self._done = False

    def __iter__(self) -> Iterator[OpenAIChatCompletionChunk]:
        return self

    def __next__(self) -> OpenAIChatCompletionChunk:
        if self._done:
            raise StopIteration

        for raw in self._iter:
            line = (raw or "").strip()
            if not line:
                continue

            payload = line.removeprefix(self._prefix)
            if payload == self._final:
                self._safe_close()
                raise StopIteration

            try:
                obj = _DECODED_JSON.validate_python(json.loads(payload))
            except Exception:
                continue

            try:
                chunk = _StreamParser.to_openai_chunk(dict(normalize_stream_event(obj)))
            except ValueError as e:
                self._safe_close()
                _raise_sap_stream_error(str(e))

            if chunk is None:
                continue

            # Close on terminal
            if _is_terminal_chunk(chunk):
                self._safe_close()

            return chunk

        self._safe_close()
        raise StopIteration

    def _safe_close(self) -> None:
        if self._done:
            return
        else:
            self._done = True


class AsyncSAPStreamIterator:
    sync_stream = False

    def __init__(
        self,
        response: AsyncIterator[str],
        event_prefix: str = "data: ",
        final_msg: str = "[DONE]",
    ):
        self._resp = response
        self._prefix = event_prefix
        self._final = final_msg
        self._line_iter = None
        self._done = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._done:
            raise StopAsyncIteration

        if self._line_iter is None:
            self._line_iter = self._resp

        while True:
            try:
                raw = await self._line_iter.__anext__()
            except (StopAsyncIteration, httpx.ReadError, OSError):
                await self._aclose()
                raise StopAsyncIteration

            line = (raw or "").strip()
            if not line:
                continue

            # now = lambda: int(time.time() * 1000)
            payload = line.removeprefix(self._prefix)
            if payload == self._final:
                await self._aclose()
                raise StopAsyncIteration
            try:
                obj = _DECODED_JSON.validate_python(json.loads(payload))
            except Exception:
                continue

            try:
                chunk = _StreamParser.to_openai_chunk(dict(normalize_stream_event(obj)))
            except ValueError as e:
                await self._aclose()
                _raise_sap_stream_error(str(e))

            if chunk is None:
                continue

            # If terminal, close BEFORE returning. Next __anext__() will stop immediately.
            if any(c.finish_reason is not None for c in (chunk.choices or [])):
                await self._aclose()

            return chunk

    async def _aclose(self):
        if self._done:
            return
        else:
            self._done = True


# -------------------------------
# LLM handler
# -------------------------------
class GenAIHubOrchestration(BaseLLMHTTPHandler):
    def _add_stream_param_to_request_body(self, data: dict, provider_config: BaseConfig, fake_stream: bool):
        if data.get("config", {}).get("stream", None) is not None:
            data["config"]["stream"]["enabled"] = True
        else:
            data["config"]["stream"] = {"enabled": True}
        return data
