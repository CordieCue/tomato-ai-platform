"""The public contract, checked with the official OpenAI SDK and raw HTTP against scripted providers."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import httpx
import pytest
from openai import OpenAI

from tomato import breaker, db, gateway

TOOL = {"type": "function", "function": {"name": "get_order", "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}}}}
SCHEMA = {"type": "json_schema", "json_schema": {"name": "verdict", "schema": {
    "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}}}


def sdk(p, key):
    return OpenAI(base_url=p.url + "/v1", api_key=key, max_retries=0)


def events(response):
    return [line[6:] for line in response.text.split("\n") if line.startswith("data: ")]


# M1: API compatibility

def test_sdk_json_stream_and_usage(platform):
    client = sdk(platform, platform.team())
    reply = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "hi"}])
    assert reply.choices[0].message.content == "All good." and reply.choices[0].finish_reason == "stop"
    assert (reply.usage.prompt_tokens, reply.usage.completion_tokens) == (40, 10)
    chunks = list(client.chat.completions.create(model="auto", stream=True, stream_options={"include_usage": True},
                                                 messages=[{"role": "user", "content": "hi"}]))
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == "All good."
    assert chunks[-1].usage.total_tokens == 50 and not chunks[-1].choices
    assert len({c.id for c in chunks}) == 1


def test_usage_chunk_only_when_requested_and_done_terminates(platform):
    lines = events(platform.chat(platform.team(), stream=True))
    assert lines[-1] == "[DONE]" and all(json.loads(line)["choices"] for line in lines[:-1])


@pytest.mark.parametrize("stream", [False, True])
def test_tool_call_round_trip(platform, stream):
    platform.providers.script["alpha"].append({"name": "get_order", "arguments": {"order_id": "T101"}})
    client = sdk(platform, platform.team())
    user = {"role": "user", "content": "Where is T101?"}
    result = client.chat.completions.create(model="auto", messages=[user], tools=[TOOL], stream=stream)
    if stream:
        parts = [t for c in result if c.choices for t in c.choices[0].delta.tool_calls or []]
        name = "".join(t.function.name or "" for t in parts)
        arguments, call_id = "".join(t.function.arguments or "" for t in parts), parts[0].id
    else:
        call = result.choices[0].message.tool_calls[0]
        name, arguments, call_id = call.function.name, call.function.arguments, call.id
        assert result.choices[0].finish_reason == "tool_calls"
    assert name == "get_order" and json.loads(arguments) == {"order_id": "T101"} and call_id == "call_1"
    history = [user, {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]},
        {"role": "tool", "tool_call_id": call_id, "content": '{"status":"delivered"}'}]
    assert client.chat.completions.create(model="auto", messages=history, tools=[TOOL]).choices[0].message.content
    assert platform.providers.calls("alpha")[-1]["messages"][-1]["tool_call_id"] == "call_1"


@pytest.mark.parametrize("body,code", [({"messages": []}, 400), ({"messages": "hi"}, 400), ({"n": 2}, 400),
                                       ({"max_tokens": 0}, 400), ({"response_format": {"type": "xml"}}, 400)])
def test_bad_requests_use_openai_errors(platform, body, code):
    response = platform.chat(platform.team(), **body)
    assert response.status_code == code and response.json()["error"]["type"] == "invalid_request_error"
    assert not platform.providers.seen


def test_auth(platform):
    assert platform.chat("tm_wrong").status_code == 401
    assert platform.http.post("/v1/chat/completions", json={}).json()["error"]["code"] == "invalid_api_key"


# M2: routing and resilience

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failed,winner", [("alpha", "beta"), ("beta", "alpha")])
def test_chaos_succeeds_in_both_directions(platform, failed, winner, stream):
    model = "small" if failed == "alpha" else "large"  # even when the caller names the failed provider's model
    response = platform.chat(platform.team(), model=model, stream=stream,
                             headers={"X-Tomato-Chaos": f"fail-provider={failed}"})
    assert response.status_code == 200 and response.headers["x-tomato-provider"] == winner
    assert not platform.providers.calls(failed)
    assert platform.redis.exists("cb:" + failed) == 0
    trace = platform.traces()[-1]
    assert trace["fallback"] == 1 and json.loads(trace["attempts"])[0]["status"] == "chaos_injected"


def test_provider_names_match_chaos_names(platform):
    assert platform.http.get("/api/eval/providers").json() == {"providers": ["alpha", "beta"]}


@pytest.mark.parametrize("fault,tries", [(500, 2), (503, 2), (429, 2), (401, 1), ("hang", 1), ("error_after_role", 1)])
@pytest.mark.parametrize("stream", [False, True])
def test_falls_back_before_first_token(platform, fault, tries, stream):
    platform.providers.script["alpha"].extend([fault] * 2)
    response = platform.chat(platform.team(), stream=stream)
    assert response.status_code == 200 and response.headers["x-tomato-provider"] == "beta"
    assert len(platform.providers.calls("alpha")) == tries
    assert "echo" not in response.text


def test_one_retry_recovers_without_fallback(platform):
    platform.providers.script["alpha"].append(500)
    response = platform.chat(platform.team())
    assert response.headers["x-tomato-provider"] == "alpha" and response.headers["x-tomato-fallback"] == "false"


def test_broken_stream_never_looks_complete(platform):
    platform.providers.script["alpha"].append("die_midway")
    lines = events(platform.chat(platform.team(), stream=True))
    assert "[DONE]" not in lines and json.loads(lines[-1])["error"]["code"] == "upstream_interrupted"
    assert not platform.providers.calls("beta")  # switching now would splice two answers together
    row = platform.ledger()[-1]
    assert row["status"] == "pending"  # usage is unknown, so the reservation stays charged
    assert platform.traces()[-1]["status"] == 502


def test_json_caller_survives_broken_stream(platform):
    platform.providers.script["alpha"].append("die_midway")
    response = platform.chat(platform.team())
    assert response.json()["choices"][0]["message"]["content"] == "All good."
    assert response.headers["x-tomato-provider"] == "beta"


def test_breaker_opens_probes_and_closes(platform):
    platform.monkeypatch.setattr(breaker, "COOLDOWN", 0.6)
    platform.providers.script["alpha"].extend([500] * 7)
    key = platform.team()
    for _ in range(3):
        assert platform.chat(key).headers["x-tomato-provider"] == "beta"
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "open"
    before = len(platform.providers.calls("alpha"))
    assert before == 5  # the fifth failure opened the circuit, so the third request did not retry
    assert platform.chat(key).status_code == 200 and len(platform.providers.calls("alpha")) == before
    time.sleep(0.7)
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "half_open"
    platform.chat(key)  # the probe fails and doubles the cooldown
    assert len(platform.providers.calls("alpha")) == before + 1
    time.sleep(0.7)
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "open"
    time.sleep(0.6)
    platform.providers.script["alpha"].clear()
    assert platform.chat(key).headers["x-tomato-provider"] == "alpha"
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "closed"


def test_only_one_caller_wins_the_probe(platform):
    platform.redis.hset("cb:alpha", mapping={"open_until": 1, "cooldown": 1})
    replies = [platform.redis.eval(breaker.ALLOW, 1, "cb:alpha", 95) for _ in range(5)]
    assert replies.count(b"half_open") == 1 and replies.count(b"open") == 4


def test_all_providers_down_is_a_clear_503(platform):
    for name in ("alpha", "beta"):
        platform.providers.script[name].extend([500] * 2)
    response = platform.chat(platform.team())
    assert response.status_code == 503 and response.headers["retry-after"]
    assert all(row["status"] != "pending" for row in platform.ledger())


def test_policies_choose_different_providers(platform):
    created = platform.admin("POST", "/api/teams", json={"name": "Routing", "routes": {"vip": "quality", "chat": "fastest"}})
    key = created.json()["api_key"]
    for route, provider in (("default", "alpha"), ("vip", "beta")):
        assert platform.chat(key, headers={"X-Tomato-Route": route}).headers["x-tomato-provider"] == provider
    # Pin both measurements: live timings on a busy machine would make this a coin toss.
    platform.redis.mset({"lat:alpha": 900, "lat:beta": 100})
    assert platform.chat(key, headers={"X-Tomato-Route": "chat"}).headers["x-tomato-provider"] == "beta"
    platform.redis.mset({"lat:alpha": 100, "lat:beta": 5000})
    assert platform.chat(key, headers={"X-Tomato-Route": "chat"}).headers["x-tomato-provider"] == "alpha"
    assert platform.chat(key, model="large").headers["x-tomato-provider"] == "beta"


# M3: budgets and limits

def test_rpm_is_exact_under_concurrency(platform):
    key = platform.team(rpm=5)
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(lambda _: platform.chat(key).status_code, range(12)))
    assert codes.count(200) == 5 and codes.count(429) == 7
    denied = platform.chat(key)
    assert denied.json()["error"]["code"] == "rate_limit_exceeded" and 1 <= int(denied.headers["retry-after"]) <= 60


def test_budget_denies_and_ledger_matches_provider_usage(platform):
    key = platform.team(budget_inr=0.02)
    codes = [platform.chat(key, max_tokens=100).status_code for _ in range(60)]
    assert codes[0] == 200 and codes[-1] == 429
    rows = [r for r in platform.ledger() if r["status"] == "settled"]
    assert len(rows) == codes.count(200)
    assert all((r["input_tokens"], r["output_tokens"], r["amount"]) == (40, 10, 40 * 10 + 10 * 20) for r in rows)
    with closing(db.connect()) as sql:
        balance = sql.execute("SELECT amount,tokens FROM balances").fetchone()
    assert tuple(balance) == (sum(r["amount"] for r in rows), sum(r["tokens"] for r in rows))
    assert balance[0] <= 0.02 * db.MILLION
    error = platform.chat(key, max_tokens=100).json()["error"]
    assert error["code"] == "budget_exceeded" and error["type"] == "insufficient_quota"


def test_disconnect_keeps_liability_and_traces_499(platform):
    platform.providers.script["alpha"].append("slow")
    key = platform.team()
    with httpx.stream("POST", platform.url + "/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                      json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as response:
        next(response.iter_lines())
    time.sleep(0.4)
    assert platform.ledger()[-1]["status"] == "pending"
    assert platform.traces()[-1]["status"] == 499


# M4: semantic cache

@pytest.fixture
def cached(platform):
    if not platform.http.get("/healthz").json()["semantic_cache"]:
        pytest.skip("run python scripts/encoder.py to enable cache tests")
    return platform


def settle_cache():
    time.sleep(0.15)


def test_cache_paraphrase_isolation_and_near_miss(cached):
    key, other = cached.team(), cached.team()
    assert cached.chat(key, "What is the capital of France?").headers["x-tomato-cache"] == "miss"
    settle_cache()
    calls = len(cached.providers.seen)
    hit = cached.chat(key, "Tell me France's capital")
    assert hit.headers["x-tomato-cache"] == "hit" and hit.json()["usage"]["total_tokens"] == 0
    assert hit.json()["choices"][0]["message"]["content"] == "All good."
    streamed = events(cached.chat(key, "what's the capital of france", stream=True))
    assert streamed[-1] == "[DONE]" and len(cached.providers.seen) == calls
    assert cached.chat(other, "What is the capital of France?").headers["x-tomato-cache"] == "miss"
    assert cached.chat(key, "What is the capital of Germany?").headers["x-tomato-cache"] == "miss"
    cached.traces()
    digest = cached.admin("GET", "/api/overview?hours=1").json()
    assert digest["cache_hits"] == 2 and digest["cache_lookups"] == 5 and digest["cache_hit_rate"] == 0.4


def test_cache_bypasses_private_and_tool_requests(cached):
    key = cached.team()
    for _ in range(2):
        assert cached.chat(key, "Refund policy for 9876543210").headers["x-tomato-cache"] == "bypass"
        assert cached.chat(key, "Refund policy", tools=[TOOL]).headers["x-tomato-cache"] == "bypass"
        assert cached.chat(key, "What is the refund policy", temperature=1).headers["x-tomato-cache"] == "bypass"


def test_cache_ttl_expires(cached):
    key = cached.admin("POST", "/api/teams", json={"name": "Short", "cache_ttl": 1}).json()["api_key"]
    cached.chat(key, "What is the refund policy?")
    settle_cache()
    assert cached.chat(key, "What is the refund policy?").headers["x-tomato-cache"] == "hit"
    time.sleep(1.1)
    assert cached.chat(key, "What is the refund policy?").headers["x-tomato-cache"] == "miss"


# M5: guardrails

def test_pii_never_reaches_provider_or_trace_store(platform):
    secrets = ["9876543210", "+91 98765 43210", "asha@example.com", "1234 5678 9012", "ABCDE1234F"]
    messages = [{"role": "user", "content": "I am " + ", ".join(secrets[:3])},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function", "function": {
                    "name": "f", "arguments": json.dumps({"id": secrets[3]})}}]},
                {"role": "tool", "tool_call_id": "c", "content": json.dumps({"pan": secrets[4]})}]
    response = platform.chat(platform.team(), messages=messages, headers={"X-Tomato-Run-Id": "run-9876543210"})
    assert response.status_code == 200
    upstream = json.dumps(platform.providers.calls()[-1])
    stored = json.dumps(platform.traces())
    for secret in secrets:
        assert secret not in upstream and secret not in stored
    assert "[AADHAAR]" in upstream and "[PAN]" in upstream and "[EMAIL]" in upstream and upstream.count("[PHONE]") == 2
    assert platform.traces()[-1]["redactions"] >= 5


def test_blocked_topic_makes_no_provider_call(platform):
    key = platform.team(blocked_topics=["gambling"])
    for text in ("Best gambling tips", "Which casino has good odds?", "Give me GAM\u200bBLING advice"):
        response = platform.chat(key, text)
        assert response.status_code == 403 and response.json()["error"]["code"] == "content_policy_violation"
    assert not platform.providers.seen
    assert platform.chat(key, "Where is my biryani?").status_code == 200


def test_schema_repairs_exactly_once(platform):
    platform.providers.script["alpha"].extend(['{"ok": "maybe"}', '```json\n{"ok": true}\n```'])
    response = platform.chat(platform.team(), response_format=SCHEMA)
    assert json.loads(response.json()["choices"][0]["message"]["content"]) == {"ok": True}
    assert len(platform.providers.seen) == 2 and "failed validation" in platform.providers.seen[1][1]["messages"][-1]["content"]
    assert sum(r["status"] == "settled" for r in platform.ledger()) == 2  # both calls are billed
    assert [a.get("repair", False) for a in json.loads(platform.traces()[-1]["attempts"])] == [False, True]


def test_schema_exhaustion_is_an_error(platform):
    platform.providers.default = "not json"
    response = platform.chat(platform.team(), response_format=SCHEMA, stream=True)
    assert response.status_code == 502 and response.json()["error"]["code"] == "schema_validation_failed"
    assert len(platform.providers.seen) == 2


# M6: prompt registry through the gateway

def test_promotion_changes_live_prompt_without_restart(platform):
    key = platform.team()
    body = {"tomato": {"prompt": {"name": "refund", "variables": {"brand": "Tomato", "refund_window_hours": "48"}}}}
    first = platform.chat(key, **body)
    assert first.headers["x-tomato-prompt"] == "refund:v1"
    assert platform.admin("POST", "/api/prompts/refund/promote", json={"version": 2}).status_code == 200
    second = platform.chat(key, **body)
    assert second.headers["x-tomato-prompt"] == "refund:v2"
    prompts = [call["messages"][0]["content"] for call in platform.providers.calls()]
    assert "Tomato" in prompts[0] and prompts[0] != prompts[1] and "tomato" not in platform.providers.calls()[0]
    assert platform.chat(key, tomato={"prompt": {"name": "missing"}}).status_code == 404


# M7: traces never block or fail a request

def test_trace_outage_does_not_affect_requests(platform):
    class Dead:
        def pipeline(self, **_):
            raise ConnectionError("queue down")
    key = platform.team()
    platform.monkeypatch.setattr(gateway.gw.publisher, "redis", Dead())
    started = time.monotonic()
    assert platform.chat(key).status_code == 200 and time.monotonic() - started < 1
    assert platform.ledger()[-1]["status"] == "settled"


def test_redis_outage_degrades_but_serves(platform):
    key = platform.team(rpm=2)

    class Down:
        def __getattr__(self, _):
            async def fail(*a, **k):
                raise ConnectionError("redis down")
            return fail
    platform.monkeypatch.setattr(gateway.gw, "redis", Down())
    platform.monkeypatch.setattr(gateway.gw.breaker, "redis", Down())
    assert [platform.chat(key).status_code for _ in range(3)] == [200, 200, 429]


# Bonus: experiments

def test_ab_split_is_sticky_and_reported(platform):
    key = platform.team()
    body = {"kind": "ab", "route": "chat", "control": "small", "candidate": "large", "percent": 50}
    assert platform.admin("POST", "/api/experiments", json=body).status_code == 201
    seen = {}
    for run in [f"run{i}" for i in range(12)] * 2:
        reply = platform.chat(key, headers={"X-Tomato-Route": "chat", "X-Tomato-Run-Id": run})
        assert seen.setdefault(run, reply.headers["x-tomato-variant"]) == reply.headers["x-tomato-variant"]
        assert reply.headers["x-tomato-provider"] == {"A": "alpha", "B": "beta"}[reply.headers["x-tomato-variant"]]
    assert set(seen.values()) == {"A", "B"}
    platform.traces()
    report = platform.admin("GET", "/api/experiments").json()["experiments"][0]["report"]
    assert report["A"]["requests"] + report["B"]["requests"] == 24


def test_shadow_runs_after_the_reply_and_reports(platform):
    key = platform.team()
    platform.admin("POST", "/api/experiments", json={"kind": "shadow", "control": "small", "candidate": "large", "percent": 100})
    platform.providers.script["beta"].append("All good.")
    reply = platform.chat(key, "call 9876543210")
    assert reply.headers["x-tomato-provider"] == "alpha"
    time.sleep(0.6)
    assert "9876543210" not in json.dumps(platform.providers.calls("beta"))
    report = platform.admin("GET", "/api/experiments").json()["experiments"][0]["report"]
    assert report["samples"] == 1 and report["errors"] == 0 and report["same_action_rate"] == 1


@pytest.mark.parametrize("fields", [
    {"stream": "false"}, {"stream_options": {"include_usage": "false"}},
    {"tools": {}}, {"messages": [{"role": [], "content": "hello"}]}, {"n": True},
])
def test_invalid_wire_types_do_not_dispatch(platform, fields):
    response = platform.chat(platform.team(), **fields)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert platform.providers.seen == []


def test_schema_repair_sanitizes_new_model_content(platform):
    platform.providers.script["alpha"].extend(["Contact dana@example.org", '{"ok":true}'])
    result = platform.chat(platform.team(), "data: email dana@example.org", response_format=SCHEMA)
    assert result.status_code == 200
    assert all("dana@example.org" not in json.dumps(body) for body in platform.providers.calls())
    assert "dana@example.org" not in platform.traces()[-1]["preview"]


def test_rehearsal_receipt_is_scoped_and_reconciled(platform):
    key = platform.team()
    reply = platform.chat(key, "Synthetic email dana@example.org", headers={"X-Tomato-Chaos": "fail-provider=alpha"})
    uri = "/api/eval/receipts/" + reply.headers["x-request-id"]
    assert platform.http.get(uri).status_code == 401
    platform.traces()
    assert platform.http.get(uri, headers={"Authorization": "Bearer " + platform.team()}).status_code == 404
    receipt = platform.http.get(uri, headers={"Authorization": "Bearer " + key}).json()
    assert receipt["settled_tokens"] == reply.json()["usage"]["total_tokens"]
    assert receipt["settled_inr"] == receipt["cost_inr"] > 0
    assert receipt["pending_attempts"] == 0 and receipt["redactions"] == 1
    assert receipt["fallback"] and receipt["attempts"][0]["status"] == "chaos_injected"
    assert "preview" not in receipt


@pytest.mark.parametrize("stream", [False, True])
def test_partial_half_open_probe_reopens_with_previous_cooldown(platform, stream):
    platform.redis.hset("cb:alpha", mapping={"open_until": 1, "cooldown": 40})
    platform.providers.script["alpha"].append("die_midway")
    response = platform.chat(platform.team(), stream=stream)
    if stream:
        assert "[DONE]" not in events(response)
    else:
        assert response.headers["x-tomato-provider"] == "beta"
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "open"
    assert int(platform.redis.hget("cb:alpha", "cooldown")) == 80
