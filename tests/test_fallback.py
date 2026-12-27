"""Failure modes that a plain "return 500" test misses. Each one hung, crashed or misreported before."""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tomato import settings


def tried(platform):
    return [(a["provider"], a["status"]) for a in json.loads(platform.traces()[-1]["attempts"])]


def open_circuit(platform, name, seconds=60):
    until = int(time.time() * 1000) + seconds * 1000
    platform.redis.hset("cb:" + name, mapping={"open_until": until, "cooldown": 15})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fault", ["empty", "malformed"])
def test_unusable_answers_fall_back(platform, fault, stream):
    platform.providers.script["alpha"].append(fault)
    reply = platform.chat(platform.team(), stream=stream)
    assert reply.status_code == 200 and "good" in reply.text
    assert reply.headers["x-tomato-provider"] == "beta" and reply.headers["x-tomato-fallback"] == "true"


def test_an_empty_answer_is_still_billed(platform):
    platform.providers.script["alpha"].append("empty")
    platform.chat(platform.team())
    rows = platform.ledger()
    assert len(rows) == 2 and all(r["input_tokens"] == 40 and r["output_tokens"] == 10 for r in rows)


def test_empty_answer_is_returned_when_no_provider_does_better(platform):
    platform.providers.default = "empty"
    reply = platform.chat(platform.team())
    assert reply.status_code == 200 and reply.json()["choices"][0]["message"]["content"] == ""


def test_stalled_visible_stream_ends_promptly_with_an_error(platform):
    platform.monkeypatch.setattr(settings.providers()[0], "timeout_s", 15)
    platform.providers.script["alpha"].append("slow")
    started = time.monotonic()
    reply = platform.chat(platform.team(), stream=True)
    assert time.monotonic() - started < 5
    assert "upstream_interrupted" in reply.text and "[DONE]" not in reply.text


def test_stalled_json_call_falls_back(platform):
    platform.monkeypatch.setattr(settings.providers()[0], "timeout_s", 15)
    platform.providers.script["alpha"].append("slow")
    started = time.monotonic()
    reply = platform.chat(platform.team())
    assert time.monotonic() - started < 5
    assert reply.status_code == 200 and reply.headers["x-tomato-provider"] == "beta"


def test_deadline_leaves_time_for_the_fallback(platform):
    for provider in settings.providers():
        platform.monkeypatch.setattr(provider, "timeout_s", 15)
    platform.monkeypatch.setattr(settings, "DEADLINE_S", 3)
    platform.providers.script["alpha"].append("hang")
    started = time.monotonic()
    reply = platform.chat(platform.team())
    assert reply.status_code == 200 and reply.headers["x-tomato-provider"] == "beta"
    platform.providers.script["alpha"].append("hang")
    platform.providers.script["beta"].append("hang")
    started = time.monotonic()
    assert platform.chat(platform.team()).status_code == 503
    assert time.monotonic() - started < 4.5


def test_last_resort_probe_recovers_when_every_circuit_is_open(platform):
    open_circuit(platform, "alpha")
    open_circuit(platform, "beta")
    reply = platform.chat(platform.team())
    assert reply.status_code == 200 and reply.headers["x-tomato-provider"] == "alpha"
    assert tried(platform) == [("alpha", "circuit_open"), ("beta", "circuit_open"), ("alpha", "ok")]
    assert not platform.redis.exists("cb:alpha")  # the successful probe closed it
    assert platform.redis.exists("cb:beta")


def test_failed_last_resort_keeps_the_cooldown_and_says_when_to_retry(platform):
    open_circuit(platform, "alpha", 40)
    open_circuit(platform, "beta", 60)
    before = platform.redis.hget("cb:alpha", "open_until")
    platform.providers.script["alpha"].append(500)
    platform.providers.script["beta"].append(500)
    reply = platform.chat(platform.team())
    assert reply.status_code == 503 and 30 <= int(reply.headers["retry-after"]) <= 40
    assert platform.redis.hget("cb:alpha", "open_until") == before
    assert not platform.redis.hexists("cb:alpha", "probe_until")


def test_open_circuit_is_not_touched_while_another_provider_works(platform):
    open_circuit(platform, "alpha")
    assert platform.chat(platform.team()).headers["x-tomato-provider"] == "beta"
    assert not platform.providers.calls("alpha")


def test_last_resort_never_bypasses_chaos(platform):
    open_circuit(platform, "alpha")
    reply = platform.chat(platform.team(), headers={"X-Tomato-Chaos": "fail-provider=alpha,beta"})
    assert reply.status_code == 503 and not platform.providers.seen


def test_retry_after_pauses_a_provider(platform):
    key = platform.team()
    platform.providers.script["alpha"].append((429, 20))
    assert platform.chat(key).headers["x-tomato-provider"] == "beta"
    assert platform.chat(key).headers["x-tomato-provider"] == "beta"
    assert len(platform.providers.calls("alpha")) == 1  # the second request did not ask again
    assert tried(platform) == [("alpha", "rate_limited"), ("beta", "ok")]


def test_every_provider_rate_limited_reports_the_soonest_retry(platform):
    key = platform.team()
    platform.providers.script["alpha"].append((429, 40))
    platform.providers.script["beta"].append((429, 20))
    for _ in range(2):  # the first answer comes from the providers, the second from the shared pause
        reply = platform.chat(key)
        assert reply.status_code == 429 and reply.json()["error"]["code"] == "providers_rate_limited"
        assert 15 <= int(reply.headers["retry-after"]) <= 20
    assert len(platform.providers.seen) == 2


@pytest.mark.parametrize("first,second,status", [(400, 500, 503), (500, 400, 503), (429, 500, 503), (422, 400, 400)])
def test_final_error_describes_every_provider(platform, first, second, status):
    platform.providers.script["alpha"].extend([first] * 2)
    platform.providers.script["beta"].extend([second] * 2)
    assert platform.chat(platform.team()).status_code == status


def test_repair_goes_to_the_provider_that_answered(platform):
    schema = {"type": "json_schema", "json_schema": {"name": "x", "schema": {
        "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}}}
    platform.providers.script["alpha"].extend(["error_after_role", "error_after_role"])
    platform.providers.script["beta"].extend(["not json", '{"ok": true}'])
    reply = platform.chat(platform.team(), response_format=schema)
    assert reply.status_code == 200 and len(platform.providers.calls("alpha")) == 1


def test_attempts_are_visible_to_the_caller(platform):
    reply = platform.chat(platform.team(), headers={"X-Tomato-Chaos": "fail-provider=alpha"})
    assert reply.headers["x-tomato-attempts"] == "alpha=chaos_injected, beta=ok"


def freeze(platform):
    platform.monkeypatch.setattr(settings.providers()[0], "timeout_s", 15)
    platform.monkeypatch.setattr(settings.providers()[0], "silence_s", 0.6)


def test_frozen_provider_is_left_early_and_its_circuit_opens(platform):
    freeze(platform)
    platform.providers.script["alpha"].extend(["hang"] * 3)
    key, started = platform.team(), time.monotonic()
    for _ in range(3):
        assert platform.chat(key).headers["x-tomato-provider"] == "beta"
    assert time.monotonic() - started < 6
    assert platform.http.get("/healthz").json()["circuits"]["alpha"] == "open"


def test_busy_provider_is_not_mistaken_for_a_frozen_one(platform):
    freeze(platform)
    platform.providers.script["alpha"].extend(["steady", "late"])
    key = platform.team()
    with ThreadPoolExecutor(2) as pool:
        busy = pool.submit(platform.chat, key)
        time.sleep(0.2)
        waiting = pool.submit(platform.chat, key)
        assert busy.result().headers["x-tomato-provider"] == "alpha"
        assert waiting.result().headers["x-tomato-provider"] == "alpha"  # waited 1.2 s, twice the silence limit


def test_the_only_remaining_provider_gets_its_full_timeout(platform):
    freeze(platform)
    platform.providers.script["alpha"].append("late")
    reply = platform.chat(platform.team(), headers={"X-Tomato-Chaos": "fail-provider=beta"})
    assert reply.headers["x-tomato-provider"] == "alpha"
