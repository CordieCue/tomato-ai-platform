"""Real sockets everywhere: a scripted provider pair, a private Redis and the actual gateway process code."""
import asyncio
import itertools
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import redis as redis_sync
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from tomato import control, db, gateway, settings, tracing

ROOT = Path(__file__).resolve().parent.parent
ADMIN, INTERNAL = "admin-token-for-tests-only-000", "internal-token-for-tests-only-000"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def fresh_pool():
    yield
    db.drain()


@pytest.fixture(scope="session")
def redis_url(tmp_path_factory):
    binary = shutil.which("redis-server") or str(Path(sys.executable).parent / "redis-server")
    if not Path(binary).exists():
        pytest.skip("redis-server is not installed")
    port = free_port()
    process = subprocess.Popen([binary, "--port", str(port), "--save", "", "--appendonly", "no", "--dir",
                                str(tmp_path_factory.mktemp("redis"))], stdout=subprocess.DEVNULL)
    client = redis_sync.Redis(port=port)
    for _ in range(100):
        try:
            client.ping()
            break
        except redis_sync.ConnectionError:
            time.sleep(0.05)
    yield f"redis://127.0.0.1:{port}/0"
    process.terminate()
    process.wait()


class Server:
    def __init__(self, app):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(app, port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(400):
            if self.server.started:
                return self
            if not self.thread.is_alive():
                break
            time.sleep(0.02)
        raise RuntimeError("server did not start")

    def __exit__(self, *_):
        self.server.should_exit = True
        self.thread.join(10)


class Providers:
    """Behaviours are consumed in order, then every call succeeds with `default`."""

    def __init__(self):
        self.script, self.seen, self.default = defaultdict(deque), [], "All good."
        self.app = FastAPI()
        self.app.post("/{name}/v1/chat/completions")(self.handle)

    def calls(self, name=None):
        return [body for n, body in self.seen if name in (None, n)]

    async def handle(self, name: str, request: Request):
        body = await request.json()
        self.seen.append((name, body))
        action = self.script[name].popleft() if self.script[name] else self.default
        if isinstance(action, int):
            return JSONResponse({"error": {"message": "echo: " + json.dumps(body)}}, action)
        if isinstance(action, tuple):  # (status, Retry-After)
            return JSONResponse({"error": {"message": "slow down"}}, action[0], {"retry-after": str(action[1])})
        return StreamingResponse(self.stream(action, body), media_type="text/event-stream")

    async def stream(self, action, body):
        def chunk(delta, finish=None, **extra):
            return "data: " + json.dumps({"id": "up", "object": "chat.completion.chunk", "model": body["model"], "choices": [
                {"index": 0, "delta": delta, "finish_reason": finish}], **extra}, ensure_ascii=False) + "\n\n"

        yield chunk({"role": "assistant", "content": ""})
        if action == "hang":
            await asyncio.sleep(30)
        if action == "late":
            await asyncio.sleep(1.2)
        if action == "steady":
            for _ in range(15):
                yield chunk({"content": "tick "})
                await asyncio.sleep(0.1)
        if action == "malformed":
            yield 'data: {"choices": [null]}\n\n'
            return
        if action == "error_after_role":
            yield 'data: {"error": {"message": "overloaded"}}\n\n'
            return
        if isinstance(action, dict):
            yield chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                         "function": {"name": action["name"], "arguments": ""}}]})
            arguments = json.dumps(action["arguments"])
            for piece in (arguments[:5], arguments[5:]):
                yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": piece}}]})
            yield chunk({}, "tool_calls")
        else:
            action = "" if action == "empty" else action
            text = "Partial" if action in ("die_midway", "slow") else action
            for word in text.split(" "):
                yield chunk({"content": word + " "} if word != text.split(" ")[-1] else {"content": word})
            if action == "die_midway":
                return
            if action == "slow":
                await asyncio.sleep(30)
            yield chunk({}, "stop")
        yield "data: " + json.dumps({"choices": [], "usage": {
            "prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 0}}}) + "\n\n"
        yield "data: [DONE]\n\n"


@pytest.fixture
def platform(tmp_path, monkeypatch, redis_url):
    """Yields url, key, team(), providers, redis, traces(), ledger() and admin()."""
    store = redis_sync.Redis.from_url(redis_url)
    store.flushall()
    providers = Providers()
    for name, value in {"TOMATO_DB": str(tmp_path / "test.db"), "TOMATO_ADMIN_TOKEN": ADMIN,
                        "TOMATO_INTERNAL_TOKEN": INTERNAL, "TOMATO_ENCODER_DIR": str(ROOT / ".runtime/encoder"),
                        "TOMATO_PROVIDERS": str(tmp_path / "providers.json")}.items():
        monkeypatch.setenv(name, value)
    for module in (settings,):
        monkeypatch.setattr(module, "REDIS_URL", redis_url)
        monkeypatch.setattr(module, "EVAL_ENABLED", True)
        monkeypatch.setattr(module, "TRACE_PREVIEW", True)
    with Server(providers.app) as upstream, Server(control.app) as plane:
        monkeypatch.setattr(settings, "CONTROL_URL", plane.url)
        (tmp_path / "providers.json").write_text(json.dumps([
            {"name": "alpha", "base_url": upstream.url + "/alpha/v1", "model": "small", "input_inr": 10, "output_inr": 20,
             "quality": 0.4, "baseline_ms": 900, "timeout_s": 1.5, "idle_timeout_s": 1},
            {"name": "beta", "base_url": upstream.url + "/beta/v1", "model": "large", "input_inr": 100, "output_inr": 200,
             "quality": 0.9, "baseline_ms": 200, "timeout_s": 1.5, "idle_timeout_s": 1}]))
        settings.providers.cache_clear()
        with Server(gateway.app) as edge:
            http = httpx.Client(base_url=edge.url, timeout=20)
            auth = {"Authorization": "Bearer " + ADMIN}

            def team(**spec):
                response = http.post("/api/eval/team", json=spec)
                assert response.status_code == 200, response.text
                return response.json()["api_key"]

            unique = itertools.count(1)

            def chat(key, text=None, headers=None, **body):
                text = text or f"Say hello {next(unique)}"  # identical prompts would be served from cache
                messages = body.pop("messages", [{"role": "user", "content": text}])
                return http.post("/v1/chat/completions", json={"model": "auto", "messages": messages, **body},
                                 headers={"Authorization": "Bearer " + key, **(headers or {})})

            async def drain():
                from redis.asyncio import Redis
                client = Redis.from_url(redis_url)
                await tracing.consume(client, once=True)
                await client.aclose()

            def traces():
                time.sleep(0.15)
                asyncio.run(drain())
                with closing(db.connect()) as sql:
                    return [dict(r) for r in sql.execute("SELECT * FROM traces ORDER BY at")]

            def ledger():
                with closing(db.connect()) as sql:
                    return [dict(r) for r in sql.execute("SELECT * FROM ledger ORDER BY at")]

            def admin(method, path, **kwargs):
                return http.request(method, path, headers=auth, **kwargs)

            yield SimpleNamespace(url=edge.url, http=http, team=team, chat=chat, providers=providers, redis=store,
                                  traces=traces, ledger=ledger, admin=admin, monkeypatch=monkeypatch)
    settings.providers.cache_clear()
