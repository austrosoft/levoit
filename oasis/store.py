from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from .model import Sample
from .rules import Rules, default_rules

SCHEMA = """
create table if not exists samples(ts real primary key, rh real, mist int, warm int, ok int, goal real);
create table if not exists events(id integer primary key, ts real, kind text, text text);
create table if not exists rules(id integer primary key, ts real, author text, note text, body text, status text);
create table if not exists weather(ts real primary key, temp real, dew real);
create table if not exists kv(k text primary key, v text);
"""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        os.chmod(path, 0o600)
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        if "raw" not in {c[1] for c in self.db.execute("pragma table_info(samples)")}:
            # Older readings may count a paused humidifier as misting. Keep them, but don't learn from them.
            self.db.executescript("begin; alter table samples add column raw text; update samples set ok=0; commit;")
        if not self.db.execute("select 1 from rules").fetchone():
            self.add_rules(default_rules(), "app", "Starting point", "active")

    def add_sample(self, s: Sample, goal: float | None, raw: dict | None = None):
        self.db.execute("insert or replace into samples(ts,rh,mist,warm,ok,goal,raw) values(?,?,?,?,?,?,?)",
                        (s.ts, s.rh, s.mist, s.warm, int(s.ok), goal, json.dumps(raw) if raw else None))

    def samples(self, since: float) -> list[Sample]:
        return [Sample(t, r, m, w, bool(o)) for t, r, m, w, o in self.db.execute(
            "select ts,rh,mist,warm,ok from samples where ts>=? order by ts", (since,))]

    def history(self, since: float, points: int = 400) -> list[dict]:
        rows = self.db.execute("select ts,rh,mist,warm,ok,goal from samples where ts>=? order by ts",
                               (since,)).fetchall()
        n = max(1, len(rows) // points)
        return [dict(zip(("ts", "rh", "mist", "warm", "ok", "goal"), r)) for r in rows[::-1][::n][::-1]]

    def first_sample(self) -> float | None:
        return self.db.execute("select min(ts) from samples").fetchone()[0]

    def last_weather(self) -> float | None:
        return self.db.execute("select max(ts) from weather").fetchone()[0]

    def weather(self, since: float) -> list[tuple]:
        return self.db.execute("select ts,temp,dew from weather where ts>=? order by ts", (since,)).fetchall()

    def set_weather(self, rows: list[tuple], replace: bool = False):
        self.db.execute("begin")
        if replace:
            self.db.execute("delete from weather")
        self.db.executemany("insert or replace into weather values(?,?,?)", rows)
        self.db.execute("commit")

    def event(self, kind: str, text: str):
        self.db.execute("insert into events(ts,kind,text) values(?,?,?)", (time.time(), kind, text[:500]))

    def events(self, n: int = 40) -> list[dict]:
        return [{"ts": t, "kind": k, "text": x} for t, k, x in self.db.execute(
            "select ts,kind,text from events order by id desc limit ?", (n,))]

    def rules(self) -> Rules:
        return Rules.model_validate_json(self.db.execute(
            "select body from rules where status='active' order by id desc limit 1").fetchone()[0])

    def add_rules(self, r: Rules, author: str, note: str, status: str) -> int:
        self.db.execute("begin")
        if status == "active":
            self.db.execute("update rules set status='old' where status='active'")
        else:
            self.db.execute("update rules set status='superseded' where status='proposed'")
        i = self.db.execute("insert into rules(ts,author,note,body,status) values(?,?,?,?,?)",
                            (time.time(), author, note[:600], r.model_dump_json(), status)).lastrowid
        self.db.execute("commit")
        return i

    def versions(self, n: int = 15) -> list[dict]:
        return [{"id": i, "ts": t, "author": a, "note": o, "status": s, "rules": json.loads(b)}
                for i, t, a, o, b, s in self.db.execute(
                    "select id,ts,author,note,body,status from rules order by id desc limit ?", (n,))]

    def version(self, i: int) -> tuple[Rules, str, str] | None:
        r = self.db.execute("select body,status,note from rules where id=?", (i,)).fetchone()
        return (Rules.model_validate_json(r[0]), r[1], r[2]) if r else None

    def set_status(self, i: int, status: str):
        self.db.execute("update rules set status=? where id=?", (status, i))

    def get(self, k: str, default=None):
        r = self.db.execute("select v from kv where k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k: str, v):
        self.db.execute("insert or replace into kv values(?,?)", (k, json.dumps(v)))

    def delete(self, k: str):
        self.db.execute("delete from kv where k=?", (k,))

    def prune(self):
        self.db.execute("delete from samples where ts<?", (time.time() - 90 * 86400,))
        self.db.execute("delete from events where ts<?", (time.time() - 90 * 86400,))
        self.db.execute("delete from weather where ts<?", (time.time() - 90 * 86400,))
