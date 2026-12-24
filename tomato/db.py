"""Storage shared by the processes on one host. Money is integer micro-INR."""
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
_lock = threading.Lock()
_ready = set()
_idle = {}
MILLION = 1_000_000

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS teams(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, rpm INTEGER NOT NULL,
 budget INTEGER NOT NULL, token_budget INTEGER NOT NULL, policy TEXT NOT NULL,
 blocked_topics TEXT NOT NULL, cache_ttl INTEGER NOT NULL, cache_threshold REAL NOT NULL,
 routes TEXT NOT NULL, created REAL NOT NULL, evaluator INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS keys(
 id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL, prefix TEXT NOT NULL,
 team_id TEXT REFERENCES teams(id), revoked INTEGER DEFAULT 0, expires REAL
);
CREATE TABLE IF NOT EXISTS ledger(
 id TEXT PRIMARY KEY, request_id TEXT NOT NULL, team_id TEXT NOT NULL, period TEXT NOT NULL,
 at REAL NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
 tokens INTEGER NOT NULL, amount INTEGER NOT NULL, status TEXT NOT NULL,
 input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
 rates TEXT NOT NULL, cached_tokens INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS balances(
 team_id TEXT NOT NULL, period TEXT NOT NULL, tokens INTEGER NOT NULL, amount INTEGER NOT NULL,
 PRIMARY KEY(team_id, period)
);
CREATE INDEX IF NOT EXISTS team_ledger ON ledger(team_id, period, status);
CREATE INDEX IF NOT EXISTS ledger_request ON ledger(request_id, team_id);
CREATE INDEX IF NOT EXISTS ledger_at ON ledger(at);
CREATE TABLE IF NOT EXISTS traces(
 id TEXT PRIMARY KEY, team_id TEXT, run_id TEXT, at REAL, route TEXT,
 provider TEXT, model TEXT, prompt TEXT, status INTEGER, latency_ms REAL,
 ttft_ms REAL, input_tokens INTEGER, output_tokens INTEGER, cost_inr REAL,
 cache TEXT, fallback INTEGER, error TEXT, attempts TEXT, redactions INTEGER,
 variant TEXT, overhead_ms REAL, similarity REAL, preview TEXT, stream INTEGER
);
CREATE INDEX IF NOT EXISTS traces_at ON traces(at);
CREATE INDEX IF NOT EXISTS traces_run ON traces(run_id);
CREATE TABLE IF NOT EXISTS cache(
 scope TEXT, question TEXT, expires REAL, embedding BLOB, signature TEXT, response TEXT,
 PRIMARY KEY(scope, question)
);
CREATE INDEX IF NOT EXISTS cache_ttl ON cache(expires);
CREATE INDEX IF NOT EXISTS cache_candidates ON cache(scope, signature, expires);
CREATE TABLE IF NOT EXISTS quality(model TEXT PRIMARY KEY, score REAL);
CREATE TABLE IF NOT EXISTS experiments(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, route TEXT NOT NULL, control TEXT NOT NULL, candidate TEXT NOT NULL,
 percent REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_experiment ON experiments(kind, route) WHERE active=1;
CREATE TABLE IF NOT EXISTS shadow_results(
 request_id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, at REAL NOT NULL, primary_model TEXT, candidate TEXT,
 similarity REAL, same_action INTEGER, primary_ms REAL, candidate_ms REAL, primary_inr REAL, candidate_inr REAL,
 error TEXT
);
"""


def primary():
    return "support"


class Pooled(sqlite3.Connection):
    """close() returns the connection to the pool.

    Opening one per operation costs a few milliseconds and, on SQLite 3.51.0 and 3.51.1, deadlocks when many
    threads open and close the same file (fixed upstream in 3.51.2). scripts/loadtest.py found it at 50 streams.
    """

    def close(self):
        if self.in_transaction:
            self.rollback()
        _idle.setdefault(self.path, []).append(self)


def connect():
    path = Path(os.getenv("TOMATO_DB", ".runtime/data/tomato.db")).resolve()
    try:
        return _idle[path].pop()  # list.pop is atomic, so a connection has one user at a time
    except (KeyError, IndexError):
        pass
    path.parent.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(path, timeout=5, factory=Pooled, check_same_thread=False)
    db.path, db.row_factory = path, sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=NORMAL")
    if path not in _ready:
        # Switching a new file to WAL ignores the busy timeout, so workers starting together take turns.
        with _lock, open(f"{path}.lock", "w") as turn:
            fcntl.flock(turn, fcntl.LOCK_EX)
            if path not in _ready:
                db.executescript(SCHEMA)
                with db:
                    db.execute("""INSERT OR IGNORE INTO teams VALUES
                        ('support','Customer support',300,?,10000000,'cheapest','[]',
                         3600,0.78,'{}',?,0)""", (5000 * MILLION, time.time()))
                _ready.add(path)
    return db


def drain():
    """Really close every idle connection. Used between tests."""
    while _idle:
        for db in _idle.popitem()[1]:
            sqlite3.Connection.close(db)


def period():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def internal_token():
    value = os.environ.get("TOMATO_INTERNAL_TOKEN", "")
    if len(value) < 24:
        raise RuntimeError("Run python -m tomato.setup or set TOMATO_INTERNAL_TOKEN.")
    return value


def service_key(team_id):
    token = hmac.digest(internal_token().encode(), team_id.encode(), "sha256").hex()
    return "tm_svc_" + token


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def issue_key(db, team_id, expires=None):
    key = "tm_" + secrets.token_urlsafe(32)
    db.execute("INSERT INTO keys(id,digest,prefix,team_id,expires) VALUES(?,?,?,?,?)",
               (uuid.uuid4().hex, digest(key), key[:10], team_id, expires))
    return key


def create_team(db, data, evaluator=False):
    team_id = uuid.uuid4().hex
    db.execute("INSERT INTO teams VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (team_id, data.name, data.rpm, round(data.budget_inr * MILLION),
                data.token_budget, data.policy, json.dumps(data.blocked_topics),
                data.cache_ttl, data.cache_threshold, json.dumps(data.routes),
                time.time(), int(evaluator)))
    return team_id, issue_key(db, team_id, time.time() + 7 * 86400 if evaluator else None)


def authenticate(key):
    with closing(connect()) as db:
        if key.startswith("tm_svc_") and secrets.compare_digest(key, service_key(primary())):
            row = db.execute("SELECT *, 'internal' AS key_id FROM teams WHERE id=?", (primary(),)).fetchone()
        else:
            row = db.execute("""SELECT teams.*,keys.id AS key_id FROM keys
                JOIN teams ON teams.id=keys.team_id WHERE digest=? AND revoked=0
                AND (expires IS NULL OR expires>?)""", (digest(key), time.time())).fetchone()
        if row:
            team = dict(row)
            for field in ("routes", "blocked_topics"):
                team[field] = json.loads(team[field])
            return team
