"""FastAPI application: admin key management + public /v1 video API."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .config import settings
from .providers import build_provider
from .schemas import KeyCreate, VideoCreate

logger = logging.getLogger("video_gateway")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


# --------------------------------------------------------------------------- app

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    app.state.provider = build_provider()
    stop = asyncio.Event()
    worker = asyncio.create_task(_worker_loop(app, stop))
    try:
        yield
    finally:
        stop.set()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


app = FastAPI(
    title="Video Gateway",
    description="给视频生成模型套一层带 API Key、配额与异步任务的外部接口。",
    version="0.1.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def console() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "provider": app.state.provider.name if hasattr(app.state, "provider") else settings.provider}


# --------------------------------------------------------------------------- auth

def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def require_admin(x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token")) -> None:
    if not x_admin_token or not hmac.compare_digest(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="invalid admin token")


def require_key(authorization: Optional[str] = Header(default=None)) -> dict:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail="missing bearer key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization.split(" ", 1)[1].strip()
    row = db.get_key_by_hash(hash_key(token))
    if row is None or row["revoked"]:
        raise HTTPException(
            status_code=401,
            detail="invalid or revoked api key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return row


# --------------------------------------------------------------------------- serializers

def key_view(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "key_prefix": row["key_prefix"],
        "daily_limit": row["daily_limit"],
        "monthly_seconds": row["monthly_seconds"],
        "max_concurrent": row["max_concurrent"],
        "max_duration": row["max_duration"],
        "created_at": row["created_at"],
        "revoked": bool(row["revoked"]),
    }


def job_view(row: dict) -> dict:
    return {
        "job_id": row["id"],
        "status": row["status"],
        "prompt": row["prompt"],
        "duration": row["duration"],
        "resolution": row["resolution"],
        "aspect_ratio": row["aspect_ratio"],
        "video_url": row["video_url"],
        "error": row["error"],
        "callback_status": row["callback_status"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


# --------------------------------------------------------------------------- admin API

@app.post("/admin/keys", status_code=201, dependencies=[Depends(require_admin)])
def create_key(payload: KeyCreate) -> dict:
    raw = "vg_" + secrets.token_urlsafe(24)
    row = db.create_key(
        key_hash=hash_key(raw),
        key_prefix=raw[:11],
        name=payload.name,
        daily_limit=payload.daily_limit,
        monthly_seconds=payload.monthly_seconds,
        max_concurrent=payload.max_concurrent,
        max_duration=payload.max_duration,
    )
    return {
        **key_view(row),
        "key": raw,
        "notice": "完整 Key 只显示这一次，请立即保存。",
    }


@app.get("/admin/keys", dependencies=[Depends(require_admin)])
def list_keys() -> list[dict]:
    return [key_view(r) for r in db.list_keys()]


@app.post("/admin/keys/{key_id}/revoke", dependencies=[Depends(require_admin)])
def revoke_key(key_id: str) -> dict:
    if not db.revoke_key(key_id):
        raise HTTPException(status_code=404, detail="key not found")
    return {"id": key_id, "revoked": True}


@app.get("/admin/usage", dependencies=[Depends(require_admin)])
def admin_usage() -> list[dict]:
    return [{"key": key_view(r), "usage": db.usage_for_key(r["id"])} for r in db.list_keys()]


# --------------------------------------------------------------------------- public API

def _quota_error(code: str, message: str, **extra) -> HTTPException:
    headers = {"Retry-After": "60"} if code in {"daily_limit_exceeded", "concurrency_limit_exceeded"} else None
    return HTTPException(status_code=429, detail={"code": code, "message": message, **extra}, headers=headers)


@app.post("/v1/videos", status_code=202)
def submit_video(payload: VideoCreate, key: dict = Depends(require_key)) -> dict:
    if payload.duration > key["max_duration"]:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "duration_exceeds_limit",
                "message": f"duration={payload.duration}s 超过该 Key 的单条上限 {key['max_duration']}s",
                "max_duration": key["max_duration"],
            },
        )

    usage = db.usage_for_key(key["id"])

    if usage["daily_jobs"] >= key["daily_limit"]:
        raise _quota_error(
            "daily_limit_exceeded",
            f"今日条数已用完（{usage['daily_jobs']}/{key['daily_limit']}），UTC 00:00 重置",
            daily_limit=key["daily_limit"],
        )
    if usage["month_seconds"] + payload.duration > key["monthly_seconds"]:
        raise _quota_error(
            "monthly_seconds_exceeded",
            f"本月时长额度不足：已用 {usage['month_seconds']}s，本条需要 {payload.duration}s，上限 {key['monthly_seconds']}s",
            monthly_seconds_limit=key["monthly_seconds"],
            month_seconds_used=usage["month_seconds"],
        )
    if usage["active_jobs"] >= key["max_concurrent"]:
        raise _quota_error(
            "concurrency_limit_exceeded",
            f"同时进行的任务已达上限 {key['max_concurrent']}，请等待已有任务完成",
            max_concurrent=key["max_concurrent"],
        )

    job = db.create_job(
        key_id=key["id"],
        prompt=payload.prompt,
        duration=payload.duration,
        resolution=payload.resolution,
        aspect_ratio=payload.aspect_ratio,
        callback_url=str(payload.callback_url) if payload.callback_url else None,
        provider=app.state.provider.name if hasattr(app.state, "provider") else settings.provider,
    )
    return {
        **job_view(job),
        "quota": {
            "daily_used": usage["daily_jobs"] + 1,
            "daily_limit": key["daily_limit"],
            "month_seconds_used": usage["month_seconds"] + payload.duration,
            "month_seconds_limit": key["monthly_seconds"],
        },
    }


@app.get("/v1/videos")
def list_videos(key: dict = Depends(require_key)) -> list[dict]:
    return [job_view(r) for r in db.list_jobs(key["id"])]


@app.get("/v1/videos/{job_id}")
def get_video(job_id: str, key: dict = Depends(require_key)) -> dict:
    job = db.get_job(job_id)
    if job is None or job["key_id"] != key["id"]:
        raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": "job not found"})
    return job_view(job)


@app.get("/v1/usage")
def my_usage(key: dict = Depends(require_key)) -> dict:
    return {
        "usage": db.usage_for_key(key["id"]),
        "limits": {
            "daily_limit": key["daily_limit"],
            "monthly_seconds": key["monthly_seconds"],
            "max_concurrent": key["max_concurrent"],
            "max_duration": key["max_duration"],
        },
    }


# --------------------------------------------------------------------------- worker

async def _worker_loop(application: FastAPI, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await _tick(application)
        except Exception:  # never let one bad job kill the loop
            logger.exception("worker tick failed")
        await asyncio.sleep(settings.worker_interval)


async def _tick(application: FastAPI) -> None:
    provider = application.state.provider

    for job in db.queued_jobs(limit=5):
        try:
            provider_job_id = await provider.submit(job)
        except Exception as exc:
            logger.warning("submit failed for %s: %s", job["id"], exc)
            db.finish_job(job["id"], "failed", None, f"submit error: {exc}")
            continue
        db.mark_running(job["id"], provider_job_id, provider.name)

    for job in db.running_jobs():
        try:
            status, url, error = await provider.poll(job["provider_job_id"])
        except Exception as exc:
            logger.warning("poll failed for %s: %s", job["id"], exc)
            db.finish_job(job["id"], "failed", None, f"poll error: {exc}")
            continue
        if status == "succeeded":
            db.finish_job(job["id"], "succeeded", url, None)
            if job["callback_url"]:
                await _send_webhook(job["id"], job["callback_url"])
        elif status == "failed":
            db.finish_job(job["id"], "failed", None, error or "provider error")


async def _send_webhook(job_id: str, callback_url: str) -> None:
    job = db.get_job(job_id)
    if job is None:
        return
    payload = {**job_view(job), "event": "video.succeeded"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(callback_url, json=payload)
        db.set_callback_status(job_id, f"ok:{resp.status_code}")
    except Exception as exc:
        db.set_callback_status(job_id, f"error:{type(exc).__name__}")
