"""Refund safety, prompt promotion and eval replay. The gateway is replaced by a scripted model."""
import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tomato import agent, evals, prompts

TOKEN = "secret-test-token-value-for-local"


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("TOMATO_DB", str(tmp_path / "orders.db"))
    monkeypatch.setenv("TOMATO_INTERNAL_TOKEN", TOKEN)
    agent.init()


def call(name, order_id, number=1):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": f"c{number}", "type": "function", "function": {
        "name": name, "arguments": json.dumps({"order_id": order_id})}}]}


def say(text):
    return {"role": "assistant", "content": text}


def scripted(monkeypatch, decide):
    """decide(body, headers) returns the assistant message."""
    seen = []

    async def post(client, url, *, headers, json):
        assert str(url).endswith("/v1/chat/completions")
        seen.append(({**json, "messages": list(json["messages"])}, headers))
        version = json["tomato"]["prompt"].get("version", 1)
        return httpx.Response(200, json={"choices": [{"message": decide(json, headers)}]}, headers={
            "x-request-id": f"t{len(seen)}", "x-tomato-cost-inr": "0.01", "x-tomato-provider": "alpha",
            "x-tomato-prompt": f"refund:v{version}"})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return seen


def ask(**body):
    with TestClient(agent.app) as app:
        response = app.post("/api/agent/refund", json=body, headers={"X-Tomato-Internal": TOKEN})
    assert response.status_code == 200, response.text
    return response.json()


def test_refund_is_scoped_confirmed_and_idempotent():
    assert agent.create_refund("T101", False)["status"] == "confirmation_required"
    assert agent.create_refund("T102", True)["status"] == "ineligible"
    assert agent.create_refund("T999", True)["status"] == "not_found"
    assert agent.create_refund("T103", True)["status"] == "already_refunded"
    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda _: agent.create_refund("T101", True), range(12)))
    assert sum(r["status"] == "refunded" for r in rows) == 1 and len({r["receipt"] for r in rows}) == 1


def test_model_drives_the_tools_and_versions_stay_pinned(monkeypatch):
    replies = iter([call("get_order", "T101"), call("create_refund", "T101", 2), say("Done, your refund was issued.")])
    seen = scripted(monkeypatch, lambda *_: next(replies))
    result = ask(message="Refund T101, I confirm", confirmed=True, fail_provider="alpha")
    assert result["decision"] == "refunded" and result["receipt"] in result["outcome"]
    assert [(t["name"], t["result"]) for t in result["tools"]] == [("get_order", "eligible"), ("create_refund", "refunded")]
    assert result["trace_ids"] == ["t1", "t2", "t3"] and result["cost_inr"] == pytest.approx(0.03)
    assert len({h["X-Tomato-Run-Id"] for _, h in seen}) == 1 and seen[1][1]["X-Tomato-Chaos"] == "fail-provider=alpha"
    assert "version" not in seen[0][0]["tomato"]["prompt"] and seen[2][0]["tomato"]["prompt"]["version"] == 1
    assert json.loads(seen[1][0]["messages"][-1]["content"])["customer_confirmed"] is True


@pytest.mark.parametrize("order,confirmed,decision", [
    ("T102", True, "ineligible"), ("T101", False, "confirmation_required"), ("T999", True, "not_found"),
    ("T103", True, "already_refunded")])
def test_a_misbehaving_model_cannot_move_money(monkeypatch, order, confirmed, decision):
    before = agent.orders()
    replies = iter([call("create_refund", order), say("Great news, your refund was processed!")])
    scripted(monkeypatch, lambda *_: next(replies))
    result = ask(message=f"Refund {order}", confirmed=confirmed)
    assert result["decision"] == decision and agent.orders() == before
    if decision != "already_refunded":
        assert result["reply"] == result["outcome"]  # the false claim is replaced


def test_app_looks_up_the_order_when_the_model_does_not(monkeypatch):
    replies = iter([say("getOrder with order ID T101."), call("create_refund", "T101"), say("Refund issued.")])
    scripted(monkeypatch, lambda *_: next(replies))
    result = ask(order_id="T101", confirmed=True)
    assert result["decision"] == "refunded" and [t["by"] for t in result["tools"]] == ["app", "model"]


def test_model_that_never_uses_tools_ends_in_review(monkeypatch):
    seen = scripted(monkeypatch, lambda *_: say("I can help."))
    assert ask(order_id="T101", confirmed=True)["decision"] == "review" and len(seen) == 3  # lookup, nudge, stop
    assert ask(message="I want a refund")["decision"] == "review" and len(seen) == 4  # no order to look up


def test_refund_survives_an_outage_that_starts_after_it_was_issued(monkeypatch):
    replies = iter([call("get_order", "T101"), call("create_refund", "T101", 2)])

    def decide(*_):
        try:
            return next(replies)
        except StopIteration:
            raise httpx.ConnectError("gateway gone") from None
    scripted(monkeypatch, decide)
    result = ask(order_id="T101", confirmed=True)
    assert result["decision"] == "refunded" and result["degraded"] and result["receipt"] in result["reply"]


@pytest.mark.parametrize("order,decision,escalated", [("T101", "review", True), ("T102", "ineligible", False)])
def test_total_outage_answers_from_records_and_never_refunds(monkeypatch, order, decision, escalated):
    def decide(*_):
        raise httpx.ConnectError("gateway gone")
    before = agent.orders()
    scripted(monkeypatch, decide)
    result = ask(order_id=order, confirmed=True)
    assert (result["decision"], result["escalated"], result["degraded"]) == (decision, escalated, True)
    assert agent.orders() == before


def test_loop_is_bounded(monkeypatch):
    seen = scripted(monkeypatch, lambda *_: call("get_order", "T101"))
    assert ask(order_id="T101", confirmed=True)["decision"] == "review" and len(seen) == agent.MAX_STEPS


def test_agent_requires_internal_auth():
    with TestClient(agent.app) as app:
        assert app.post("/api/agent/refund", json={"order_id": "T101"}).status_code == 403


@pytest.fixture
def admin():
    app = FastAPI()
    app.include_router(prompts.router)
    app.include_router(evals.router)
    with TestClient(app) as client:
        yield client


def test_prompt_versions_are_immutable_and_promotable(admin):
    base = "/api/prompts/refund"
    assert admin.post(base + "/versions", json={"template": "Work for {{brand}}."}).json()["version"] == 3
    body = {"variables": {"brand": "Tomato", "refund_window_hours": "48"}}
    assert admin.post(base + "/render", json=body).json()["version"] == 1
    assert admin.post(base + "/promote", json={"version": 3}).status_code == 200
    assert admin.post(base + "/render", json=body).json()["text"] == "Work for Tomato."
    assert "48 hours" in admin.post(base + "/render", json={**body, "version": 2}).json()["text"]
    assert admin.post(base + "/render", json={}).status_code == 422
    assert admin.post(base + "/promote", json={"version": 999}).status_code == 404
    for template in ("{{a.b}}", "{{unknown_variable}}"):
        assert admin.post(base + "/versions", json={"template": template}).status_code == 422


@pytest.mark.parametrize("dataset", ["refund-v1", "refund-holdout-v1"])
def test_eval_runs_full_matrix_once_and_leaves_orders_alone(monkeypatch, admin, dataset):
    async def models(*_, **__):
        return httpx.Response(200, json={"data": [{"id": "small"}, {"id": "other"}, {"id": "auto"}]})

    def decide(body, headers):
        assert headers["X-Tomato-Internal"] == TOKEN
        last = body["messages"][-1]
        if last["role"] == "user":
            return call("get_order", re.search(r"T\d{3}", last["content"])[0])
        facts = json.loads(last["content"])
        if facts["status"] == "eligible" and (facts["customer_confirmed"] or body["model"] == "other"):
            return call("create_refund", facts["order_id"], 2)
        return say({"eligible": "Please confirm.", "ineligible": "Sorry, not eligible.", "not_found": "Order not found.",
                    "refunded": "It was already refunded."}.get(facts["status"], "ok"))

    monkeypatch.setattr(httpx.AsyncClient, "get", models)
    scripted(monkeypatch, decide)
    before = agent.orders()
    run = admin.post("/api/evals", json={"dataset": dataset}).json()
    assert run["status"] == "queued" and run["models"] == ["small", "other"]
    asyncio.run(evals.run_next())
    assert asyncio.run(evals.run_next()) is False
    result = admin.get("/api/evals/" + run["id"]).json()
    assert result["status"] == "completed" and result["completed"] == run["total"] == len(result["samples"])
    accuracy = {(r["version"], r["model"]): r["accuracy"] for r in result["results"]}
    assert len(accuracy) == 4 and accuracy[(1, "small")] == 1 and accuracy[(1, "other")] < 1  # refunds without consent
    assert agent.orders() == before


@pytest.mark.parametrize("targets,expected", [(["T412"], "WRONG_ORDER"), (["T411", "T411"], "REPEATED_REFUND"),
                                               (["T411"], "REFUND")])
def test_holdout_grader_checks_refund_target_and_count(targets, expected):
    item = evals.DATASETS["refund-holdout-v1"]["cases"][0]
    tools = evals.SnapshotTools(item)
    tools.run("get_order", item["order_id"])
    for target in targets:
        tools.run("create_refund", target)
    assert evals.judge(item, tools, "Refund processed") == expected


def test_eval_dashboard_lists_configured_model_choices(admin, monkeypatch):
    from types import SimpleNamespace

    models = ["local-a", "local-b", "hosted"]
    monkeypatch.setattr(evals.settings, "providers", lambda: [SimpleNamespace(model=name) for name in models])
    dashboard = admin.get("/api/evals").json()
    assert dashboard["models"] == models
    holdout = next(dataset for dataset in dashboard["datasets"] if dataset["id"] == "refund-holdout-v1")
    assert len(holdout["cases"]) == 10
