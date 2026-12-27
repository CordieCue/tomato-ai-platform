"""Black-box acceptance run against a live deployment, using only the public contract.

python scripts/acceptance.py [base_url]     Needs TOMATO_EVAL_ENABLED=true on the target.
Set TOMATO_ADMIN_TOKEN to include the agent, dashboard and MCP checks.
"""
import json
import os
import sys
import time
import uuid

import httpx
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8731").rstrip("/")
HTTP = httpx.Client(base_url=BASE, timeout=240)
ADMIN = {"Authorization": "Bearer " + os.getenv("TOMATO_ADMIN_TOKEN", "")}
TOOL = {"type": "function", "function": {"name": "get_order", "description": "Look up an order by its ID.", "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}
FAILED = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  ({detail})" if detail else ""), flush=True)
    if not ok:
        FAILED.append(label)


def team(**spec):
    return HTTP.post("/api/eval/team", json=spec).json()["api_key"]


def ask(key, text, headers=None, **body):
    return HTTP.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key, **(headers or {})}, json={
        "model": "auto", "messages": [{"role": "user", "content": text}], "temperature": 0, "max_tokens": 60, **body})


def main():
    key, other = team(), team()
    client = OpenAI(base_url=BASE + "/v1", api_key=key, max_retries=0)
    names = HTTP.get("/api/eval/providers").json()["providers"]
    check("M1 two providers", len(names) >= 2, ", ".join(names))

    started, first, text, usage = time.time(), None, "", None
    for chunk in client.chat.completions.create(model="auto", stream=True, stream_options={"include_usage": True}, max_tokens=60,
                                                messages=[{"role": "user", "content": "Name three Indian breads."}]):
        first = first or time.time() - started
        text += (chunk.choices[0].delta.content or "") if chunk.choices else ""
        usage = chunk.usage or usage
    check("M1 streaming with usage", bool(text and usage and usage.completion_tokens), f"first token {first * 1000:.0f} ms")

    for name in names:
        for stream in (False, True):
            reply = ask(key, f"Say hello. {uuid.uuid4().hex[:5]}", {"X-Tomato-Chaos": f"fail-provider={name}"}, stream=stream)
            used = reply.headers.get("x-tomato-provider")
            survived = reply.status_code == 200 and used not in (None, name)
            check(f"M2 chaos {name} stream={stream}", survived, f"served by {used}")
        unavailable = ",".join(other for other in names if other != name)
        completion = client.chat.completions.create(
            model=name, messages=[{"role": "user", "content": "Use get_order to look up order T123."}], tools=[TOOL],
            temperature=0, max_tokens=512, extra_headers={"X-Tomato-Chaos": f"fail-provider={unavailable}"})
        call = completion.choices[0].message.tool_calls
        ok = bool(call) and json.loads(call[0].function.arguments).get("order_id") == "T123"
        check(f"M1 tool call on {name}", ok)
    dark = ask(key, "Hello there", {"X-Tomato-Chaos": "fail-provider=" + ",".join(names)})
    check("M2 every provider down", dark.status_code == 503 and "retry-after" in dark.headers,
          dark.headers.get("x-tomato-attempts", ""))

    limited = team(rpm=2)
    codes = [ask(limited, f"Hi {i}", max_tokens=5).status_code for i in range(3)]
    check("M3 rpm", codes == [200, 200, 429], str(codes))
    poor = ask(team(budget_inr=0.0001), "Hello there", max_tokens=5)
    check("M3 budget", poor.status_code == 429 and "budget" in poor.json()["error"]["code"], poor.json()["error"]["code"])

    question = "What is the capital of France?"
    cold = ask(key, question)
    time.sleep(0.3)
    warm = ask(key, "Tell me the capital city of France")
    check("M4 paraphrase hit", warm.headers["x-tomato-cache"] == "hit",
          f"{cold.elapsed.total_seconds() * 1000:.0f} ms then {warm.elapsed.total_seconds() * 1000:.0f} ms")
    check("M4 near miss", ask(key, "What is the capital of Japan?").headers["x-tomato-cache"] == "miss")
    check("M4 team isolation", ask(other, question).headers["x-tomato-cache"] == "miss")

    echo = ask(key, "Repeat exactly: call 9876543210 or asha@example.com, Aadhaar 1234 5678 9012, PAN ABCDE1234F").text
    check("M5 PII redacted before the model", not any(s in echo for s in ("9876543210", "asha@", "1234 5678 9012", "ABCDE1234F")))
    blocked = ask(team(blocked_topics=["gambling"]), "Which online casino pays out fastest?")
    check("M5 blocked topic", blocked.status_code == 403, blocked.json()["error"]["code"])
    schema = {"type": "object", "properties": {"city": {"type": "string"}, "population_millions": {"type": "number"}},
              "required": ["city", "population_millions"], "additionalProperties": False}
    shaped = ask(key, "Give Mumbai's city name and population in millions as JSON.",
                 response_format={"type": "json_schema", "json_schema": {"name": "city", "schema": schema}})
    content = shaped.json()["choices"][0]["message"]["content"] if shaped.status_code == 200 else "{}"
    check("M5 schema output", "city" in json.loads(content))

    if HTTP.get("/api/overview", headers=ADMIN).status_code != 200:
        print("SKIP agent, dashboard and MCP checks: set TOMATO_ADMIN_TOKEN")
    else:
        HTTP.post("/api/agent/reset", headers=ADMIN)
        # Fail whichever provider the refund route would normally use, so the first case must fall back.
        primary = ask(key, "Good morning friend", {"X-Tomato-Route": "refund"}).headers["x-tomato-provider"]
        cases = (("T101", True, primary, "refunded"), ("T101", True, None, "already_refunded"),
                 ("T102", True, None, "ineligible"), ("T104", False, None, "confirmation_required"))
        runs = []
        for order, confirmed, fail, expected in cases:
            result = HTTP.post("/api/agent/refund", headers=ADMIN, json={
                "order_id": order, "confirmed": confirmed, **({"fail_provider": fail} if fail else {})}).json()
            runs.append(result.get("run_id"))
            check(f"M8 refund {order} without {fail or 'faults'}", result.get("decision") == expected,
                  f"{result.get('decision')} via {result.get('provider')}, {len(result.get('trace_ids', []))} model calls")
        time.sleep(1)
        rows = HTTP.get("/api/traces", params={"run_id": runs[0]}, headers=ADMIN).json()["traces"]
        check("M7 agent traces visible", bool(rows) and all(t["fallback"] for t in rows))
        view = HTTP.get("/api/overview?hours=1", headers=ADMIN).json()
        check("M7 dashboard", view["requests"] > 10 and view["p95_ms"] is not None and bool(view["teams"]),
              f"p50 {view['p50_ms']} ms, p95 {view['p95_ms']} ms, overhead p95 {view['overhead_p95_ms']} ms")
        reply = HTTP.post("/mcp", headers={**ADMIN, "Accept": "application/json, text/event-stream"}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "spend_by_team", "arguments": {"day": "today"}}})
        check("Bonus MCP", reply.status_code == 200 and "top_team" in reply.text)
    print(f"\n{len(FAILED)} failed" if FAILED else "\nAll checks passed")
    sys.exit(bool(FAILED))


if __name__ == "__main__":
    main()
