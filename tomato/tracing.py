"""gateway -> bounded memory queue -> Redis Stream -> this consumer -> SQLite.

The request path only ever calls Publisher.emit(), which is a non-blocking queue put. When the
queue or Redis is unavailable traces are dropped and counted. Budgets never depend on traces.
"""
import asyncio
import json
import logging
import os
import time
from contextlib import closing

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from .db import connect
from .settings import REDIS_URL

STREAM, GROUP = "tomato:traces", "store"
COLUMNS = ("id", "team_id", "run_id", "at", "route", "provider", "model", "prompt", "status", "latency_ms", "ttft_ms",
           "input_tokens", "output_tokens", "cost_inr", "cache", "fallback", "error", "attempts", "redactions",
           "variant", "overhead_ms", "similarity", "preview", "stream")
RETENTION_DAYS = float(os.getenv("TOMATO_TRACE_RETENTION_DAYS", "30"))


class Publisher:
    def __init__(self, redis, size=10_000):
        self.redis, self.queue = redis, asyncio.Queue(size)
        self.published = self.dropped = 0

    def emit(self, trace):
        try:
            self.queue.put_nowait(trace)
        except asyncio.QueueFull:
            self.dropped += 1

    async def _send(self, batch):
        for delay in (0.1, 0.5, 2, None):
            try:
                pipe = self.redis.pipeline(transaction=False)
                for trace in batch:
                    pipe.xadd(STREAM, {"t": json.dumps(trace)}, maxlen=200_000, approximate=True)
                await pipe.execute()
                self.published += len(batch)
                return
            except (RedisError, OSError, TimeoutError):
                if delay is None:
                    self.dropped += len(batch)
                    return
                await asyncio.sleep(delay)

    async def run(self):
        while True:
            batch = [await self.queue.get()]
            while len(batch) < 200 and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            await self._send(batch)

    async def drain(self):
        batch = []
        while not self.queue.empty():
            batch.append(self.queue.get_nowait())
        if batch:
            await self._send(batch)


def store(rows):
    """Idempotent by trace ID, so redelivery after a crash is harmless."""
    sql = f"INSERT OR IGNORE INTO traces({','.join(COLUMNS)}) VALUES({','.join('?' * len(COLUMNS))})"
    values = []
    for row in rows:
        row["attempts"] = json.dumps(row.get("attempts") or [])
        values.append([row.get(c) for c in COLUMNS])
    with closing(connect()) as db, db:
        db.executemany(sql, values)


async def consume(redis, name="consumer-1", once=False):
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise
    cursor, swept = "0", 0
    while True:
        # Replay this consumer's unacknowledged entries first, then read new ones.
        reply = await redis.xreadgroup(GROUP, name, {STREAM: cursor}, count=500, block=None if once else 2000)
        entries = reply[0][1] if reply else []
        if not entries and cursor != ">":
            cursor = ">"
            continue
        if entries:
            rows = []
            for _, fields in entries:
                try:
                    rows.append(json.loads(fields[b"t"]))
                except (KeyError, ValueError, TypeError):
                    logging.warning("Skipped a malformed trace entry")
            await asyncio.to_thread(store, rows)
            await redis.xack(STREAM, GROUP, *[key for key, _ in entries])
            if cursor != ">":
                cursor = entries[-1][0]
        elif once:
            return
        if time.time() - swept > 3600:
            swept = time.time()
            with closing(connect()) as db, db:
                db.execute("DELETE FROM traces WHERE at<?", (swept - RETENTION_DAYS * 86400,))


async def main():
    while True:
        redis = Redis.from_url(REDIS_URL, socket_timeout=10)
        try:
            await consume(redis)
        except (RedisError, OSError, TimeoutError) as exc:
            logging.warning("Trace store waiting for Redis (%s)", type(exc).__name__)
            await asyncio.sleep(1)
        finally:
            await redis.aclose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
