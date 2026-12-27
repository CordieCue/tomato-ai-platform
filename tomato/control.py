"""Control plane: teams, keys, budgets, policies, prompts, evals, experiments, MCP and the console assets."""
import asyncio
import hmac
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Route

from . import db, evals, mcp_server, prompts, reports, settings
from .breaker import Breaker
from .settings import TeamSpec

WEB = Path(os.getenv("TOMATO_WEB_DIR", "web/dist"))


def admin_token():
    value = os.environ.get("TOMATO_ADMIN_TOKEN", "")
    if len(value) < 24:
        raise RuntimeError("Run python -m tomato.setup or set TOMATO_ADMIN_TOKEN.")
    return value


def is_admin(authorization):
    return hmac.compare_digest(authorization.encode(), ("Bearer " + admin_token()).encode())


def is_viewer(request, authorization):
    """An optional demo login. It can read the console and run the mock refund agent, and change nothing else."""
    token = os.environ.get("TOMATO_VIEWER_TOKEN", "")
    if not token or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        return False
    return request.method == "GET" or request.url.path in ("/api/agent/refund", "/api/agent/reset")


def admin(request: Request, authorization: str = Header(default="")):
    if not is_admin(authorization) and not is_viewer(request, authorization):
        raise HTTPException(401, "Admin token required.")


@asynccontextmanager
async def lifespan(app):
    admin_token()
    evals.init()
    app.state.redis = Redis.from_url(settings.REDIS_URL, socket_timeout=1)
    app.state.breaker = Breaker(app.state.redis)
    app.state.http = httpx.AsyncClient(timeout=240, trust_env=False)
    server = mcp_server.build()
    app.state.mcp = mcp_server.http(server)
    async with server.session_manager.run():
        yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="Tomato control plane", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)
api = APIRouter(prefix="/api", dependencies=[Depends(admin)])


async def provider_view(request):
    items = settings.providers()
    states = await asyncio.gather(*(request.app.state.breaker.state(p.name) for p in items))
    return [{"name": p.name, "model": p.model, "state": state, "input_inr": p.input_inr, "output_inr": p.output_inr,
             **await asyncio.to_thread(reports.provider_stats, p.name)} for p, state in zip(items, states, strict=True)]


@api.get("/overview")
async def overview(request: Request, hours: int = 24):
    if hours not in reports.BUCKETS:
        raise HTTPException(422, "hours must be 1, 24 or 168.")
    return {**await asyncio.to_thread(reports.overview, hours), "providers": await provider_view(request)}


@api.get("/traces")
def list_traces(limit: int = Query(50, ge=1, le=500), team_id: str | None = None, run_id: str | None = None):
    return {"traces": reports.traces(limit, team_id, run_id)}


@api.get("/teams")
def list_teams():
    return {"teams": reports.teams()}


@api.post("/teams", status_code=201)
def new_team(body: TeamSpec):
    with closing(db.connect()) as sql, sql:
        team_id, key = db.create_team(sql, body)
    return {"id": team_id, "api_key": key}


@api.patch("/teams/{team_id}")
def edit_team(team_id: str, changes: dict):
    current = next((t for t in reports.teams(10_000) if t["id"] == team_id), None)
    if not current:
        raise HTTPException(404, "Unknown team.")
    try:
        spec = TeamSpec(**{**{k: current[k] for k in TeamSpec.model_fields}, **changes})
    except ValidationError as exc:
        raise HTTPException(422, [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]) from None
    with closing(db.connect()) as sql, sql:
        sql.execute("""UPDATE teams SET name=?,rpm=?,budget=?,token_budget=?,policy=?,blocked_topics=?,cache_ttl=?,
                       cache_threshold=?,routes=? WHERE id=?""",
                    (spec.name, spec.rpm, round(spec.budget_inr * db.MILLION), spec.token_budget, spec.policy,
                     json.dumps(spec.blocked_topics), spec.cache_ttl, spec.cache_threshold, json.dumps(spec.routes), team_id))
    return {"id": team_id, **spec.model_dump()}


@api.post("/teams/{team_id}/keys", status_code=201)
def new_key(team_id: str):
    with closing(db.connect()) as sql, sql:
        if not sql.execute("SELECT 1 FROM teams WHERE id=?", (team_id,)).fetchone():
            raise HTTPException(404, "Unknown team.")
        return {"api_key": db.issue_key(sql, team_id)}


@api.delete("/teams/{team_id}/keys/{key_id}", status_code=204)
def revoke_key(team_id: str, key_id: str):
    with closing(db.connect()) as sql, sql:
        if not sql.execute("UPDATE keys SET revoked=1 WHERE id=? AND team_id=?", (key_id, team_id)).rowcount:
            raise HTTPException(404, "Unknown key.")


@api.get("/platform")
async def platform(request: Request):
    return {"providers": await provider_view(request), "eval_hooks": settings.EVAL_ENABLED}


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(pattern="^(ab|shadow)$")
    route: str = Field(default="*", pattern=r"^(\*|[A-Za-z0-9_.:@/-]{1,64})$")
    control: str
    candidate: str
    percent: float = Field(ge=0, le=100)


@api.get("/experiments")
def list_experiments():
    return {"experiments": reports.experiments(), "models": [p.model for p in settings.providers()]}


@api.post("/experiments", status_code=201)
def start_experiment(body: Experiment):
    if body.control == body.candidate or not {body.control, body.candidate} <= {p.model for p in settings.providers()}:
        raise HTTPException(422, "Choose two different configured models.")
    test_id = uuid.uuid4().hex
    with closing(db.connect()) as sql, sql:
        sql.execute("UPDATE experiments SET active=0 WHERE kind=? AND route=?", (body.kind, body.route))
        sql.execute("INSERT INTO experiments VALUES(?,?,?,?,?,?,1,?)",
                    (test_id, body.kind, body.route, body.control, body.candidate, body.percent, time.time()))
    return {"id": test_id}


@api.post("/experiments/{test_id}/stop")
def stop_experiment(test_id: str):
    with closing(db.connect()) as sql, sql:
        if not sql.execute("UPDATE experiments SET active=0 WHERE id=?", (test_id,)).rowcount:
            raise HTTPException(404, "Unknown experiment.")
    return {"id": test_id, "active": False}


@api.api_route("/agent/{path:path}", methods=["GET", "POST"])
async def refund_agent(path: str, request: Request):
    """The agent is a separate service. Only this process and the agent share the internal token."""
    try:
        reply = await request.app.state.http.request(
            request.method, f"{settings.AGENT_URL}/api/agent/{path}", content=await request.body(),
            headers={"X-Tomato-Internal": db.internal_token(), "Content-Type": "application/json"})
    except httpx.HTTPError:
        raise HTTPException(503, "The refund agent is unavailable.") from None
    return Response(reply.content, reply.status_code, media_type="application/json")


# Hooks for the automated evaluator. Their paths and shapes are a fixed contract.
hooks = APIRouter(prefix="/api/eval")


def require_hooks():
    if not settings.EVAL_ENABLED:
        raise HTTPException(404, "Not Found")


@hooks.post("/team", dependencies=[Depends(require_hooks)])
async def eval_team(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw) if raw.strip() else {}
        known = {k: body[k] for k in ("rpm", "budget_inr", "blocked_topics") if body.get(k) is not None}
        spec = TeamSpec(**{"name": "Evaluator " + uuid.uuid4().hex[:6], "rpm": 600, **known})
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(422, "Send optional rpm, budget_inr and blocked_topics.") from None

    def create():
        with closing(db.connect()) as sql, sql:
            return db.create_team(sql, spec, evaluator=True)[1]
    return {"api_key": await asyncio.to_thread(create)}


@hooks.get("/receipts/{request_id}", dependencies=[Depends(require_hooks)])
def receipt(request_id: str, authorization: str = Header(default="")):
    """A team can inspect its own routing evidence without an admin token or prompt content."""
    scheme, _, key = authorization.partition(" ")
    team = db.authenticate(key.strip()) if scheme.lower() == "bearer" and key else None
    if not team:
        raise HTTPException(401, "Team API key required")
    with closing(db.connect()) as sql:
        row = sql.execute("""SELECT id, provider, model, status, fallback, attempts, input_tokens,
            output_tokens, cost_inr, latency_ms, redactions, cache FROM traces WHERE id=? AND team_id=?""",
                          (request_id, team["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Receipt unavailable")
        ledger = sql.execute("""SELECT status, tokens, amount FROM ledger WHERE request_id=? AND team_id=?""",
                             (request_id, team["id"])).fetchall()
    result = dict(row)
    result["attempts"] = json.loads(row["attempts"])
    result["fallback"] = bool(row["fallback"])
    result["pending_attempts"] = sum(entry["status"] == "pending" for entry in ledger)
    settled = [entry for entry in ledger if entry["status"] == "settled"]
    result["settled_tokens"] = sum(entry["tokens"] for entry in settled)
    result["settled_inr"] = sum(entry["amount"] for entry in settled) / db.MILLION
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@hooks.get("/providers", dependencies=[Depends(require_hooks)])
def eval_providers():
    return {"providers": [p.name for p in settings.providers()]}


@app.get("/healthz")
def health():
    return {"status": "ok"}


app.include_router(hooks)
app.include_router(api)
app.include_router(prompts.router, dependencies=[Depends(admin)])
app.include_router(evals.router, dependencies=[Depends(admin)])


class AdminOnly:
    """MCP exposes spend across teams, so it needs the same credential as the admin API."""

    async def __call__(self, scope, receive, send):
        header = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        if scope["type"] == "http" and not is_admin(header):
            return await JSONResponse({"detail": "Admin token required."}, 401)(scope, receive, send)
        await app.state.mcp(scope, receive, send)


app.router.routes.append(Route("/mcp", endpoint=AdminOnly()))


@app.get("/{path:path}", include_in_schema=False)
def console(path: str):
    if path.startswith("api/"):
        raise HTTPException(404, "Not Found")
    root = WEB.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        target = root / "index.html"
    if not target.is_file():
        raise HTTPException(404, "Build the console with npm run build in web/.")
    immutable = re.search(r"-[\w-]{8}\.\w+$", target.name)
    return FileResponse(target, headers={
        "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-cache",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"})
