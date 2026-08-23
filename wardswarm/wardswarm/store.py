"""SQLite persistence: the swarm's shared memory.

Every bot is stateless; all durable state lives here. That means a run can be
killed at any point and resumed, and it means two bots that find the same ward
from different directions cannot clobber each other -- they each append
evidence and the resolver reconciles later.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from .models import Congregation, Evidence, Task

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    priority INTEGER NOT NULL,
    depth INTEGER NOT NULL,
    parent TEXT,
    origin TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state, priority);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT,
    source_url TEXT,
    bot TEXT,
    confidence REAL,
    observed_at REAL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS evidence_key ON evidence(key, field);
-- The same claim from the same source via the same bot is one claim, no matter
-- how many task paths rediscover it. Without this a page reached by ten
-- queries would get ten votes.
CREATE UNIQUE INDEX IF NOT EXISTS evidence_uniq
    ON evidence(key, field, value, source_url, bot);

CREATE TABLE IF NOT EXISTS congregations (
    key TEXT PRIMARY KEY,
    name TEXT, unit_number TEXT, kind TEXT, age_range TEXT, language TEXT,
    stake TEXT, address TEXT, lat REAL, lng REAL,
    meeting_day TEXT, sacrament_time TEXT, block_minutes INTEGER,
    confidence REAL, conflicts TEXT, sources TEXT, flags TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    status INTEGER,
    etag TEXT,
    last_modified TEXT,
    body TEXT,
    fetched_at REAL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL, finished_at REAL, config TEXT, stats TEXT
);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    # -- tasks -------------------------------------------------------------
    def seen_task(self, task_id: str) -> bool:
        with self._lock:
            row = self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone()
        return row is not None

    def put_task(self, task: Task, state: str = "pending") -> bool:
        """Insert a task. Returns False if it was already known (dedupe)."""
        row = task.to_row()
        with self._lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO tasks"
                " (id, kind, payload, priority, depth, parent, origin, state,"
                "  attempts, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], row["kind"], row["payload"], row["priority"], row["depth"],
                 row["parent"], row["origin"], state, row["attempts"],
                 row["created_at"], time.time()),
            )
            self.db.commit()
            return cur.rowcount == 1

    def mark_task(self, task: Task, state: str, error: str = "") -> None:
        with self._lock:
            self.db.execute(
                "UPDATE tasks SET state=?, attempts=?, error=?, updated_at=? WHERE id=?",
                (state, task.attempts, error[:500], time.time(), task.id),
            )
            self.db.commit()

    def pending_tasks(self) -> list[Task]:
        """Tasks left over from an interrupted run, for --resume."""
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM tasks WHERE state IN ('pending','running') ORDER BY priority"
            ).fetchall()
        return [
            Task(kind=r["kind"], payload=json.loads(r["payload"]), priority=r["priority"],
                 depth=r["depth"], parent=r["parent"], origin=r["origin"],
                 attempts=r["attempts"], created_at=r["created_at"] or time.time())
            for r in rows
        ]

    # -- evidence ----------------------------------------------------------
    def add_evidence(self, items) -> int:
        rows = [e.to_row() for e in items]
        if not rows:
            return 0
        with self._lock:
            self.db.executemany(
                "INSERT OR IGNORE INTO evidence (key, field, value, source_url, bot, confidence,"
                " observed_at, note) VALUES (:key,:field,:value,:source_url,:bot,"
                ":confidence,:observed_at,:note)",
                rows,
            )
            self.db.commit()
        return len(rows)

    def evidence_for(self, key: str) -> list[Evidence]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM evidence WHERE key=?", (key,)).fetchall()
        return [Evidence(key=r["key"], field=r["field"], value=r["value"],
                         source_url=r["source_url"], bot=r["bot"],
                         confidence=r["confidence"], observed_at=r["observed_at"],
                         note=r["note"] or "") for r in rows]

    def evidence_keys(self) -> list[str]:
        with self._lock:
            rows = self.db.execute("SELECT DISTINCT key FROM evidence").fetchall()
        return [r["key"] for r in rows]

    def all_evidence(self) -> list[Evidence]:
        keys = self.evidence_keys()
        out: list[Evidence] = []
        for k in keys:
            out.extend(self.evidence_for(k))
        return out

    # -- congregations -----------------------------------------------------
    def upsert_congregation(self, c: Congregation) -> None:
        row = c.to_row()
        row["updated_at"] = time.time()
        with self._lock:
            self.db.execute(
                "INSERT INTO congregations (key,name,unit_number,kind,age_range,language,"
                "stake,address,lat,lng,meeting_day,sacrament_time,block_minutes,confidence,"
                "conflicts,sources,flags,updated_at) VALUES (:key,:name,:unit_number,:kind,"
                ":age_range,:language,:stake,:address,:lat,:lng,:meeting_day,:sacrament_time,"
                ":block_minutes,:confidence,:conflicts,:sources,:flags,:updated_at)"
                " ON CONFLICT(key) DO UPDATE SET name=excluded.name,"
                " unit_number=excluded.unit_number, kind=excluded.kind,"
                " age_range=excluded.age_range, language=excluded.language,"
                " stake=excluded.stake, address=excluded.address, lat=excluded.lat,"
                " lng=excluded.lng, meeting_day=excluded.meeting_day,"
                " sacrament_time=excluded.sacrament_time, block_minutes=excluded.block_minutes,"
                " confidence=excluded.confidence, conflicts=excluded.conflicts,"
                " sources=excluded.sources, flags=excluded.flags, updated_at=excluded.updated_at",
                row,
            )
            self.db.commit()

    def congregations(self) -> list[Congregation]:
        with self._lock:
            rows = self.db.execute("SELECT * FROM congregations ORDER BY name").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d.pop("updated_at", None)
            for k in ("conflicts", "sources", "flags"):
                d[k] = json.loads(d[k]) if d[k] else []
            out.append(Congregation(**d))
        return out

    # -- http cache --------------------------------------------------------
    def cached(self, url: str) -> sqlite3.Row | None:
        with self._lock:
            return self.db.execute("SELECT * FROM http_cache WHERE url=?", (url,)).fetchone()

    def cache_put(self, url: str, status: int, body: str, etag: str = "",
                  last_modified: str = "") -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO http_cache (url,status,etag,last_modified,body,fetched_at)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET status=excluded.status,"
                " etag=excluded.etag, last_modified=excluded.last_modified,"
                " body=excluded.body, fetched_at=excluded.fetched_at",
                (url, status, etag, last_modified, body, time.time()),
            )
            self.db.commit()

    def cache_touch(self, url: str) -> None:
        with self._lock:
            self.db.execute("UPDATE http_cache SET fetched_at=? WHERE url=?", (time.time(), url))
            self.db.commit()

    # -- runs --------------------------------------------------------------
    def start_run(self, config: dict) -> int:
        with self._lock:
            cur = self.db.execute(
                "INSERT INTO runs (started_at, config) VALUES (?,?)",
                (time.time(), json.dumps(config, default=str)),
            )
            self.db.commit()
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict) -> None:
        with self._lock:
            self.db.execute(
                "UPDATE runs SET finished_at=?, stats=? WHERE id=?",
                (time.time(), json.dumps(stats, default=str), run_id),
            )
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()
