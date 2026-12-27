"""Control plane: evaluator hooks, admin access, live configuration and the MCP server, through the public origin."""
import json
import time
from contextlib import closing

import pytest

from tomato import db, reports, settings


def rpc(platform, method, params=None, token=None):
    headers = {"Accept": "application/json, text/event-stream", **({"Authorization": "Bearer " + token} if token else {})}
    return platform.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_eval_hook_contract(platform):
    assert set(platform.http.post("/api/eval/team").json()) == {"api_key"}  # a body is optional
    key = platform.team(rpm=1, budget_inr=50, blocked_topics=["gambling"], future_field=True)
    assert platform.chat(key).status_code == 200
    assert platform.chat(key).status_code == 429
    assert platform.http.get("/api/eval/providers").json() == {"providers": ["alpha", "beta"]}
    for bad in ({"rpm": -1}, {"budget_inr": "lots"}, [1]):
        assert platform.http.post("/api/eval/team", json=bad).status_code == 422


def test_eval_hooks_and_chaos_are_off_without_the_flag(platform):
    key = platform.team()
    platform.monkeypatch.setattr(settings, "EVAL_ENABLED", False)
    assert platform.http.post("/api/eval/team", json={}).status_code == 404
    assert platform.http.get("/api/eval/providers").status_code == 404
    reply = platform.chat(key, headers={"X-Tomato-Chaos": "fail-provider=alpha"})
    assert reply.headers["x-tomato-provider"] == "alpha" and reply.headers["x-tomato-fallback"] == "false"


@pytest.mark.parametrize("path", ["/api/overview", "/api/teams", "/api/traces", "/api/prompts", "/api/evals",
                                  "/api/experiments", "/api/platform", "/api/agent/orders"])
def test_admin_routes_need_the_admin_token(platform, path):
    assert platform.http.get(path).status_code == 401
    assert platform.http.get(path, headers={"Authorization": "Bearer " + platform.team()}).status_code == 401


def test_team_changes_and_key_revocation_apply_immediately(platform):
    created = platform.admin("POST", "/api/teams", json={"name": "Growth"}).json()
    team, first = "/api/teams/" + created["id"], created["api_key"]
    second = platform.admin("POST", team + "/keys", json={}).json()["api_key"]
    assert platform.chat(first).status_code == platform.chat(second).status_code == 200
    assert platform.admin("PATCH", team, json={"budget_inr": 0}).status_code == 200
    assert platform.chat(first).json()["error"]["code"] == "budget_exceeded"
    assert platform.admin("PATCH", team, json={"budget_inr": 10, "policy": "quality"}).json()["policy"] == "quality"
    assert platform.chat(first).headers["x-tomato-provider"] == "beta"
    assert platform.admin("PATCH", team, json={"policy": "random"}).status_code == 422
    view = next(t for t in platform.admin("GET", "/api/teams").json()["teams"] if t["id"] == created["id"])
    assert view["spent_inr"] > 0 and first not in str(view) and len(view["keys"]) == 2
    old = next(k for k in view["keys"] if first.startswith(k["prefix"]))
    assert platform.admin("DELETE", f"{team}/keys/{old['id']}").status_code == 204
    assert platform.chat(first).status_code == 401 and platform.chat(second).status_code == 200


def test_overview_matches_the_ledger(platform):
    key = platform.team()
    platform.chat(key)
    platform.chat(key, headers={"X-Tomato-Chaos": "fail-provider=alpha"})
    platform.traces()
    view = platform.admin("GET", "/api/overview?hours=1").json()
    assert view["requests"] == 2 and view["fallbacks"] == 1 and view["error_rate"] == 0 and view["p95_ms"] >= view["p50_ms"]
    assert view["spend_inr"] == pytest.approx(sum(r["amount"] for r in platform.ledger()) / db.MILLION)
    assert sum(b["requests"] for b in view["series"]) == 2
    assert platform.admin("GET", "/api/overview?hours=5").status_code == 422


def test_mcp_answers_who_spent_the_most_yesterday(platform):
    start, _ = reports.day_window("yesterday")
    small = platform.admin("POST", "/api/teams", json={"name": "Small"}).json()["id"]
    large = platform.admin("POST", "/api/teams", json={"name": "Large"}).json()["id"]
    with closing(db.connect()) as sql, sql:
        for i, (team, at, amount) in enumerate(((small, start + 60, 2), (large, start + 90, 7), (small, time.time(), 900))):
            sql.execute("""INSERT INTO ledger(id,request_id,team_id,period,at,provider,model,tokens,amount,status,rates)
                           VALUES(?,?,?,?,?,'alpha','small',10,?,'settled','[]')""",
                        (str(i), str(i), team, db.period(), at, amount * db.MILLION))
    assert rpc(platform, "tools/list").status_code == 401
    assert rpc(platform, "tools/list", token=platform.team()).status_code == 401
    token = "admin-token-for-tests-only-000"
    names = {t["name"] for t in rpc(platform, "tools/list", token=token).json()["result"]["tools"]}
    assert {"spend_by_team", "service_health", "budget_status", "recent_failures", "live_prompts"} == names
    reply = rpc(platform, "tools/call", {"name": "spend_by_team", "arguments": {}}, token).json()
    result = json.loads(reply["result"]["content"][0]["text"])
    assert result["top_team"] == "Large" and result["total_inr"] == 9


def test_control_plane_outage_leaves_model_traffic_alone(platform):
    key = platform.team()
    platform.monkeypatch.setattr(settings, "CONTROL_URL", "http://127.0.0.1:1")
    assert platform.admin("GET", "/api/teams").status_code == 503
    assert platform.chat(key).status_code == 200


def test_viewer_login_can_look_but_not_change(platform):
    viewer = {"Authorization": "Bearer tomato-demo-viewer"}
    platform.monkeypatch.delenv("TOMATO_VIEWER_TOKEN", raising=False)
    assert platform.http.get("/api/teams", headers=viewer).status_code == 401  # off unless configured
    platform.monkeypatch.setenv("TOMATO_VIEWER_TOKEN", "tomato-demo-viewer")
    assert platform.http.get("/api/teams", headers=viewer).status_code == 200
    assert platform.http.post("/api/teams", headers=viewer, json={"name": "x"}).status_code == 401
    assert platform.http.post("/api/experiments", headers=viewer, json={}).status_code == 401
    assert platform.http.post("/mcp", headers=viewer, json={}).status_code == 401
    platform.monkeypatch.setenv("TOMATO_VIEWER_TOKEN", "")
    assert platform.http.get("/api/teams", headers={"Authorization": "Bearer"}).status_code == 401
