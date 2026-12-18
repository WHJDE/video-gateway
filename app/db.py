"""SQLite persistence layer: API keys, jobs and quota accounting."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id              TEXT PRIMARY KEY,
    key_hash        TEXT NOT NULL UNIQUE,
    key_prefix      TEXT NOT NULL,
    name            TEXT NOT NULL,
    daily_limit     INTEGER NOT NULL,
    monthly_seconds INTEGER NOT NULL,
    max_concurrent  INTEGER NOT NULL,
    max_duration    INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    revoked         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    key_id          TEXT NOT NULL,
    prompt          TEXT NOT NULL,
    duration        INTEGER NOT NULL,
    resolution      TEXT NOT NULL,
    aspect_ratio    TEXT NOT NULL,
    status          TEXT NOT NULL,
    provider        TEXT NOT NULL,
    provider_job_id TEXT,
    video_url       TEXT,
    error           TEXT,
    callback_url    TEXT,
    callback_status TEXT,
    created_at      TEXT NOT NULL,
    started_at      TEXT,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_key_created ON jobs(key_id, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""


def connect() -> sqlite3.Connection:
    Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# --------------------------------------------------------------------------- keys

def create_key(
    *,
    key_hash: str,
    key_prefix: str,
    name: str,
    daily_limit: int,
    monthly_seconds: int,
    max_concurrent: int,
    max_duration: int,
) -> dict:
    row = {
        "id": new_id("key"),
        "key_hash": key_hash,
        "key_prefix": key_prefix,
        "name": name,
        "daily_limit": daily_limit,
        "monthly_seconds": monthly_seconds,
        "max_concurrent": max_concurrent,
        "max_duration": max_duration,
        "created_at": utcnow(),
        "revoked": 0,
    }
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO api_keys
               (id, key_hash, key_prefix, name, daily_limit, monthly_seconds,
                max_concurrent, max_duration, created_at, revoked)
               VALUES (:id, :key_hash, :key_prefix, :name, :daily_limit, :monthly_seconds,
                       :max_concurrent, :max_duration, :created_at, :revoked)""",
            row,
        )
        conn.commit()
    finally:
        conn.close()
    return row


def get_key_by_hash(key_hash: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (key_hash,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_key(key_id: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_keys() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM api_keys ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def revoke_key(key_id: str) -> bool:
    conn = connect()
    try:
        cur = conn.execute("UPDATE api_keys SET revoked = 1 WHERE id = ?", (key_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# --------------------------------------------------------------------------- quota

def usage_for_key(key_id: str, now: str | None = None) -> dict:
    """Usage snapshot for quota checks.

    Failed jobs are neither counted nor billed, so a provider outage
    never burns a caller's quota.
    """
    now = now or utcnow()
    day_start = now[:10] + "T00:00:00.000000Z"
    month_start = now[:7] + "-01T00:00:00.000000Z"
    conn = connect()
    try:
        daily_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE key_id = ? AND created_at >= ? AND status != 'failed'",
            (key_id, day_start),
        ).fetchone()[0]
        month_seconds = conn.execute(
            "SELECT COALESCE(SUM(duration), 0) FROM jobs "
            "WHERE key_id = ? AND created_at >= ? AND status != 'failed'",
            (key_id, month_start),
        ).fetchone()[0]
        active_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE key_id = ? AND status IN ('queued', 'running')",
            (key_id,),
        ).fetchone()[0]
        total_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE key_id = ?", (key_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "daily_jobs": daily_jobs,
        "month_seconds": month_seconds,
        "active_jobs": active_jobs,
        "total_jobs": total_jobs,
    }


# --------------------------------------------------------------------------- jobs

def create_job(
    *,
    key_id: str,
    prompt: str,
    duration: int,
    resolution: str,
    aspect_ratio: str,
    callback_url: str | None,
    provider: str,
) -> dict:
    row = {
        "id": new_id("job"),
        "key_id": key_id,
        "prompt": prompt,
        "duration": duration,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "status": "queued",
        "provider": provider,
        "provider_job_id": None,
        "video_url": None,
        "error": None,
        "callback_url": callback_url,
        "callback_status": None,
        "created_at": utcnow(),
        "started_at": None,
        "finished_at": None,
    }
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO jobs
               (id, key_id, prompt, duration, resolution, aspect_ratio, status, provider,
                provider_job_id, video_url, error, callback_url, callback_status,
                created_at, started_at, finished_at)
               VALUES (:id, :key_id, :prompt, :duration, :resolution, :aspect_ratio, :status,
                       :provider, :provider_job_id, :video_url, :error, :callback_url,
                       :callback_status, :created_at, :started_at, :finished_at)""",
            row,
        )
        conn.commit()
    finally:
        conn.close()
    return row


def get_job(job_id: str) -> dict | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_jobs(key_id: str, limit: int = 50) -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE key_id = ? ORDER BY created_at DESC LIMIT ?",
            (key_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def queued_jobs(limit: int = 5) -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def running_jobs() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'running' ORDER BY started_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def mark_running(job_id: str, provider_job_id: str, provider: str) -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE jobs SET status = 'running', provider_job_id = ?, provider = ?, "
            "started_at = ? WHERE id = ?",
            (provider_job_id, provider, utcnow(), job_id),
        )
        conn.commit()
    finally:
        conn.close()


def finish_job(job_id: str, status: str, video_url: str | None, error: str | None) -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE jobs SET status = ?, video_url = ?, error = ?, finished_at = ? WHERE id = ?",
            (status, video_url, error, utcnow(), job_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_callback_status(job_id: str, callback_status: str) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE jobs SET callback_status = ? WHERE id = ?", (callback_status, job_id))
        conn.commit()
    finally:
        conn.close()
