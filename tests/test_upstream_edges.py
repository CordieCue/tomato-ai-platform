import json
from types import SimpleNamespace

import pytest

from tomato.upstream import Stream, UpstreamError


def stream_with(*events):
    stream = Stream(None, SimpleNamespace(name="stub", idle_timeout_s=5), {})

    async def lines():
        for event in events:
            yield b"data: " + (event if isinstance(event, bytes) else json.dumps(event).encode())

    stream._lines = lines
    stream.events = stream._events()
    return stream


@pytest.mark.asyncio
async def test_done_after_partial_text_is_not_success():
    stream = stream_with({"choices": [{"delta": {"content": "partial"}}]}, b"[DONE]")
    with pytest.raises(UpstreamError, match="stream_truncated"):
        await stream.collect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [{"total_tokens": 20}, {"prompt_tokens": -2, "completion_tokens": 0}, {"prompt_tokens": True, "completion_tokens": 4}],
)
async def test_incomplete_metering_keeps_pending_reservation(usage):
    stream = stream_with({"choices": [{"delta": {}, "finish_reason": "stop"}]}, {"choices": [], "usage": usage}, b"[DONE]")
    assert (await stream.collect())["usage"] is None


@pytest.mark.asyncio
async def test_interleaved_tool_arguments_keep_indices_and_ids():
    def chunk(index, **fields):
        return {"choices": [{"delta": {"tool_calls": [{"index": index, **fields}]}}]}

    stream = stream_with(
        chunk(1, id="b", function={"name": "second", "arguments": "["}),
        chunk(0, id="a", function={"name": "first", "arguments": "{"}),
        chunk(1, function={"arguments": "]"}),
        chunk(0, function={"arguments": "}"}),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        b"[DONE]",
    )
    message = (await stream.collect())["choices"][0]["message"]
    assert [(c["id"], c["function"]["arguments"]) for c in message["tool_calls"]] == [("a", "{}"), ("b", "[]")]
