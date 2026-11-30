from __future__ import annotations
import logging
import copy
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable


class LLMUnavailable(Exception):
    """LLM API call failed. transient=True allows later task resume, including
    exhausted retries and interrupted streams after output; False is permanent."""

    def __init__(self, message: str, transient: bool = True):
        super().__init__(message)
        self.transient = transient


def estimate_tokens(text: str) -> int:
    """通用 token 估算（不接各家 tokenizer，不追求精准）。

    CJK 字符按 ~1.5 字符/token，其余按 ~4 字符/token。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    other = len(text) - cjk
    return int(cjk / 1.5 + other / 4) + 1


def _estimate_messages_tokens(messages: list) -> int:
    """Rough text estimate including reasoning and serialized function calls.

    Does not price images/audio, provider framing, or hidden reasoning tokens.
    """
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for part in content:
                text = _field(part, "text")
                if isinstance(text, str):
                    total += estimate_tokens(text)
        reasoning = m.get("reasoning_content")
        if isinstance(reasoning, str):
            total += estimate_tokens(reasoning)
        for call in m.get("tool_calls") or []:
            function = _field(call, "function")
            for key in ("name", "arguments"):
                text = _field(function, key)
                if isinstance(text, str):
                    total += estimate_tokens(text)
    return total


def estimate_request_tokens(params: dict) -> int:
    """Estimate visible input text and tool schemas, never API-reported usage.

    Reasoning text and function arguments use the existing message estimator.
    Images/audio, provider framing and hidden reasoning remain unpriced.
    """
    import json
    extra = params.get("extra_body") or {}
    messages = extra.get("messages", params.get("messages", []))
    tools = extra.get("tools", params.get("tools"))
    estimate = _estimate_messages_tokens(messages)
    if tools:
        estimate += estimate_tokens(json.dumps(tools, ensure_ascii=False, default=str))
    return estimate


def _field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _usage_count(usage, name: str) -> int | None:
    """Accept nonnegative integer API counts, including zero; bool is not a count."""
    value = _field(usage, name)
    return value if type(value) is int and value >= 0 else None


_TRANSIENT_STATUS_CODES = {400, 408, 409, 425, 429, 500, 502, 503, 504}


class _EmptyChoicesError(Exception):
    """A response without any choice can be retried before output is emitted."""


def is_context_limit_error(exc: Exception) -> bool:
    """Recognize provider context-overflow 400s through accounted error wrappers."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        status = getattr(exc, 'status_code', None)
        if status is None:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
        detail = (str(exc) + ' ' + str(getattr(exc, 'body', ''))).lower()
        if status == 400 and any(marker in detail for marker in (
                'context_length_exceeded', 'context_window_exceeded',
                'input exceeds the context limit', 'maximum context length',
                'exceeds the context window', 'context overflow')):
            return True
        exc = exc.__cause__
    return False


def _classify_error(exc: Exception) -> bool:
    """True = transient (worth retrying). Duck-typed, no hard SDK dependency."""
    if isinstance(exc, _EmptyChoicesError):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        # Retrying the identical oversized request cannot repair its context.
        if is_context_limit_error(exc):
            return False
        return status in _TRANSIENT_STATUS_CODES
    name = type(exc).__name__.lower()
    return any(k in name for k in (
        "timeout", "connection", "ratelimit", "readerror", "connect", "protocolerror"))


@dataclass
class FunctionCall:
    name: str
    arguments: str = "{}"


@dataclass
class ToolCall:
    id: str
    function: FunctionCall


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning: str = ""
    usage_source: str = "unknown"
    provider_parts: list[dict] = field(default_factory=list)
    request_messages: list[dict] | None = field(default=None, repr=False, compare=False)
    finish_reason: str | None = None

    @property
    def has_tool_calls(self) -> bool:
        return len(self.tool_calls) > 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def response_metadata(response) -> dict:
    """Copy opaque native parts into a durable assistant history message."""
    import copy
    parts = getattr(response, "provider_parts", None)
    if not isinstance(parts, list) or not parts:
        return {}
    return {"google_parts": copy.deepcopy(parts),
            "google_call_ids": [call.id for call in response.tool_calls]}


_role_override = threading.local()


@contextmanager
def role_scope(layer: str, role: str | Callable[[], str]):
    """Scope a fixed role, or resolve the Web session's role at each request."""
    previous = getattr(_role_override, "value", None)
    _role_override.value = (layer, role)
    try:
        yield
    finally:
        _role_override.value = previous


def current_role(layer: str) -> str | None:
    value = getattr(_role_override, "value", None)
    if not value or value[0] != layer:
        return None
    return value[1]() if callable(value[1]) else value[1]


class LLMClient:
    def __init__(self, client, model: str,
                 retry_attempts: int | None = None,
                 retry_base_delay: float | None = None,
                 retry_max_delay: float | None = None):
        self._client = client
        self.model = model
        self.thinking_enabled = False
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._token_lock = threading.Lock()
        if (retry_attempts is None or retry_base_delay is None
                or retry_max_delay is None):
            from core.config_loader import get_section
            retry = get_section("runtime", "llm_retry", default={})
        else:
            retry = {}
        self._retry_attempts = (
            retry_attempts if retry_attempts is not None
            else retry.get("attempts", 3))
        self._retry_base_delay = (
            retry_base_delay if retry_base_delay is not None
            else retry.get("base_delay", 2.0))
        self._retry_max_delay = (
            retry_max_delay if retry_max_delay is not None
            else retry.get("max_delay", 30.0))

    @property
    def total_tokens(self) -> int:
        with self._token_lock:
            return self._prompt_tokens + self._completion_tokens

    def reset_token_counts(self) -> None:
        with self._token_lock:
            self._prompt_tokens = 0
            self._completion_tokens = 0

    def _finish_response(self, text, tool_calls, reasoning, messages,
                         prompt_tokens, completion_tokens, finish_reason=None) -> LLMResponse:
        """Resolve missing counts identically for both transports; update atomically."""
        source = ("api" if prompt_tokens is not None and completion_tokens is not None else
                  "estimated" if prompt_tokens is None and completion_tokens is None else "mixed")
        if prompt_tokens is None:
            prompt_tokens = _estimate_messages_tokens(messages or [])
        if completion_tokens is None:
            completion_tokens = _estimate_messages_tokens([{
                "content": text, "reasoning_content": reasoning, "tool_calls": tool_calls}])
        with self._token_lock:
            self._prompt_tokens += prompt_tokens
            self._completion_tokens += completion_tokens
        return LLMResponse(text=text, tool_calls=tool_calls, reasoning=reasoning,
                           prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                           usage_source=source,
                           request_messages=copy.deepcopy(messages) if tool_calls else None,
                           finish_reason=finish_reason)

    def _retry(self, op):
        log = logging.getLogger("llm_client")
        delay = self._retry_base_delay
        last_exc: Exception | None = None
        from core.checkpoint import SuspendSignal, pause_controller
        from core.session import get_task_context
        for attempt in range(self._retry_attempts + 1):
            pause_controller.check(get_task_context()[1])
            try:
                result = op()
            except (SuspendSignal, LLMUnavailable):
                raise
            except Exception as e:
                if not _classify_error(e):
                    raise LLMUnavailable(
                        f"LLM API error (permanent): {e}",
                        transient=False) from e
                last_exc = e
                if attempt < self._retry_attempts:
                    log.warning(
                        "LLM transient error (attempt %d/%d): %s — retry in %.1fs",
                        attempt + 1, self._retry_attempts + 1, e, delay)
                    time.sleep(delay)
                    delay = min(delay * 2, self._retry_max_delay)
            else:
                pause_controller.check(get_task_context()[1])
                return result
        raise LLMUnavailable(
            f"LLM API failed after {self._retry_attempts + 1} attempts: {last_exc}",
            transient=True) from last_exc

    def _call_with_retry(self, params: dict):
        def once():
            response = self._client.chat.completions.create(**params)
            if not getattr(response, "choices", None):
                raise _EmptyChoicesError("LLM returned no choices")
            return response
        return self._retry(once)

    def chat(self, messages: list, tools: list | None = None,
             json_mode: bool = False, stream_callback=None, **kwargs) -> LLMResponse:
        """Run the existing transport with durable scoped timing/usage diagnostics."""
        from core.tool_trace import execute_llm_recorded
        return execute_llm_recorded(self.model, lambda: self._chat_impl(
            messages, tools, json_mode, stream_callback, **kwargs))

    def build_request_params(self, messages: list, tools: list | None = None,
                             json_mode: bool = False, stream_callback=None,
                             **kwargs) -> dict:
        """Build the sole SDK parameter mapping, without sending a request."""
        params = {"model": self.model, "messages": messages}
        if json_mode:
            params["response_format"] = {"type": "json_object"}
        if getattr(self, "thinking_enabled", False):
            extra = params.setdefault("extra_body", {})
            thinking = extra.setdefault("thinking", {})
            thinking["type"] = "enabled"
            if hasattr(self, "thinking_effort"):
                params["reasoning_effort"] = self.thinking_effort
        if getattr(self, "temperature", None) is not None:
            params["temperature"] = self.temperature
        if getattr(self, "max_tokens", None) is not None:
            params["max_tokens"] = self.max_tokens
        params.update(kwargs)
        # Explicit None clears a configured cap and leaves the provider default.
        if params.get("max_tokens") is None:
            params.pop("max_tokens", None)
        if tools:
            params["tools"] = [
                {"type": "function", "function": fn}
                if isinstance(fn := t.get("function") if isinstance(t, dict) else None, dict)
                else t
                for t in tools
                if isinstance(t, dict)
            ]
        if stream_callback is not None:
            params["stream"] = True
        if getattr(self._client, "protocol", None) != "google":
            params["messages"] = [{k: v for k, v in m.items() if k not in {"google_parts", "google_call_ids"}}
                                  for m in params["messages"]]
        return params

    def request_json_bytes(self, params: dict) -> int:
        """Measure the SDK's finalized JSON offline, without running HTTP hooks.

        Reuse the installed SDK's transformation, option merge and serializer so
        extra_body, omitted values and transport-only options match the send.
        Building a request does not invoke the transport or request hooks.
        """
        if getattr(self._client, "protocol", None) == "google":
            return self._client.request_json_bytes(params)
        from openai._base_client import make_request_options
        from openai._models import FinalRequestOptions
        from openai._utils import maybe_transform
        from openai.types.chat.completion_create_params import (
            CompletionCreateParamsNonStreaming, CompletionCreateParamsStreaming)

        transport_keys = {"extra_headers", "extra_query", "extra_body", "timeout"}
        body = {key: value for key, value in params.items() if key not in transport_keys}
        expected = (CompletionCreateParamsStreaming if params.get("stream")
                    else CompletionCreateParamsNonStreaming)
        options = make_request_options(**{key: params[key] for key in transport_keys
                                          if key in params})
        request = self._client._build_request(FinalRequestOptions.construct(
            method="post", url="/chat/completions",
            json_data=maybe_transform(body, expected), **options))
        return len(request.content)

    def _chat_impl(self, messages, tools, json_mode, stream_callback, **kwargs):
        params = self.build_request_params(messages, tools, json_mode, stream_callback, **kwargs)
        from core.query_context import current_query_policy, prepare_query_request
        params = prepare_query_request(self, params)
        messages = params["messages"]
        limit = getattr(self, "context_limit", None)
        if limit is None:
            from core.config_loader import get_section
            limit = get_section("runtime", default={}).get("context_limit")
        if limit:
            policy = current_query_policy()
            est = (estimate_request_tokens(params) if policy and 'soft_tokens' in policy
                   else _estimate_messages_tokens(messages))
            if est > int(limit):
                raise LLMUnavailable(
                    f"estimated {est} tokens exceeds context_limit {limit}",
                    transient=True)
        if stream_callback is not None:
            def _stream_once():
                from core.checkpoint import SuspendSignal
                emitted = False
                def emit(kind, payload):
                    nonlocal emitted
                    emitted = emitted or kind != "heartbeat"
                    stream_callback(kind, payload)
                stream = self._client.chat.completions.create(**params)
                try:
                    return self._consume_stream(stream, emit, messages)
                except (SuspendSignal, LLMUnavailable):
                    raise
                except Exception as exc:
                    if emitted:
                        raise LLMUnavailable(
                            f"LLM stream interrupted after output; automatic retry stopped: {exc}",
                            transient=_classify_error(exc)) from exc
                    raise
            return self._retry(_stream_once)
        resp = self._call_with_retry(params)
        msg = resp.choices[0].message
        usage = getattr(resp, "usage", None)
        prompt_tokens = _usage_count(usage, "prompt_tokens")
        completion_tokens = _usage_count(usage, "completion_tokens")
        text = msg.content or ""
        raw_calls = msg.tool_calls or []
        tool_calls = [
            ToolCall(
                id=getattr(tc, "id", ""),
                function=FunctionCall(
                    name=tc.function.name,
                    arguments=getattr(tc.function, "arguments", "{}"),
                ),
            )
            for tc in raw_calls
        ]
        result = self._finish_response(
            text, tool_calls, getattr(msg, "reasoning_content", "") or "",
            messages, prompt_tokens, completion_tokens,
            getattr(resp.choices[0], "finish_reason", None))
        parts = getattr(msg, "google_parts", None)
        if isinstance(parts, list):
            result.provider_parts = parts
        return result

    def _consume_stream(self, stream, stream_callback, messages=None) -> LLMResponse:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_acc: dict[int, dict] = {}
        prompt_tokens = None
        completion_tokens = None
        finish_reason = None
        has_choice = False
        provider_parts = []
        try:
            for chunk in stream:
                if getattr(chunk, "control", None) is True:
                    stream_callback("heartbeat", None)
                parts = getattr(chunk, "google_parts", None)
                if isinstance(parts, list):
                    provider_parts.extend(parts)
                usage = getattr(chunk, "usage", None)
                prompt_count = _usage_count(usage, "prompt_tokens")
                completion_count = _usage_count(usage, "completion_tokens")
                if prompt_count is not None:
                    prompt_tokens = prompt_count
                if completion_count is not None:
                    completion_tokens = completion_count
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                has_choice = True
                reason = getattr(choices[0], "finish_reason", None)
                if reason is not None:
                    finish_reason = reason
                delta = choices[0].delta
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    reasoning_parts.append(reasoning)
                    stream_callback("reasoning", reasoning)
                content = getattr(delta, "content", None)
                if content:
                    text_parts.append(content)
                    stream_callback("token", content)
                for tc_delta in (getattr(delta, "tool_calls", None) or []):
                    idx = tc_delta.index
                    acc = tool_calls_acc.setdefault(
                        idx, {"id": "", "name": "", "arguments": []})
                    if getattr(tc_delta, "id", None):
                        acc["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None) and not acc["name"]:
                            acc["name"] = fn.name
                            stream_callback(
                                "tool_call_start", {"index": idx, "name": fn.name})
                        if getattr(fn, "arguments", None):
                            acc["arguments"].append(fn.arguments)
                            stream_callback(
                                "tool_args", {"index": idx, "delta": fn.arguments})
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()
        if not has_choice:
            raise _EmptyChoicesError("LLM stream returned no choices")
        text = "".join(text_parts)
        tool_calls = [
            ToolCall(id=a["id"],
                     function=FunctionCall(name=a["name"],
                                           arguments="".join(a["arguments"])))
            for _, a in sorted(tool_calls_acc.items())
        ]
        result = self._finish_response(
            text, tool_calls, "".join(reasoning_parts), messages,
            prompt_tokens, completion_tokens, finish_reason)
        result.provider_parts = provider_parts
        return result
