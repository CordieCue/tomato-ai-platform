"""Admission and settlement are independent of the observability pipeline."""
import json
import math
import os
import time
import uuid
from contextlib import closing

from .db import MILLION, connect, period

# A true sliding window. Updates and rejection happen inside one Redis command.
WINDOW = """
local now = redis.call('TIME')
local ms = now[1] * 1000 + math.floor(now[2] / 1000)
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',ms - 60000)
if redis.call('ZCARD',KEYS[1]) >= tonumber(ARGV[1]) then
  local oldest = redis.call('ZRANGE',KEYS[1],0,0,'WITHSCORES')
  if not oldest[2] then return 60 end
  return math.max(1, math.ceil((oldest[2] + 60000 - ms)/1000))
end
redis.call('ZADD',KEYS[1],ms,ARGV[2])
redis.call('EXPIRE',KEYS[1],61)
return 0
"""


class Denied(Exception):
    def __init__(self, code, message, status=429, retry=None):
        self.code, self.message, self.status, self.retry = code, message, status, retry
        super().__init__(message)


async def rate_limit(redis, key_id, rpm, request_id):
    retry = await redis.eval(WINDOW, 1, "rpm:" + key_id, rpm, request_id)
    if retry:
        raise Denied("rate_limit_exceeded", "Requests per minute exceeded", retry=retry)


def cost(provider, inputs, outputs, cached=0):
    cached = max(0, min(cached, inputs))
    cache_price = provider.cached_inr if provider.cached_inr is not None else provider.input_inr
    return math.ceil((inputs - cached) * provider.input_inr + cached * cache_price + outputs * provider.output_inr)


def reserve(team, request_id, provider, payload, output_limit):
    # One token per byte plus chat-template headroom is a conservative bound for
    # the configured text BPEs. Cover message framing, tool schemas and history.
    size = len(json.dumps(payload, ensure_ascii=False).encode()) + 64 + 16 * len(payload["messages"])
    upper = cost(provider, size, output_limit)
    hold = uuid.uuid4().hex
    current = period()
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        used = db.execute("""SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(amount),0)
                          FROM ledger WHERE team_id=? AND period=?""", (team["id"], current)).fetchone()
        caps = db.execute("SELECT token_budget,budget FROM teams WHERE id=?", (team["id"],)).fetchone()
        if used[1] + upper > caps["budget"]:
            raise Denied("budget_exceeded", "Team INR budget exhausted or insufficient for this request")
        if used[0] + size + output_limit > caps["token_budget"]:
            raise Denied("token_budget_exceeded", "Team token budget insufficient for this request")
        if team["evaluator"]:
            total = db.execute("""SELECT COALESCE(SUM(amount),0) FROM ledger JOIN teams
                  ON ledger.team_id=teams.id WHERE teams.evaluator=1 AND period=?""", (current,)).fetchone()[0]
            if total + upper > float(os.getenv("TOMATO_EVAL_CAP_INR", "500")) * MILLION:
                raise Denied("eval_budget_exceeded", "Evaluation allocation exhausted")
        db.execute("""INSERT INTO ledger
            (id, request_id,team_id,period,at,provider,model,tokens,amount,status,rates)
            VALUES(?,?,?,?,?,?,?,?,?,'pending',?)""",
            (hold, request_id, team["id"], current, time.time(), provider.name, provider.model,
             size + output_limit, upper, json.dumps([provider.input_inr, provider.output_inr, provider.cached_inr])))
    return hold


def settle(hold, provider, usage):
    """None means missing usage. Keep the reservation until reconciliation."""
    if usage is None:
        return None
    inputs = usage["prompt_tokens"]
    outputs = usage["completion_tokens"]
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    amount = cost(provider, inputs, outputs, cached)
    with closing(connect()) as db, db:
        db.execute("""UPDATE ledger SET tokens=?, amount=?, input_tokens=?,
            output_tokens=?, cached_tokens=?, status='settled' WHERE id=? AND status='pending'""",
            (inputs + outputs, amount, inputs, outputs, cached, hold))
    return amount / MILLION


def release(hold):
    with closing(connect()) as db, db:
        db.execute("DELETE FROM ledger WHERE id=? AND status='pending'", (hold,))
