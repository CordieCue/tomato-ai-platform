"""Measure gateway overhead with concurrent streams against a paced fake provider.

The fake provider waits 200 ms, then sends tokens for 0.8 s, one every --gap seconds. Callers, provider and gateway
run in separate processes with a private Redis and database, so the result is the cost of the gateway, not of a model.

    python scripts/loadtest.py --streams 50 --requests 1000 --workers 2
"""
import argparse
import asyncio
import json
import os
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FIRST_TOKEN, GAP = 0.2, float(os.getenv("LOAD_GAP_S", "0.02"))
TOKENS = round(0.8 / GAP)
TOOL = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}


async def fake_provider(scope, receive, send):
    """Bare ASGI, so the baseline is as fast as Python allows."""
    if scope["type"] != "http":
        return
    while (await receive()).get("more_body"):
        pass
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})

    async def event(value):
        await send({"type": "http.response.body", "body": b"data: " + value + b"\n\n", "more_body": True})
    await asyncio.sleep(FIRST_TOKEN)
    due = time.monotonic()
    for i in range(TOKENS):
        await event(json.dumps({"choices": [{"index": 0, "delta": {"content": f"word{i} "}, "finish_reason": None}]}).encode())
        due += GAP
        await asyncio.sleep(max(0, due - time.monotonic()))
    await event(b'{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}')
    await event(json.dumps({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": TOKENS,
                                                     "total_tokens": 20 + TOKENS}}).encode())
    await event(b"[DONE]")
    await send({"type": "http.response.body", "body": b""})


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def percentile(values, q):
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * q // 100) - 1)]


async def one(client, url, key, body):
    started, first, chunks, done = time.perf_counter(), None, 0, False
    headers = {"Authorization": "Bearer " + key}
    async with client.stream("POST", url + "/v1/chat/completions", json=body, headers=headers) as reply:
        async for line in reply.aiter_lines():
            if line == "data: [DONE]":
                done = True
            elif line.startswith("data: ") and '"content":"word' in line.replace(": ", ":"):
                first = first or (time.perf_counter() - started) * 1000
                chunks += 1
        whole = chunks == (1 if reply.headers.get("x-tomato-cache") == "hit" else TOKENS)
        return {"ok": reply.status_code == 200 and done and whole, "first": first,
                "total": (time.perf_counter() - started) * 1000, "overhead": reply.headers.get("x-tomato-overhead-ms")}


async def drive(url, key, streams, requests, extra, prompts=()):
    """Closed loop: `streams` callers, each starting its next request as soon as the last one ends."""
    left = iter(range(requests))
    results = []
    async with httpx.AsyncClient(timeout=60, trust_env=False, limits=httpx.Limits(max_connections=streams)) as client:
        async def caller(offset):
            await asyncio.sleep(offset * (FIRST_TOKEN + GAP * TOKENS) / streams)  # spread the first wave
            for n in left:
                text = prompts[n % len(prompts)] if prompts else f"Summarise ticket {uuid.uuid4().hex[:12]} about a late delivery"
                body = {
                    "model": "paced-a", "stream": True, "temperature": 0, "max_tokens": 64,
                    "messages": [{"role": "user", "content": text}], **extra}
                try:
                    results.append(await one(client, url, key, body))
                except httpx.HTTPError as exc:
                    results.append({"ok": False, "first": None, "total": 0, "overhead": None, "error": type(exc).__name__})
                if results[-1]["total"] < 1000 * FIRST_TOKEN:
                    await asyncio.sleep(1)  # keep the same request rate when the cache answers instantly
        started = time.perf_counter()
        await asyncio.gather(*(caller(i) for i in range(streams)))
    return results, time.perf_counter() - started


def client_process(arguments):
    return asyncio.run(drive(*arguments))


def report(name, results, seconds, baseline=None):
    first = [r["first"] for r in results if r["ok"]]
    line = {"case": name, "requests": len(results), "failed": sum(not r["ok"] for r in results),
            "rps": round(len(results) / seconds, 1), "ttft_p50_ms": round(statistics.median(first), 1),
            "ttft_p95_ms": round(percentile(first, 95), 1), "ttft_p99_ms": round(percentile(first, 99), 1)}
    if baseline:
        own = [float(r["overhead"]) for r in results if r["overhead"]]
        line |= {"added_p50_ms": round(line["ttft_p50_ms"] - baseline["ttft_p50_ms"], 1),
                 "added_p95_ms": round(line["ttft_p95_ms"] - baseline["ttft_p95_ms"], 1),
                 "gateway_reported_p95_ms": round(percentile(own, 95), 1)}
    print(json.dumps(line), flush=True)
    return line


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--streams", type=int, default=50)
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--gap", type=float, default=GAP, help="seconds between tokens")
    args = parser.parse_args()
    if args.gap != GAP:  # the fake provider is another process, so pass the pace through the environment
        os.execve(sys.executable, [sys.executable, *sys.argv], os.environ | {"LOAD_GAP_S": str(args.gap)})
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so the finally block stops the children
    folder = Path(tempfile.mkdtemp(prefix="tomato-load-"))
    redis_port, fake_port, port = free_port(), free_port(), free_port()
    common = {"model": "", "input_inr": 10, "output_inr": 40}
    (folder / "providers.json").write_text(json.dumps([
        {**common, "name": name, "model": "paced-" + name[-1], "base_url": f"http://127.0.0.1:{fake_port}/v1"}
        for name in ("fake-a", "fake-b")]))
    os.environ |= {
        "TOMATO_DB": str(folder / "load.db"), "TOMATO_REDIS_URL": f"redis://127.0.0.1:{redis_port}/0",
        "TOMATO_PROVIDERS": str(folder / "providers.json"), "TOMATO_INTERNAL_TOKEN": "load-test-internal-token-000",
        "TOMATO_ENCODER_DIR": str(ROOT / ".runtime/encoder")}
    redis = shutil.which("redis-server") or str(Path(sys.executable).parent / "redis-server")
    web = [sys.executable, "-m", "uvicorn", "--no-access-log", "--log-level", "warning"]
    commands = [
        [redis, "--port", str(redis_port), "--save", "", "--appendonly", "no", "--dir", str(folder)],
        [*web, "--app-dir", str(ROOT / "scripts"), "loadtest:fake_provider", "--port", str(fake_port), "--lifespan", "off",
         "--workers", str(max(1, args.streams // 100))],
        [*web, "tomato.gateway:app", "--port", str(port), "--workers", str(args.workers)],
    ]
    processes, clients = [], ProcessPoolExecutor(max(1, args.streams // 50))
    try:
        for command in commands:
            processes.append(subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL))
            time.sleep(0.5)
        for _ in range(120):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.25)
        else:
            raise SystemExit("The gateway did not start.")
        from tomato import db
        from tomato.settings import TeamSpec
        with closing(db.connect()) as sql, sql:
            key = db.create_team(sql, TeamSpec(name="Load", rpm=1_000_000, budget_inr=1e6, token_budget=10**9))[1]

        def run(target, amount, extra=None, prompts=()):
            # One Python client can pace about 50 streams accurately, so larger runs use more client processes.
            share = max(1, args.streams // 50)
            jobs = [(f"http://127.0.0.1:{target}", key, args.streams // share, -(-amount // share), extra or {}, prompts)] * share
            parts = list(clients.map(client_process, jobs))
            return [r for results, _ in parts for r in results], max(seconds for _, seconds in parts)
        run(port, args.streams * 2)  # warm connections, threads and the encoder
        print(f"{args.streams} concurrent streams, {args.workers} gateway worker(s), {os.cpu_count()} CPUs")
        direct = report("direct to provider", *run(fake_port, args.requests))
        worst = report("gateway, cache lookup and miss", *run(port, args.requests), direct)
        report("gateway, tools (cache bypass)", *run(port, args.requests, {"tools": [TOOL]}), direct)
        same = ("What is the capital of France?", "Tell me the capital of France", "Name the capital city of France")
        run(port, 3, prompts=same)
        time.sleep(1)
        report("gateway, cache hit", *run(port, args.requests, prompts=same))
        with closing(db.connect()) as sql:
            rows = sql.execute("SELECT status, count(*), sum(tokens) FROM ledger GROUP BY status").fetchall()
        print("ledger", [tuple(r) for r in rows])
        sys.exit(bool(worst["failed"]))
    finally:
        clients.shutdown(cancel_futures=True)
        for process in reversed(processes):
            process.terminate()
        for process in processes:
            process.wait(15)
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
