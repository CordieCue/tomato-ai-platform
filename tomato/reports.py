"""Read models shared by the admin API and the MCP server. Spend comes from the ledger, never from traces."""
import json
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db

IST = ZoneInfo("Asia/Kolkata")
BUCKETS = {1: 300, 24: 3600, 168: 21600}


def percentile(values, q):
    """Nearest rank, so the figure is always a latency that really happened."""
    ordered = sorted(v for v in values if v is not None)
    return round(ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * q // 100) - 1))], 2) if ordered else None


def failed(status):
    """Server faults and aborted streams. Deliberate 4xx policy answers are counted as rejections."""
    return status >= 500 or status == 499


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def day_window(day="today"):
    """Midnight to midnight in India, where Tomato operates."""
    today = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    if day == "today":
        start = today
    elif day == "yesterday":
        start = today - timedelta(days=1)
    else:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=IST)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def spend(start, end):
    with closing(db.connect()) as sql:
        rows = sql.execute(
            """SELECT t.id, t.name, sum(l.amount) AS amount, sum(l.tokens) AS tokens, count(DISTINCT l.request_id) AS calls,
                      sum(CASE WHEN l.status='pending' THEN l.amount ELSE 0 END) AS pending
               FROM ledger l JOIN teams t ON t.id=l.team_id WHERE l.at>=? AND l.at<?
               GROUP BY t.id ORDER BY amount DESC""", (start, end)).fetchall()
    return [{"id": r["id"], "name": r["name"], "spend_inr": r["amount"] / db.MILLION, "tokens": r["tokens"],
             "requests": r["calls"], "pending_inr": r["pending"] / db.MILLION} for r in rows]


def traffic(start, end, where="", args=()):
    with closing(db.connect()) as sql:
        return sql.execute(
            f"""SELECT at,team_id,provider,status,latency_ms,ttft_ms,overhead_ms,cost_inr,cache,fallback,variant,error,
                       model,redactions FROM traces WHERE at>=? AND at<? {where} ORDER BY at""",
            (start, end, *args)).fetchall()


def digest(rows):
    count = len(rows)
    hits, misses = (sum(r["cache"] == kind for r in rows) for kind in ("hit", "miss"))
    served = [r for r in rows if r["status"] < 400]
    return {
        "requests": count,
        "p50_ms": percentile([r["latency_ms"] for r in served], 50),
        "p95_ms": percentile([r["latency_ms"] for r in served], 95),
        "ttft_p50_ms": percentile([r["ttft_ms"] for r in served], 50),
        "overhead_p95_ms": percentile([r["overhead_ms"] for r in served], 95),
        "error_rate": sum(failed(r["status"]) for r in rows) / count if count else 0,
        "rejected": sum(400 <= r["status"] < 499 for r in rows),
        "cache_hit_rate": hits / (hits + misses) if hits + misses else None,
        "cache_hits": hits, "cache_lookups": hits + misses,
        "fallbacks": sum(r["fallback"] for r in rows), "redactions": sum(r["redactions"] or 0 for r in rows),
    }


def overview(hours):
    end = time.time()
    start, width = end - hours * 3600, BUCKETS[hours]
    rows, teams = traffic(start, end), spend(start, end)
    first = start // width * width
    series = [{"at": iso(first + i * width), "requests": 0, "errors": 0, "spend_inr": 0.0}
              for i in range(int((end - first) // width) + 1)]
    for row in rows:
        bucket = series[min(len(series) - 1, int((row["at"] - first) // width))]
        bucket["requests"] += 1
        bucket["errors"] += failed(row["status"])
        bucket["spend_inr"] += row["cost_inr"] or 0
    counts = {}
    for row in rows:
        counts[row["team_id"]] = counts.get(row["team_id"], 0) + 1
    known = {t["id"] for t in teams}
    with closing(db.connect()) as sql:
        names = dict(sql.execute("SELECT id,name FROM teams").fetchall())
    teams = [{**t, "requests": counts.get(t["id"], t["requests"])} for t in teams] + [
        {"id": k, "name": names[k], "spend_inr": 0, "requests": n} for k, n in counts.items() if k in names and k not in known]
    return {**digest(rows), "spend_inr": sum(t["spend_inr"] for t in teams), "series": series, "teams": teams[:40]}


def provider_stats(name, hours=24):
    rows = [r for r in traffic(time.time() - hours * 3600, time.time(), "AND provider=?", (name,)) if r["cache"] != "hit"]
    return {"requests": len(rows), "p50_ms": percentile([r["latency_ms"] for r in rows], 50)}


def traces(limit=50, team_id=None, run_id=None):
    clauses, args = [], []
    for column, value in (("team_id", team_id), ("run_id", run_id)):
        if value:
            clauses.append(f"x.{column}=?")
            args.append(value)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(db.connect()) as sql:
        rows = sql.execute(f"""SELECT x.*, t.name AS team_name FROM traces x LEFT JOIN teams t ON t.id=x.team_id
                               {where} ORDER BY x.at DESC LIMIT ?""", (*args, limit)).fetchall()
    return [{**dict(r), "at": iso(r["at"]), "attempts": json.loads(r["attempts"] or "[]"),
             "fallback": bool(r["fallback"])} for r in rows]


def teams(limit=100):
    with closing(db.connect()) as sql:
        keys = {}
        for r in sql.execute("SELECT id,prefix,team_id,revoked FROM keys"):
            keys.setdefault(r["team_id"], []).append({"id": r["id"], "prefix": r["prefix"], "revoked": bool(r["revoked"])})
        rows = sql.execute(
            """SELECT t.*, coalesce(b.amount,0) AS spent, coalesce(b.tokens,0) AS spent_tokens
               FROM teams t LEFT JOIN balances b ON b.team_id=t.id AND b.period=?
               ORDER BY t.evaluator, t.created DESC LIMIT ?""", (db.period(), limit)).fetchall()
    return [{
        "id": r["id"], "name": r["name"], "rpm": r["rpm"], "budget_inr": r["budget"] / db.MILLION,
        "token_budget": r["token_budget"], "spent_inr": r["spent"] / db.MILLION, "spent_tokens": r["spent_tokens"],
        "policy": r["policy"], "blocked_topics": json.loads(r["blocked_topics"]), "cache_ttl": r["cache_ttl"],
        "cache_threshold": r["cache_threshold"], "routes": json.loads(r["routes"]), "evaluator": bool(r["evaluator"]),
        "keys": keys.get(r["id"], []),
    } for r in rows]


def experiments():
    with closing(db.connect()) as sql:
        tests = [dict(r) for r in sql.execute("SELECT * FROM experiments ORDER BY active DESC, created DESC LIMIT 20")]
        for test in tests:
            test["active"] = bool(test["active"])
            if test["kind"] == "shadow":
                rows = sql.execute("SELECT * FROM shadow_results WHERE experiment_id=?", (test["id"],)).fetchall()
                good = [r for r in rows if not r["error"]]
                scores = [r["similarity"] for r in good if r["similarity"] is not None]
                test["report"] = {
                    "samples": len(rows), "errors": len(rows) - len(good),
                    "mean_similarity": sum(scores) / len(scores) if scores else None,
                    "same_action_rate": sum(r["same_action"] for r in good) / len(good) if good else None,
                    "primary_p50_ms": percentile([r["primary_ms"] for r in good], 50),
                    "candidate_p50_ms": percentile([r["candidate_ms"] for r in good], 50),
                    "primary_inr": sum(r["primary_inr"] for r in good), "candidate_inr": sum(r["candidate_inr"] for r in good),
                }
            else:
                arms = {}
                for variant in "AB":
                    rows = traffic(test["created"], time.time(), "AND variant=? AND (?='*' OR route=?)",
                                   (variant, test["route"], test["route"]))
                    stats = digest(rows)
                    arms[variant] = {k: stats[k] for k in ("requests", "p50_ms", "p95_ms", "error_rate")}
                    arms[variant]["cost_per_request_inr"] = sum(r["cost_inr"] or 0 for r in rows) / len(rows) if rows else None
                test["report"] = arms
    return tests
