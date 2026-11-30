"""Provider output truncation remains visible to callers in both transports."""
from types import SimpleNamespace as NS

import pytest

from core.llm_client import LLMClient, LLMResponse


def client_with_response(response):
    transport = NS(chat=NS(completions=NS(create=lambda **kwargs: response)))
    client = LLMClient(transport, "unit-test", retry_attempts=0,
                       retry_base_delay=0, retry_max_delay=0)
    client.context_limit = 0
    return client


@pytest.mark.parametrize("reason", ["length", "stop", "tool_calls", None])
def test_nonstream_preserves_provider_finish_reason(reason):
    message = NS(content='{"answer":"unfinished', tool_calls=[], reasoning_content="thought")
    choice = NS(message=message)
    if reason is not None:
        choice.finish_reason = reason
    provider = NS(choices=[choice], usage=NS(prompt_tokens=10, completion_tokens=20))
    response = client_with_response(provider).chat([{"role": "user", "content": "Question"}])
    assert response.finish_reason == reason
    assert response.text == message.content
    assert response.reasoning == "thought"
    assert response.total_tokens == 30


@pytest.mark.parametrize("reason", ["length", "stop"])
def test_stream_terminal_reason_survives_usage_only_tail(reason):
    def chunk(content="", finish_reason=None):
        return NS(choices=[NS(delta=NS(content=content, reasoning_content="", tool_calls=[]),
                              finish_reason=finish_reason)], usage=None)

    class Stream:
        closed = False

        def __iter__(self):
            return iter([chunk("partial answer"), chunk(finish_reason=reason),
                         NS(choices=[], usage=NS(prompt_tokens=12, completion_tokens=23))])

        def close(self):
            self.closed = True

    stream = Stream()
    events = []
    response = client_with_response(stream).chat(
        [{"role": "user", "content": "Question"}],
        stream_callback=lambda kind, value: events.append((kind, value)))
    assert response.finish_reason == reason
    assert response.text == "partial answer"
    assert response.total_tokens == 35
    assert events == [("token", "partial answer")]
    assert stream.closed


def test_finish_reason_is_optional_for_existing_response_construction():
    assert LLMResponse("complete").finish_reason is None
