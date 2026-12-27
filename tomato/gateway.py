"""Data plane. Everything in chat() is the hot path. It ends when the last byte is sent and settled.

auth -> RPM -> redact -> topic policy -> prompt -> route -> cache -> reserve -> provider -> settle
Traces, shadow calls, dashboards and evals happen after or beside it and can fail without a caller noticing.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import math
import random
import re
import time
import uuid
from collections import Counter, deque
from contextlib import asynccontextmanager, closing

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import cache, db, guard, limits, prompts, settings
from .breaker import Breaker
from .limits import Denied
from .tracing import Publisher
from .upstream import Stream, UpstreamError, build_payload

log = logging.getLogger("tomato.gateway")
LABEL = re.compile(r"[^A-Za-z0-9_.:@/-]")
FALLBACK_RESERVE_S = 10  # kept back from the deadline for each provider still to try
REJECTED = (400, 413, 422)  # these describe the request, not the provider
MAX_BODY = 4 * 1024 * 1024
ROLES = {"system", "developer", "user", "assistant", "tool", "function"}
ERROR_TYPES = {401: "authentication_error", 403: "permission_error", 429: "rate_limit_error"}


class LocalWindow:
    """Per-process fallback limiter, used only while Redis is unreachable."""

    def __init__(self):
        self.hits = {}

    def check(self, key, rpm):
        now = time.monotonic()
        recent = [t for t in self.hits.get(key, ()) if t > now - 60]
        self.hits[key] = recent
        if len(recent) >= rpm:
            raise Denied("rate_limit_exceeded", "Requests per minute exceeded",
                         retry=max(1, int(61 - (now - recent[0]))) if recent else 60)
        recent.append(now)


class Gateway:
    def __init__(self):
        self.redis = Redis.from_url(settings.REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.25,
                                    max_connections=256)
        self.client = httpx.AsyncClient(limits=httpx.Limits(max_connections=1000, max_keepalive_connections=200),
                                        trust_env=False)
        self.breaker, self.publisher = Breaker(self.redis), Publisher(self.redis)
        self.local, self.stats = LocalWindow(), Counter()
        self.shadow_slots, self.tasks = asyncio.Semaphore(2), set()
        self._encoder = self._config = None
        self._config_at = 0.0

    async def encoder(self):
        if self._encoder is None:
            try:
                self._encoder = await asyncio.to_thread(cache.Encoder)
            except Exception as exc:  # noqa: BLE001 - the platform still serves without embeddings
                log.error("Semantic features disabled: %s", type(exc).__name__)
                self._encoder = False
        return self._encoder or None

    async def config(self):
        """Quality scores and experiments, refreshed every two seconds so changes need no deploy."""
        if self._config is None or time.monotonic() - self._config_at > 2:
            def read():
                with closing(db.connect()) as sql:
                    return ({r["model"]: r["score"] for r in sql.execute("SELECT * FROM quality")},
                            [dict(r) for r in sql.execute("SELECT * FROM experiments WHERE active=1")])
            self._config, self._config_at = await asyncio.to_thread(read), time.monotonic()
        return self._config

    def background(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self):
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.publisher.drain()
        await self.client.aclose()
        await self.redis.aclose()


gw: Gateway


@asynccontextmanager
async def lifespan(app):
    global gw
    prompts.init()
    settings.providers()
    gw = Gateway()
    await gw.encoder()
    publisher = asyncio.create_task(gw.publisher.run())
    yield
    publisher.cancel()
    await gw.close()


app = FastAPI(title="Tomato gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class Call:
    """State of one request. Becomes exactly one trace."""

    def __init__(self, request):
        self.started, self.at = time.monotonic(), time.time()
        self.id = uuid.uuid4().hex
        header = request.headers.get
        self.run_id = LABEL.sub("", guard.redact(header("x-tomato-run-id", ""))[0])[:64]
        self.route = LABEL.sub("", guard.redact(header("x-tomato-route", ""))[0])[:64] or "default"
        self.prompt = LABEL.sub("", guard.redact(header("x-tomato-prompt", ""))[0])[:80]
        self.chaos = set()
        if settings.EVAL_ENABLED:
            for part in header("x-tomato-chaos", "").split(";"):
                key, _, value = part.strip().partition("=")
                if key.strip().lower() == "fail-provider":
                    self.chaos = {name.strip().lower() for name in value.split(",") if name.strip()}
        # Evaluation cells must measure the model they name: no fallback, cache or experiments.
        self.pinned = hmac.compare_digest(header("x-tomato-internal", "").encode(), db.internal_token().encode())
        self.team, self.provider, self.attempts = None, None, []
        self.provider_gate = "closed"
        self.cache, self.similarity, self.variant, self.preview = "bypass", None, "", None
        self.redactions = self.inputs = self.outputs = 0
        self.cost, self.upstream_ms, self.ttft_ms, self.overhead_ms = 0.0, 0.0, None, None
        self.streaming, self.traced = False, False

    def first_byte(self):
        if self.ttft_ms is None:
            self.ttft_ms = (time.monotonic() - self.started) * 1000
            self.overhead_ms = max(0.0, self.ttft_ms - self.upstream_ms)

    @property
    def fallback(self):
        return bool(self.provider and self.attempts and self.attempts[0]["provider"] != self.provider.name)

    def headers(self):
        values = {"x-request-id": self.id, "x-tomato-cache": self.cache}
        if self.provider:
            values.update({"x-tomato-provider": self.provider.name, "x-tomato-model": self.provider.model,
                           "x-tomato-fallback": str(self.fallback).lower()})
        if self.prompt:
            values["x-tomato-prompt"] = self.prompt
        if self.attempts:
            values["x-tomato-attempts"] = ", ".join(f"{a['provider']}={a['status']}" for a in self.attempts)
        if self.variant:
            values["x-tomato-variant"] = self.variant
        if self.overhead_ms is not None:
            values["x-tomato-overhead-ms"] = f"{self.overhead_ms:.2f}"
        return values

    def finish(self, status, error=None):
        if self.traced:
            return
        self.traced = True
        gw.stats["requests"] += 1
        gw.stats[f"status_{status // 100}xx"] += 1
        gw.stats["cache_" + self.cache] += 1
        gw.stats["fallbacks"] += self.fallback
        gw.publisher.emit({
            "id": self.id, "team_id": self.team["id"] if self.team else None, "run_id": self.run_id, "at": self.at,
            "route": self.route, "provider": self.provider.name if self.provider else None,
            "model": self.provider.model if self.provider else None, "prompt": self.prompt, "status": status,
            "latency_ms": round((time.monotonic() - self.started) * 1000, 2),
            "ttft_ms": self.ttft_ms and round(self.ttft_ms, 2),
            "overhead_ms": self.overhead_ms and round(self.overhead_ms, 2),
            "input_tokens": self.inputs, "output_tokens": self.outputs, "cost_inr": self.cost, "cache": self.cache,
            "similarity": self.similarity and round(self.similarity, 4), "fallback": int(self.fallback),
            "error": error, "attempts": self.attempts, "redactions": self.redactions, "variant": self.variant,
            "preview": self.preview, "stream": int(self.streaming)})


def failure(call, status, code, message, retry=None):
    call.finish(status, code)
    headers = call.headers()
    if retry:
        headers["retry-after"] = str(math.ceil(retry))
    kind = "insufficient_quota" if "budget" in code else ERROR_TYPES.get(
        status, "server_error" if status >= 500 else "invalid_request_error")
    return JSONResponse({"error": {"message": message, "type": kind, "param": None, "code": code}}, status, headers)


def invalid(message, code="invalid_request"):
    return Denied(code, message, 400)


def check_body(body):
    if not isinstance(body, dict):
        raise invalid("Send a JSON object")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise invalid("messages must be a non-empty array")
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str) or message["role"] not in ROLES:
            raise invalid("Each message needs a supported role")
        if not isinstance(message.get("content"), (str, list, type(None))):
            raise invalid("Message content must be a string or an array of parts")
    if body.get("n") is not None and (type(body["n"]) is not int or body["n"] != 1):
        raise invalid("n must be 1", "unsupported_parameter")
    if not isinstance(body.get("model", "auto"), str):
        raise invalid("model must be a string")
    if body.get("stream") is not None and type(body["stream"]) is not bool:
        raise invalid("stream must be a boolean")
    if body.get("tools") is not None and not isinstance(body["tools"], list):
        raise invalid("tools must be an array")
    if body.get("stream_options") is not None and not isinstance(body["stream_options"], dict):
        raise invalid("stream_options must be an object")
    options = body.get("stream_options") or {}
    if "include_usage" in options and type(options["include_usage"]) is not bool:
        raise invalid("include_usage must be a boolean")
    limit = next((body[k] for k in ("max_completion_tokens", "max_tokens") if body.get(k) is not None),
                 settings.DEFAULT_OUTPUT)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise invalid("max_tokens must be a positive integer")
    return min(limit, settings.MAX_OUTPUT)


async def authenticate(request, call):
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    team = await asyncio.to_thread(db.authenticate, key.strip()) if scheme.lower() == "bearer" and key else None
    if not team:
        raise Denied("invalid_api_key", "Provide a valid Tomato API key as a bearer token", 401)
    call.team = team
    return team


async def rate_limit(call):
    if call.pinned:
        return
    try:
        await limits.rate_limit(gw.redis, call.team["key_id"], call.team["rpm"], call.id)
    except (RedisError, OSError, TimeoutError):
        gw.stats["limiter_degraded"] += 1
        gw.local.check(call.team["key_id"], call.team["rpm"])


async def apply_prompt(call, body):
    """{"tomato": {"prompt": {"name", "variables", "version"?}}} renders a registry prompt as the system message."""
    extension = body.pop("tomato", None)
    if extension is None:
        return
    reference = extension.get("prompt") if isinstance(extension, dict) else None
    try:
        reference = prompts.Reference.model_validate(reference)
        prompt = await asyncio.to_thread(prompts.resolve, reference.name, reference.variables, reference.version)
    except HTTPException as exc:
        raise Denied("invalid_prompt", str(exc.detail), exc.status_code) from None
    except ValueError:
        raise invalid("tomato.prompt needs a name, string variables and an optional version", "invalid_prompt") from None
    text, count = guard.redact(prompt["text"])
    call.redactions += count
    call.prompt = f"{prompt['name']}:v{prompt['version']}"
    body["messages"] = [{"role": "system", "content": text}, *body["messages"]]


async def plan(call, body, limit):
    """Rank providers. A known model goes first but keeps fallbacks. Anything else follows the policy."""
    items = settings.providers()
    requested = body.get("model", "auto")
    named = next((p for p in items if requested in (p.model, p.name)), None)
    if named and call.pinned:
        return [named], None
    quality, experiments = await gw.config()
    policy = call.team["routes"].get(call.route, call.team["policy"])
    size = limits.estimate_tokens(body)
    if policy == "fastest":
        measured = await asyncio.gather(*(gw.breaker.latency(p.name) for p in items))
        speed = {p.name: p.baseline_ms if ms is None else ms for p, ms in zip(items, measured, strict=True)}
        ranked = sorted(items, key=lambda p: speed[p.name])
    elif policy == "quality":
        ranked = sorted(items, key=lambda p: -quality.get(p.model, p.quality))
    else:
        ranked = sorted(items, key=lambda p: limits.cost(p, size, min(limit, 256)))
    shadow = None
    live = {e["kind"]: e for e in experiments if e["route"] in (call.route, "*")}
    if not named and "ab" in live:
        test = live["ab"]
        # Sticky by conversation, so one refund never switches arms halfway through.
        bucket = int(hashlib.sha256(f"{test['id']}:{call.run_id or call.id}".encode()).hexdigest()[:8], 16) % 10000
        call.variant = "B" if bucket < test["percent"] * 100 else "A"
        named = next((p for p in items if p.model == test["candidate" if call.variant == "B" else "control"]), None)
    if "shadow" in live and random.random() * 100 < live["shadow"]["percent"]:
        shadow = live["shadow"]
    if named:
        ranked = [named] + [p for p in ranked if p is not named]
    return ranked, shadow


def allowance(call, provider, later):
    """Seconds this attempt may wait for a first token, keeping some of the deadline for the providers after it."""
    left = settings.DEADLINE_S - (time.monotonic() - call.started)
    return min(provider.timeout_s, max(left - FALLBACK_RESERVE_S * later, left / (later + 1)))


async def exhausted(errors, skipped, denied):
    """One error that is true of every provider, not only of the first one tried."""
    statuses = [e.status for e in errors] + [429 for reason in skipped.values() if reason == "rate_limited"]
    if denied and not statuses:
        return denied
    waits = [e.retry_after for e in errors] + [await gw.breaker.wait(name) for name in skipped]
    wait = min((w for w in waits if w), default=None)
    if statuses and all(s in REJECTED for s in statuses):
        return UpstreamError(400)
    return UpstreamError(429 if statuses and all(s == 429 for s in statuses) else 503, retry_after=wait)


async def dispatch(call, body, limit, order, *, collect):
    """Try providers in order. Returns (stream, hold, answer) after the first usable event, or raises."""
    errors, skipped, denied = [], {}, None
    # Open circuits go to the back of the queue. They get an early probe only if nobody else can answer.
    queue = deque((provider, False) for provider in order)
    while queue:
        provider, last_resort = queue.popleft()

        def record(status, started=None, *, provider=provider):
            elapsed = (time.monotonic() - started) * 1000 if started else 0
            call.attempts.append({"provider": provider.name, "model": provider.model, "status": status,
                                  "latency_ms": round(elapsed, 2)})

        if provider.name in call.chaos or provider.model in call.chaos:
            # Request-local: it never touches shared circuit state or the network.
            record("chaos_injected")
            continue
        if last_resort:
            if not await gw.breaker.claim(provider.name):
                continue
            gate = "last_resort"
        else:
            gate = await gw.breaker.allow(provider.name)
        if gate in ("open", "rate_limited"):
            record("circuit_open" if gate == "open" else gate)
            skipped[provider.name] = gate
            if gate == "open":
                queue.append((provider, True))
            continue
        payload = build_payload(body, provider, limit)
        for tried in range(2):
            patience = allowance(call, provider, sum(not late for _, late in queue))
            if patience <= 0:
                record("deadline_exceeded")
                errors.append(UpstreamError("deadline_exceeded"))
                await gw.breaker.abandon(provider.name, gate)
                break
            try:
                hold = await asyncio.to_thread(limits.reserve, call.team, call.id, provider, payload, limit)
            except Denied as exc:
                denied = denied or exc
                record(exc.code)
                await gw.breaker.abandon(provider.name, gate)
                break
            others = any(not late and not {p.name, p.model} & call.chaos for p, late in queue)
            stream, started = Stream(gw.client, provider, payload, accept_empty=not others), time.monotonic()
            try:
                await stream.open(patience, provider.silence_s if others else None)
                answer = await stream.collect() if collect else None
                if collect or gate == "closed":
                    await gw.breaker.success(provider.name, gate, stream.wait_ms)
            except UpstreamError as exc:
                call.upstream_ms += (time.monotonic() - started) * 1000
                record(exc.status, started)
                await stream.close()
                # An error before generation costs nothing. A stream that broke may be billed, so keep its hold.
                await asyncio.to_thread(settle, call, hold, stream, exc.sent)
                # A wait that our own deadline cut short says little about the provider.
                rushed = exc.status == "timeout" and patience < min(provider.timeout_s, FALLBACK_RESERVE_S)
                state = gate
                if exc.counts and not rushed:
                    state = await gw.breaker.failure(provider.name, gate, f"{call.id}:{tried}",
                                                            weight=2 if exc.status == "timeout" else 1)
                    if state == "open":
                        log.warning("Circuit open for %s after %s", provider.name, exc.status)
                else:
                    await gw.breaker.abandon(provider.name, gate)
                if exc.retry and tried == 0 and state == "closed" and (exc.retry_after or 0) <= 2:
                    pause = max(exc.retry_after or 0, random.uniform(0.1, 0.3))
                    call.upstream_ms += pause * 1000
                    await asyncio.sleep(pause)
                    continue
                if exc.status == 429 and exc.retry_after:
                    await gw.breaker.pause(provider.name, exc.retry_after)
                errors.append(exc)
                break
            except BaseException:  # The caller disconnected, or the server is stopping.
                record("cancelled", started)
                settle(call, hold, stream, True)
                await asyncio.shield(stream.close())
                await asyncio.shield(gw.breaker.abandon(provider.name, gate))
                raise
            call.provider = provider
            call.provider_gate = gate
            record("ok", started)
            if collect:
                call.ttft_ms = call.ttft_ms or (started - call.started) * 1000 + stream.wait_ms
                call.upstream_ms += (time.monotonic() - started) * 1000
                await stream.close()
                await asyncio.to_thread(settle, call, hold, stream, True)
            else:
                call.upstream_ms += stream.wait_ms
            return stream, hold, answer
    raise await exhausted(errors, skipped, denied)


def settle(call, hold, stream, billable):
    """Charge what the provider reported. Unknown usage keeps the reservation as pending spend."""
    if stream.usage:
        call.cost += limits.settle(hold, stream.provider, stream.usage)
        call.inputs += stream.usage.get("prompt_tokens") or 0
        call.outputs += stream.usage.get("completion_tokens") or 0
    elif not billable:
        limits.release(hold)


def envelope(call, model=None):
    return {"id": "chatcmpl-" + call.id, "created": int(call.at), "model": model or call.provider.model}


def frame(value):
    return b"data: " + json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"


def wants_usage(body):
    return bool((body.get("stream_options") or {}).get("include_usage"))


def replay(call, answer, include_usage):
    """Send a complete, already validated or cached answer as a normal chat.completion.chunk stream."""
    base = {**envelope(call, answer["model"]), "object": "chat.completion.chunk"}
    choice = answer["choices"][0]
    delta = {k: v for k, v in choice["message"].items() if v is not None}
    if delta.get("tool_calls"):
        delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
    yield frame({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
    yield frame({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]})
    if include_usage:
        yield frame({**base, "choices": [], "usage": answer["usage"]})
    yield b"data: [DONE]\n\n"


def respond(call, body, answer):
    call.first_byte()
    call.finish(200)
    headers = {**call.headers(), "x-tomato-cost-inr": f"{call.cost:.6f}"}
    if body.get("stream"):
        return StreamingResponse(replay(call, answer, wants_usage(body)), media_type="text/event-stream",
                                 headers={**headers, "cache-control": "no-cache", "x-accel-buffering": "no"})
    return JSONResponse(answer, headers=headers)


async def relay(call, body, stream, hold, after):
    """Forward chunks as they arrive. Once this starts, a failure ends the stream without [DONE]."""
    base = {**envelope(call), "object": "chat.completion.chunk"}
    status, error, text, tools = 499, "client_disconnected", [], []
    try:
        async for chunk in stream.chunks():
            choices = []
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                text.append(delta.get("content") or "")
                for i, part in enumerate(delta.get("tool_calls") or []):
                    part.setdefault("index", i)
                    tools.append(part)
                choices.append({"index": choice.get("index", 0), "delta": delta,
                                "finish_reason": choice.get("finish_reason"),
                                **({"logprobs": choice["logprobs"]} if choice.get("logprobs") else {})})
            if choices:
                yield frame({**base, "choices": choices})
        if call.provider_gate != "closed":
            await gw.breaker.success(call.provider.name, call.provider_gate, stream.wait_ms)
        # Settle before the terminator, so a caller that saw [DONE] also sees its spend.
        settled, hold = hold, None
        await asyncio.to_thread(settle, call, settled, stream, True)
        if wants_usage(body):
            yield frame({**base, "choices": [], "usage": stream.usage})
        status, error = 200, None
        yield b"data: [DONE]\n\n"
    except UpstreamError as exc:
        status, error = 502, str(exc.status)
        call.attempts[-1]["status"] = error
        await gw.breaker.failure(call.provider.name, call.provider_gate, call.id)
        yield frame({"error": {"message": "The provider stream was interrupted", "type": "server_error",
                               "param": None, "code": "upstream_interrupted"}})
    finally:
        if hold:
            settle(call, hold, stream, True)
        if status == 499 and call.provider_gate != "closed":
            await asyncio.shield(gw.breaker.abandon(call.provider.name, call.provider_gate))
        call.finish(status, error)
        if status == 200:
            after({"choices": [{"index": 0, "finish_reason": stream.finish or "stop",
                                "message": {"role": "assistant", "content": "".join(text), "tool_calls": tools or None}}],
                   "usage": stream.usage})
        await asyncio.shield(stream.close())


async def shadow_call(call, body, limit, test, answer):
    """Replay the redacted request on a candidate after the caller has been served. Store no content."""
    if gw.shadow_slots.locked():
        gw.stats["shadow_skipped"] += 1
        return
    async with gw.shadow_slots:
        provider = next((p for p in settings.providers() if p.model == test["candidate"]), None)
        if not provider or provider.model == call.provider.model:
            return
        ghost = Call.__new__(Call)
        ghost.cost, ghost.inputs, ghost.outputs = 0.0, 0, 0
        payload, started = build_payload(body, provider, limit), time.monotonic()
        error = similarity = same = None
        primary = answer["choices"][0]["message"]
        try:
            hold = await asyncio.to_thread(limits.reserve, call.team, "shadow:" + call.id, provider, payload, limit)
            stream = Stream(gw.client, provider, payload)
            sent = True
            try:
                await stream.open()
                reply = (await stream.collect())["choices"][0]["message"]
            except UpstreamError as exc:
                sent = exc.sent
                raise
            finally:
                await stream.close()
                await asyncio.to_thread(settle, ghost, hold, stream, sent)
            elapsed = (time.monotonic() - started) * 1000
            names = [sorted(n for c in m.get("tool_calls") or [] if (n := (c.get("function") or {}).get("name")))
                     for m in (primary, reply)]
            same = int(names[0] == names[1])
            encoder = await gw.encoder()
            if encoder and primary.get("content") and reply.get("content"):
                a, b = await asyncio.to_thread(lambda: [encoder.embed(m["content"][:2000]) for m in (primary, reply)])
                similarity = float(a @ b)
        except UpstreamError as exc:
            error, elapsed = str(exc.status), (time.monotonic() - started) * 1000
        except Denied as exc:
            error, elapsed = exc.code, 0

        def write():
            with closing(db.connect()) as sql, sql:
                sql.execute("INSERT OR IGNORE INTO shadow_results VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (call.id, test["id"], time.time(), call.provider.model, provider.model, similarity, same,
                             call.attempts[-1]["latency_ms"], round(elapsed, 2), call.cost, ghost.cost, error))
        await asyncio.to_thread(write)


async def structured(call, body, limit, order, validator):
    """Validate locally, whatever the provider claims to enforce. One repair turn, then a clear error."""
    _, _, answer = await dispatch(call, body, limit, order, collect=True)
    problem = guard.validation_error(validator, answer)
    if not problem:
        return answer
    repair = {**body, "messages": [
        *body["messages"], {"role": "assistant", "content": answer["choices"][0]["message"].get("content") or ""},
        {"role": "user", "content": "That reply failed validation. " + problem +
         " Return only corrected JSON that satisfies the schema: " +
         json.dumps(validator.schema, ensure_ascii=False)[:4000]}]}
    repair, count = guard.sanitize(repair)
    call.redactions += count
    # Ask the provider that answered, so one repair never pays for the failed ones again.
    order = sorted(order, key=lambda p: p is not call.provider)
    first_attempts = call.attempts
    call.attempts = []
    try:
        _, _, answer = await dispatch(call, repair, limit, order, collect=True)
    finally:
        call.attempts = first_attempts + [{**a, "repair": True} for a in call.attempts]
    if guard.validation_error(validator, answer):
        raise Denied("schema_validation_failed", "The model output did not match the schema after one repair", 502)
    return answer


@app.post("/v1/chat/completions")
async def chat(request: Request):
    call = Call(request)
    try:
        team = await authenticate(request, call)
        await rate_limit(call)
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise Denied("request_too_large", "The request body exceeds 4 MB", 413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise invalid("The body is not valid JSON") from None
        limit = check_body(body)
        call.streaming = bool(body.get("stream"))
        validator = guard.schema_validator(body)
        model = body.get("model", "auto")
        body, call.redactions = guard.sanitize(body)
        body["model"] = model
        encoder = await gw.encoder()
        if team["blocked_topics"]:
            await asyncio.to_thread(guard.enforce_topics, body["messages"], team["blocked_topics"], encoder)
        if settings.TRACE_PREVIEW:
            call.preview = " ".join((guard.message_text(body["messages"], ("user",)) or [""])[-1].split())[:200]
        await apply_prompt(call, body)

        order, test = await plan(call, body, limit)
        key = None
        if encoder and not (call.pinned or call.chaos):
            key = cache.scope(team, call.route, body, call.redactions, (order[0].name, order[0].model), call.variant)
        if key:
            answer, call.similarity = await asyncio.to_thread(cache.lookup, encoder, key, team["cache_threshold"])
            call.cache = "hit" if answer else "miss"
            if answer:
                call.provider = order[0]
                return respond(call, body, {
                    **envelope(call, answer["model"]), "object": "chat.completion", "choices": answer["choices"],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})

        def after(answer):
            # A fallback answer is not what this route's policy chose, so do not keep serving it from cache.
            if key and not call.fallback:
                gw.background(asyncio.to_thread(
                    cache.save, encoder, key, team["cache_ttl"], {**answer, "model": call.provider.model}))
            if test and not call.pinned:
                gw.background(shadow_call(call, body, limit, test, answer))

        if validator:
            answer = await structured(call, body, limit, order, validator)
        elif call.streaming:
            stream, hold, _ = await dispatch(call, body, limit, order, collect=False)
            call.first_byte()
            return StreamingResponse(relay(call, body, stream, hold, after), media_type="text/event-stream",
                                     headers={**call.headers(), "cache-control": "no-cache", "x-accel-buffering": "no"})
        else:
            _, _, answer = await dispatch(call, body, limit, order, collect=True)
        call.overhead_ms = max(0.0, (time.monotonic() - call.started) * 1000 - call.upstream_ms)
        after(answer)
        return respond(call, body, {**envelope(call), "object": "chat.completion", **answer})
    except Denied as exc:
        return failure(call, exc.status, exc.code, exc.message, exc.retry)
    except UpstreamError as exc:
        if exc.status in REJECTED:
            return failure(call, 400, "provider_rejected_request", "Every provider rejected this request's parameters")
        if exc.status == 429:
            return failure(call, 429, "providers_rate_limited", "Every provider is rate limited", exc.retry_after or 5)
        return failure(call, 503, "providers_unavailable", "No provider could complete this request", exc.retry_after or 5)
    except asyncio.CancelledError:
        call.finish(499, "client_disconnected")
        raise
    except Exception as exc:  # noqa: BLE001 - never leak internals or prompt text into a response or log
        log.error("Request %s failed: %s", call.id, type(exc).__name__, exc_info=settings.DEBUG)
        return failure(call, 500, "internal_error", "The gateway hit an internal error")


@app.get("/v1/models")
async def models(request: Request):
    call = Call(request)
    try:
        await authenticate(request, call)
    except Denied as exc:
        return JSONResponse({"error": {"message": exc.message, "type": "authentication_error", "param": None,
                                       "code": exc.code}}, exc.status)
    items = [{"id": p.model, "object": "model", "created": 0, "owned_by": p.name} for p in settings.providers()]
    return {"object": "list", "data": [*items, {"id": "auto", "object": "model", "created": 0, "owned_by": "tomato"}]}


@app.get("/healthz")
async def health():
    states = await asyncio.gather(*(gw.breaker.state(p.name) for p in settings.providers()))
    return {"status": "ok", "circuits": {p.name: s for p, s in zip(settings.providers(), states, strict=True)},
            "semantic_cache": bool(gw._encoder)}


@app.get("/metrics")
async def metrics():
    values = {**gw.stats, "traces_published": gw.publisher.published, "traces_dropped": gw.publisher.dropped,
              "trace_queue_depth": gw.publisher.queue.qsize()}
    return PlainTextResponse("".join(f"tomato_{name} {value}\n" for name, value in sorted(values.items())))


HOP = {"host", "connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailer", "content-length",
       "proxy-authorization", "proxy-authenticate"}


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], include_in_schema=False)
async def control_plane(path: str, request: Request):
    """One public origin. Admin, evaluator hooks and console assets are served by the control process."""
    if path.startswith("v1/"):
        return JSONResponse({"error": {"message": "Unknown endpoint", "type": "invalid_request_error", "param": None,
                                       "code": "not_found"}}, 404)
    upstream = gw.client.build_request(
        request.method, settings.CONTROL_URL + "/" + path, params=request.query_params, content=await request.body(),
        headers=[(k, v) for k, v in request.headers.items() if k not in HOP], timeout=httpx.Timeout(240, connect=3))
    try:
        response = await gw.client.send(upstream, stream=True)
    except httpx.HTTPError:
        return JSONResponse({"detail": "The control plane is unavailable. Model traffic is unaffected."}, 503)

    async def content():
        try:
            async for data in response.aiter_raw():
                yield data
        finally:
            await response.aclose()
    return StreamingResponse(content(), response.status_code,
                             {k: v for k, v in response.headers.items() if k not in HOP})
