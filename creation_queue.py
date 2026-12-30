"""Durable creation jobs for one application process and one persistent volume.

Only references/fingerprints of credentials are stored. Paid API submissions must
checkpoint their receipt before awaiting anything else; an ambiguous submission
is held for review, never automatically submitted again.
"""
from __future__ import annotations

import asyncio
import contextvars
import fcntl
import hashlib
import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "running", "needs_key", "needs_attention")
TERMINAL = ("succeeded", "failed", "needs_key", "needs_attention")
current_task = contextvars.ContextVar("creation_task", default=None)


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RetryTask(Exception):
    def __init__(self, delay: float, message="上游暂时繁忙，任务将自动重试"):
        self.delay, self.message = delay, message


class NeedsAttention(Exception):
    def __init__(self, message="上游可能已受理请求，已暂停以避免重复付费，请联系管理员核对。", state="needs_attention"):
        self.message, self.state = message, state


class TaskStore:
    def __init__(self, path: Path, max_pending=1000):
        self.path = Path(path)
        self.max_pending = max_pending
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS creation_tasks (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, job_id TEXT NOT NULL,
                    kind TEXT NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    payload TEXT NOT NULL, credential TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', stage TEXT NOT NULL DEFAULT 'queued',
                    checkpoint TEXT NOT NULL DEFAULT '{}', result TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '', error_status INTEGER NOT NULL DEFAULT 500,
                    attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, available_at REAL NOT NULL DEFAULT 0,
                    UNIQUE(owner, request_key)
                );
                CREATE INDEX IF NOT EXISTS creation_tasks_ready
                    ON creation_tasks(kind, state, available_at, created_at);
                CREATE INDEX IF NOT EXISTS creation_tasks_job ON creation_tasks(job_id, created_at);
                CREATE UNIQUE INDEX IF NOT EXISTS creation_tasks_one_active_job
                    ON creation_tasks(job_id) WHERE state IN ('queued','running','needs_key','needs_attention');
                CREATE TABLE IF NOT EXISTS creation_rate_gates (
                    bucket TEXT PRIMARY KEY, next_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS creation_finalized (
                    job_id TEXT PRIMARY KEY, owner TEXT NOT NULL, result TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def decode(row):
        if row is None:
            return None
        data = dict(row)
        for field in ("payload", "credential", "checkpoint", "result"):
            data[field] = json.loads(data[field])
        return data

    def get(self, task_id):
        with self.connect() as conn:
            return self.decode(conn.execute("SELECT * FROM creation_tasks WHERE id=?", (task_id,)).fetchone())

    def by_request(self, owner, request_key):
        with self.connect() as conn:
            return self.decode(conn.execute("SELECT * FROM creation_tasks WHERE owner=? AND request_key=?",
                                            (owner, request_key)).fetchone())

    def active(self, job_id):
        with self.connect() as conn:
            return self.decode(conn.execute("SELECT * FROM creation_tasks WHERE job_id=? AND state IN "
                "('queued','running','needs_key','needs_attention')", (job_id,)).fetchone())

    def latest(self, job_id):
        with self.connect() as conn:
            return self.decode(conn.execute("SELECT * FROM creation_tasks WHERE job_id=? ORDER BY created_at DESC LIMIT 1",
                                            (job_id,)).fetchone())

    def enqueue(self, *, owner, job_id, kind, request_key, request_hash, payload, credential, reserve=None):
        now = time.time()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = self.decode(conn.execute("SELECT * FROM creation_tasks WHERE owner=? AND request_key=?",
                                           (owner, request_key)).fetchone())
            if old:
                if old["fingerprint"] != request_hash:
                    raise HTTPException(409, "同一请求编号不能用于不同的生成内容")
                return old
            active = self.decode(conn.execute("SELECT * FROM creation_tasks WHERE job_id=? AND state IN "
                "('queued','running','needs_key','needs_attention')", (job_id,)).fetchone())
            if active:
                if active["owner"] == owner and active["fingerprint"] == request_hash:
                    return active
                raise HTTPException(409, "这个角色已有创作任务，请等待完成或处理暂停的任务")
            pending = conn.execute("SELECT COUNT(*) FROM creation_tasks WHERE state IN "
                                  "('queued','running','needs_key','needs_attention')").fetchone()[0]
            if pending >= self.max_pending:
                raise HTTPException(503, "创作队列已满，请稍后重试")
            # Same SQLite transaction as admission: duplicates/restarts never charge twice.
            if reserve:
                reserve(conn)
            task_id = uuid.uuid4().hex
            conn.execute("""INSERT INTO creation_tasks
                (id,owner,job_id,kind,request_key,fingerprint,payload,credential,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (task_id, owner, job_id, kind, request_key,
                request_hash, json.dumps(payload, ensure_ascii=False), json.dumps(credential), now, now))
        return self.get(task_id)

    def update(self, task_id, **fields):
        allowed = {"state", "stage", "checkpoint", "result", "error", "error_status", "available_at"}
        if not fields.keys() <= allowed:
            raise ValueError("Unsupported task update")
        values = {k: json.dumps(v, ensure_ascii=False) if k in ("checkpoint", "result") else v for k, v in fields.items()}
        values["updated_at"] = time.time()
        with self.connect() as conn:
            conn.execute("UPDATE creation_tasks SET " + ",".join(f"{k}=?" for k in values) + " WHERE id=?",
                         (*values.values(), task_id))

    def recover(self):
        with self.connect() as conn:
            conn.execute("UPDATE creation_tasks SET state='queued', stage='recovering', updated_at=? WHERE state='running'",
                         (time.time(),))

    def claim(self, kind):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT id FROM creation_tasks WHERE kind=? AND state='queued' AND available_at<=? "
                               "ORDER BY created_at LIMIT 1", (kind, time.time())).fetchone()
            if not row:
                return None
            conn.execute("UPDATE creation_tasks SET state='running', stage='starting', attempts=attempts+1, updated_at=? WHERE id=?",
                         (time.time(), row[0]))
            return self.decode(conn.execute("SELECT * FROM creation_tasks WHERE id=?", (row[0],)).fetchone())

    def rate_slot(self, bucket, interval):
        now = time.time()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT next_at FROM creation_rate_gates WHERE bucket=?", (bucket,)).fetchone()
            delay = max(0, row[0] - now) if row else 0
            if not delay:
                conn.execute("INSERT INTO creation_rate_gates VALUES (?,?) ON CONFLICT(bucket) DO UPDATE SET next_at=excluded.next_at",
                             (bucket, now + interval))
            return delay

    def cooldown(self, bucket, delay):
        with self.connect() as conn:
            conn.execute("INSERT INTO creation_rate_gates VALUES (?,?) ON CONFLICT(bucket) "
                         "DO UPDATE SET next_at=MAX(next_at,excluded.next_at)", (bucket, time.time() + delay))

    def public(self, task):
        result = {k: task[k] for k in ("id", "job_id", "kind", "state", "stage", "error", "attempts", "created_at", "updated_at", "available_at")}
        result["result"] = task["result"] if task["state"] == "succeeded" else {}
        result["queue_position"] = 0
        if task["state"] == "queued":
            with self.connect() as conn:
                result["queue_position"] = conn.execute("SELECT COUNT(*) FROM creation_tasks WHERE kind=? AND state='queued' "
                    "AND created_at<=?", (task["kind"], task["created_at"])).fetchone()[0]
        return result

    def metrics(self):
        with self.connect() as conn:
            counts = {r["state"]: r["n"] for r in conn.execute("SELECT state,COUNT(*) n FROM creation_tasks GROUP BY state")}
            oldest = conn.execute("SELECT MIN(created_at) FROM creation_tasks WHERE state='queued'").fetchone()[0]
        return {"states": counts, "oldest_wait_seconds": round(time.time() - oldest, 1) if oldest else 0,
                "max_pending": self.max_pending}

    def finalized(self, job_id, owner):
        with self.connect() as conn:
            row = conn.execute("SELECT result FROM creation_finalized WHERE job_id=? AND owner=?", (job_id, owner)).fetchone()
        return json.loads(row[0]) if row else None

    def save_finalized(self, job_id, owner, result):
        with self.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO creation_finalized VALUES (?,?,?)", (job_id, owner, json.dumps(result)))


class TaskContext:
    def __init__(self, store, task):
        self.store, self.task = store, task
        self.checkpoint = task["checkpoint"]
        self.part = "images"

    def save(self, **values):
        self.checkpoint.update(values)
        self.store.update(self.task["id"], checkpoint=self.checkpoint)

    def stage(self, name):
        self.store.update(self.task["id"], stage=name)


class CreationQueue:
    def __init__(self, store, runner, workers=None):
        self.store, self.runner = store, runner
        self.workers = workers or {"images": 4, "videos": 8}
        self.tasks = []
        self.lock_file = None

    async def start(self):
        # Multiple uvicorn workers would multiply local FFmpeg limits and BYOK vaults.
        # Fail explicitly rather than silently starting a second scheduler.
        self.lock_file = open(str(self.store.path) + ".creation.lock", "a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock_file.close()
            self.lock_file = None
            raise RuntimeError("Creation queue requires one application process per persistent volume")
        self.store.recover()
        self.tasks = [asyncio.create_task(self._worker(kind), name=f"creation-{kind}-{i}")
                      for kind, count in self.workers.items() for i in range(count)]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        if self.lock_file:
            fcntl.flock(self.lock_file, fcntl.LOCK_UN)
            self.lock_file.close()
            self.lock_file = None

    async def _worker(self, kind):
        while True:
            task = self.store.claim(kind)
            if not task:
                await asyncio.sleep(0.1)
                continue
            ctx = TaskContext(self.store, task)
            token = current_task.set(ctx)
            try:
                result = await self.runner(task)
                self.store.update(task["id"], state="succeeded", stage="completed", result=result, error="")
            except asyncio.CancelledError:
                # Any in-flight POST remains marked 'sending' in its checkpoint.
                self.store.update(task["id"], state="queued", stage="recovering")
                raise
            except NeedsAttention as exc:
                self.store.update(task["id"], state=exc.state, stage=exc.state, error=exc.message)
            except RetryTask as exc:
                if time.time() - task["created_at"] > 24 * 3600:
                    self.store.update(task["id"], state="failed", stage="failed", error="任务超过 24 小时，请联系管理员检查已提交的上游任务")
                else:
                    self.store.update(task["id"], state="queued", stage="retrying", available_at=time.time() + exc.delay, error=exc.message)
            except HTTPException as exc:
                self.store.update(task["id"], state="failed", stage="failed", error=str(exc.detail), error_status=exc.status_code)
            except Exception:
                logger.exception("Creation task failed: %s", task["id"])
                self.store.update(task["id"], state="failed", stage="failed", error="任务处理失败，已保留进度，请联系管理员检查")
            finally:
                current_task.reset(token)
