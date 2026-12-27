"""One streaming client for every OpenAI-compatible provider.

We always stream from the provider, even for JSON callers. That gives one code path, a real time to
first token for every request, and the ability to fall back when a JSON caller's stream dies midway.
"""
import asyncio
import json
import math
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

FORWARDED = ("messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p", "stop", "seed",
             "frequency_penalty", "presence_penalty", "response_format", "logit_bias", "logprobs", "top_logprobs",
             "reasoning_effort")


# When each provider last sent this process anything, on any request. It tells a frozen provider from a busy one.
heard = {}


class UpstreamError(Exception):
    """status is an HTTP code or a short reason. Raw provider bodies are never kept: they can echo prompts."""

    def __init__(self, status, *, retry=False, counts=True, sent=False, retry_after=None):
        self.status, self.retry, self.counts, self.sent, self.retry_after = status, retry, counts, sent, retry_after
        super().__init__(str(status))


def retry_after(value):
    """Seconds from a Retry-After header, which may be a number or an HTTP date."""
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError):
            return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def http_error(response):
    code = response.status_code
    wait = retry_after(response.headers.get("retry-after", ""))
    if code == 429 or code >= 500 or code == 408:
        return UpstreamError(code, retry=True, retry_after=wait)
    # 400, 413 and 422 describe this request, not the provider's health.
    return UpstreamError(code, counts=code not in (400, 413, 422))


def build_payload(body, provider, limit):
    payload = {k: body[k] for k in FORWARDED if body.get(k) is not None}
    payload.update(model=provider.model, stream=True, stream_options={"include_usage": True})
    payload[provider.max_tokens_field] = limit
    return payload


def verified_usage(value):
    # Missing or inconsistent meter readings leave the attempt pending.
    if not isinstance(value, dict):
        return None
    inputs, outputs = value.get("prompt_tokens"), value.get("completion_tokens")
    if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
        return None
    details = value.get("prompt_tokens_details")
    if details is None:
        details = {}
    if not isinstance(details, dict):
        return None
    cached = details.get("cached_tokens", 0)
    if type(cached) is not int or not 0 <= cached <= inputs:
        return None
    return {**value, "total_tokens": inputs + outputs}


def well_formed(chunk):
    if not isinstance(chunk, dict) or not isinstance(chunk.get("choices") or [], list):
        return False
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {} if isinstance(choice, dict) else None
        if not isinstance(delta, dict) or not isinstance(delta.get("content") or "", str):
            return False
        calls = delta.get("tool_calls") or []
        if not isinstance(calls, list) or not all(
                isinstance(c, dict) and isinstance(c.get("function") or {}, dict) for c in calls):
            return False
    return True


class Stream:
    def __init__(self, client, provider, payload, *, accept_empty=True):
        self.client, self.provider, self.payload = client, provider, payload
        self.accept_empty = accept_empty
        self.response = self.usage = self.finish = self.watch = None
        self.buffered, self.done, self.wait_ms = [], False, 0.0

    async def _lines(self):
        # httpx's line iterator also splits on U+2028, which is legal inside a JSON string.
        pending = b""
        async for data in self.response.aiter_bytes():
            heard[self.provider.name] = time.monotonic()
            pending += data
            *lines, pending = pending.split(b"\n")
            for line in lines:
                yield line.strip()
        if pending.strip():
            yield pending.strip()

    async def _events(self):
        async for line in self._lines():
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                if not self.finish:
                    raise UpstreamError("stream_truncated", sent=True)
                self.done = True
                return
            try:
                chunk = json.loads(data)
            except ValueError:
                raise UpstreamError("malformed_stream", sent=True) from None
            if isinstance(chunk, dict) and chunk.get("error"):
                raise UpstreamError("stream_error", sent=True)
            if not well_formed(chunk):
                raise UpstreamError("malformed_stream", sent=True)
            if chunk.get("usage"):
                self.usage = verified_usage(chunk["usage"])
            for choice in chunk.get("choices") or []:
                self.finish = choice.get("finish_reason") or self.finish
            yield chunk
        if not self.finish:
            raise UpstreamError("stream_truncated", sent=True)

    def _meaningful(self, chunk):
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if any(delta.get(k) for k in ("content", "tool_calls", "refusal", "reasoning_content")):
                return True
            # "stop" with nothing before it is a failed answer. Other reasons, such as "length", explain themselves.
            if choice.get("finish_reason") and (self.accept_empty or choice["finish_reason"] != "stop"):
                return True
        return False

    def _watch(self, deadline, silence, started):
        """End the wait once the provider has been silent towards every request for `silence` seconds."""
        quiet = time.monotonic() - max(started, heard.get(self.provider.name, 0))
        if quiet >= silence:
            deadline.reschedule(asyncio.get_running_loop().time())
        else:
            self.watch = asyncio.get_running_loop().call_later(silence - quiet, self._watch, deadline, silence, started)

    async def open(self, allowance=None, silence=None):
        """Return once the first usable event arrives. Everything before that point is safe to fail over."""
        p, started, sent = self.provider, time.monotonic(), False
        try:
            async with asyncio.timeout(min(p.timeout_s, allowance or p.timeout_s)) as deadline:
                if silence:
                    self._watch(deadline, silence, started)
                request = self.client.build_request(
                    "POST", p.base_url.rstrip("/") + "/chat/completions", json=self.payload, headers=p.headers(),
                    timeout=httpx.Timeout(p.timeout_s, connect=3))
                self.response = await self.client.send(request, stream=True)
                sent = True
                if self.response.status_code != 200:
                    raise http_error(self.response)
                self.events = self._events()
                async for chunk in self.events:
                    self.buffered.append(chunk)
                    if self._meaningful(chunk):
                        return self
                # The provider is healthy but said nothing. Usage has arrived by now, so the attempt is billed.
                raise UpstreamError("empty_answer", sent=True, counts=False)
        except (TimeoutError, httpx.TimeoutException) as exc:
            await self.close()
            # A slow provider will probably be slow again, so go to the next one instead of retrying.
            raise UpstreamError("timeout", sent=not isinstance(exc, httpx.ConnectTimeout)) from None
        except httpx.HTTPError as exc:
            await self.close()
            raise UpstreamError("connection_error", retry=isinstance(exc, httpx.ConnectError), sent=sent) from None
        except BaseException:
            await self.close()
            raise
        finally:
            if self.watch:
                self.watch.cancel()
            self.wait_ms = (time.monotonic() - started) * 1000

    async def chunks(self):
        try:
            for chunk in self.buffered:
                yield chunk
            while True:
                try:
                    async with asyncio.timeout(self.provider.idle_timeout_s):
                        chunk = await anext(self.events, None)
                except TimeoutError:
                    raise UpstreamError("stream_stalled", sent=True) from None
                if chunk is None:
                    return
                yield chunk
        except httpx.HTTPError:
            raise UpstreamError("stream_interrupted", sent=True) from None

    async def collect(self):
        """Assemble the chat.completion object a JSON caller expects."""
        message, calls, logprobs = {"role": "assistant", "content": None}, {}, []
        async for chunk in self.chunks():
            for choice in chunk.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or {}
                for key in ("content", "refusal", "reasoning_content"):
                    if delta.get(key):
                        message[key] = (message.get(key) or "") + delta[key]
                logprobs += (choice.get("logprobs") or {}).get("content") or []
                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part.get("index", len(calls)), {
                        "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    call["id"] = part.get("id") or call["id"]
                    function = part.get("function") or {}
                    call["function"]["name"] += function.get("name") or ""
                    call["function"]["arguments"] += function.get("arguments") or ""
        if calls:
            message["tool_calls"] = [calls[i] for i in sorted(calls)]
        elif message["content"] is None and "refusal" not in message:
            message["content"] = ""
        choice = {"index": 0, "message": message, "finish_reason": self.finish or "stop",
                  "logprobs": {"content": logprobs} if logprobs else None}
        return {"choices": [choice], "usage": self.usage}

    async def close(self):
        if self.response is not None:
            await self.response.aclose()
