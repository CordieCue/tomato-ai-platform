import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tomato import db, limits
from tomato.settings import Provider


def test_two_keys_race_for_last_reservation(tmp_path, monkeypatch):
    monkeypatch.setenv("TOMATO_DB",str(tmp_path/"atomic.db"))
    with closing(db.connect()) as conn, conn:
        conn.execute("UPDATE teams SET budget=1000")
        keys = [db.issue_key(conn, "support") for _ in range(2)]
    teams = [db.authenticate(key) for key in keys]
    p = Provider(name="test",model="a",base_url="http://localhost",input_inr=1,output_inr=5,cached_inr=0.5)
    def attempt(team):
        try:
            return limits.reserve(team, team["key_id"], p, {"messages":[]}, 150)
        except limits.Denied as exc:
            assert exc.code == "budget_exceeded"
    with ThreadPoolExecutor(2) as pool:
        holds = [h for h in pool.map(attempt,teams) if h]
    assert len(holds)==1
    assert limits.settle(holds[0], p, None) is None
    assert limits.settle(holds[0], p, {"prompt_tokens":40,"completion_tokens":3,
        "prompt_tokens_details":{"cached_tokens":10}}) == 50 / 1e6
    limits.settle(holds[0],p,{"prompt_tokens":1,"completion_tokens":0})
    with closing(db.connect()) as conn:
        assert tuple(conn.execute("SELECT tokens,amount,status FROM ledger").fetchone())==(43,50,'settled')
    assert attempt(teams[1])


def test_many_threads_share_the_database_without_deadlock(tmp_path, monkeypatch):
    """Regression: SQLite 3.51.0 and 3.51.1 hang when threads keep opening and closing one file."""
    monkeypatch.setenv("TOMATO_DB", str(tmp_path / "busy.db"))
    done = []

    def work():
        for i in range(400):
            with closing(db.connect()) as sql, sql:
                if i % 3:
                    sql.execute("SELECT count(*) FROM ledger").fetchone()
                else:
                    sql.execute("BEGIN IMMEDIATE")
                    sql.execute("UPDATE teams SET rpm=rpm+1 WHERE id='support'")
        done.append(1)
    threads = [threading.Thread(target=work, daemon=True) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert len(done) == 16
    with closing(db.connect()) as sql:
        assert sql.execute("SELECT rpm FROM teams WHERE id='support'").fetchone()[0] == 300 + 16 * 134
