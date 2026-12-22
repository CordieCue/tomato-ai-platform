"""MCP server over the platform. Ask an MCP client "which team spent the most yesterday?".

HTTP: POST /mcp on the public origin with the admin bearer token. Local: python -m tomato.mcp_server (stdio).
Every tool is read-only. Dates are Indian calendar days.
"""
import time

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from . import prompts, reports, settings


def spend_by_team(day: str = "yesterday") -> dict:
    """Rank teams by LLM spend on one day. Answers questions such as which team spent the most yesterday."""
    teams = reports.spend(*reports.day_window(day))
    return {"day": day, "timezone": "Asia/Kolkata", "top_team": teams[0]["name"] if teams else None,
            "total_inr": round(sum(t["spend_inr"] for t in teams), 6), "teams": teams}


def service_health(hours: int = 24) -> dict:
    """Request volume, p50 and p95 latency, error rate, cache hit rate and fallbacks over recent hours."""
    now = time.time()
    return {"hours": hours, **reports.digest(reports.traffic(now - max(1, min(hours, 720)) * 3600, now)),
            "providers": [{"name": p.name, "model": p.model, **reports.provider_stats(p.name, hours)}
                          for p in settings.providers()]}


def budget_status() -> dict:
    """This month's spend against budget for each team, closest to its limit first."""
    teams = [{"name": t["name"], "spent_inr": t["spent_inr"], "budget_inr": t["budget_inr"],
              "used_percent": round(100 * t["spent_inr"] / t["budget_inr"], 2) if t["budget_inr"] else None}
             for t in reports.teams() if not t["evaluator"]]
    return {"teams": sorted(teams, key=lambda t: -(t["used_percent"] or 0))}


def recent_failures(limit: int = 10) -> dict:
    """Latest failed or rerouted requests with each provider attempt. Contains no prompt text."""
    keep = ("id", "at", "team_name", "route", "status", "error", "provider", "fallback", "attempts")
    rows = [t for t in reports.traces(500) if t["status"] >= 400 or t["fallback"]]
    return {"requests": [{k: t[k] for k in keep} for t in rows[:max(1, min(limit, 50))]]}


def live_prompts() -> dict:
    """Which version of every prompt is live now, and which versions exist."""
    return {"prompts": [{"name": p["name"], "active_version": p["active_version"],
                         "versions": [v["version"] for v in p["versions"]]} for p in prompts.list_prompts()["prompts"]]}


TOOLS = (spend_by_team, service_health, budget_status, recent_failures, live_prompts)


def build():
    server = MCPServer("tomato-platform", instructions=(
        "Read-only operations data for Tomato's AI gateway. Money is in INR. day is today, yesterday or YYYY-MM-DD."))
    for tool in TOOLS:
        server.add_tool(tool)
    return server


def http(server):
    # The admin token authorizes each call and no cookies are used, so DNS rebinding gains nothing.
    return server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


if __name__ == "__main__":
    prompts.init()
    build().run("stdio")
