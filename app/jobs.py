import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime


LOG = logging.getLogger("timelapse")


def event(name, **fields):
    LOG.info(json.dumps({"event": name, **fields}, ensure_ascii=True))


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS captures (
                id TEXT PRIMARY KEY, printer TEXT NOT NULL, filename TEXT NOT NULL,
                identity TEXT UNIQUE, state TEXT NOT NULL, started REAL NOT NULL,
                duration REAL, position INTEGER, eventtime REAL, frames INTEGER DEFAULT 0,
                last_layer INTEGER, last_frame REAL, retained INTEGER NOT NULL DEFAULT 1
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_capture
                ON captures(state) WHERE state = 'active';
            CREATE INDEX IF NOT EXISTS capture_history
                ON captures(printer, filename, state, started);
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, label TEXT NOT NULL,
                output TEXT UNIQUE, state TEXT NOT NULL, options TEXT NOT NULL,
                created REAL NOT NULL, ready REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                progress INTEGER NOT NULL DEFAULT 0, pid INTEGER, error TEXT, finished REAL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_render_per_source
                ON jobs(source) WHERE state IN ('pending', 'processing', 'cancelling');
            CREATE INDEX IF NOT EXISTS jobs_source ON jobs(source, created);
            CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, ready);
            CREATE TABLE IF NOT EXISTS render_requests (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id)
            );
        """)

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            yield self.db

    def one(self, sql, args=()):
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def all(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args)]

    def _enqueue(self, db, source, label, options, job_id, explicit=False):
        if explicit:
            request = db.execute("SELECT job_id FROM render_requests WHERE id=?", (job_id,)).fetchone()
            if request:
                return request["job_id"], False
        existing = db.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not existing:
            existing = db.execute("""
                SELECT id FROM jobs WHERE source=?
                AND (?=0 OR state IN ('pending', 'processing', 'cancelling'))
                ORDER BY created DESC LIMIT 1
            """, (source, explicit)).fetchone()
        if existing:
            if explicit:
                db.execute("INSERT INTO render_requests VALUES (?, ?)", (job_id, existing["id"]))
            return existing["id"], False
        now = time.time()
        stem = label.rsplit("/", 1)[-1].removesuffix(".gcode")
        name = re.sub(r"[^\w-]+", "-", stem, flags=re.ASCII).strip("-_")[:64] or "print"
        output = f"{datetime.fromtimestamp(now):%Y-%m-%d_%H-%M-%S}_{name}_{job_id}.mp4"
        render_options = {key: options[key] for key in ("fps", "quality", "resolution", "threads", "timeout", "retries")}
        db.execute("""
            INSERT INTO jobs(id, source, label, output, state, options, created, ready)
            VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
        """, (job_id, source, label, output, json.dumps(render_options), now, now))
        depth = db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0]
        event("render_queued", job_id=job_id, source=source, output=output, pending=depth)
        return job_id, True

    def enqueue(self, source, label, options, job_id=None, explicit=False):
        with self.transaction() as db:
            return self._enqueue(db, source, label, options, job_id or uuid.uuid4().hex, explicit)

    def finish_capture(self, capture, state, options, duration=None, position=None):
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE captures SET state=?, duration=coalesce(?, duration), position=coalesce(?, position)
                WHERE id=? AND state='active'
            """, (state, duration, position, capture["id"])).rowcount
            if changed and state == "completed":
                self._enqueue(db, capture["id"], capture["filename"], options, capture["id"])
        if changed:
            event("capture_finished", capture_id=capture["id"], state=state, frames=capture["frames"])

    def claim(self):
        with self.transaction() as db:
            row = db.execute("""
                SELECT * FROM jobs WHERE state='pending' AND ready<=? ORDER BY ready, created LIMIT 1
            """, (time.time(),)).fetchone()
            if row:
                db.execute("""
                    UPDATE jobs SET state='processing', attempts=attempts+1, progress=0, error=NULL
                    WHERE id=?
                """, (row["id"],))
                return {**dict(row), "attempts": row["attempts"] + 1}
        return None

    def update(self, job_id, **changes):
        with self.transaction() as db:
            db.execute(f"UPDATE jobs SET {', '.join(key + '=?' for key in changes)} WHERE id=?",
                       (*changes.values(), job_id))
