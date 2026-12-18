"""Video generation providers.

A provider only needs two async methods:

    submit(job)  -> provider_job_id
    poll(pid)    -> ("running", None, None) | ("succeeded", video_url, None) | ("failed", None, error)

The gateway defaults to ``MockProvider`` so the whole flow (auth, quota,
webhook, console) can be exercised with zero cost.  Set ``GATEWAY_PROVIDER=zhipu``
and ``ZHIPU_API_KEY`` to route to a real model.
"""
from __future__ import annotations

import time
import uuid
from typing import Protocol

import httpx

from .config import settings


class Provider(Protocol):
    name: str

    async def submit(self, job: dict) -> str: ...

    async def poll(self, provider_job_id: str) -> tuple[str, str | None, str | None]: ...


class MockProvider:
    """Simulates a slow asynchronous video model. No network, no cost."""

    name = "mock"

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self._ready_at: dict[str, float] = {}

    async def submit(self, job: dict) -> str:
        pid = "mock_" + uuid.uuid4().hex[:12]
        self._ready_at[pid] = time.monotonic() + self.delay
        return pid

    async def poll(self, provider_job_id: str) -> tuple[str, str | None, str | None]:
        ready_at = self._ready_at.get(provider_job_id)
        if ready_at is None:
            return "failed", None, "unknown mock job"
        if time.monotonic() < ready_at:
            return "running", None, None
        return "succeeded", f"{settings.public_base_url}/mock-videos/{provider_job_id}.mp4", None


class ZhipuProvider:
    """Experimental adapter for Zhipu BigModel (CogVideoX-Flash / CogVideoX-3).

    The endpoint names and payload fields below follow the public BigModel
    video-generation docs; verify them against https://docs.bigmodel.cn before
    relying on this in production, and keep the model's own usage policy in mind.
    """

    name = "zhipu"
    BASE = "https://open.bigmodel.cn/api/paas/v4"

    def __init__(self, api_key: str, model: str, timeout: float = 60.0) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def submit(self, job: dict) -> str:
        body = {
            "model": self.model,
            "prompt": job["prompt"],
            "duration": job["duration"],
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.BASE}/videos/generations", headers=self._headers(), json=body
            )
            resp.raise_for_status()
            data = resp.json()
        task_id = data.get("id") or data.get("request_id")
        if not task_id:
            raise RuntimeError(f"provider returned no task id: {data}")
        return str(task_id)

    async def poll(self, provider_job_id: str) -> tuple[str, str | None, str | None]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                f"{self.BASE}/async-result/{provider_job_id}", headers=self._headers()
            )
            resp.raise_for_status()
            data = resp.json()
        status = str(data.get("task_status", "")).upper()
        if status in {"SUCCESS", "SUCCEEDED"}:
            results = data.get("video_result") or []
            url = results[0].get("url") if results else None
            return "succeeded", url, None
        if status in {"FAIL", "FAILED", "ERROR", "CANCEL"}:
            return "failed", None, str(data.get("error") or "provider reported failure")
        return "running", None, None


def build_provider(name: str | None = None) -> Provider:
    name = (name or settings.provider).lower()
    if name == "mock":
        return MockProvider(settings.mock_delay)
    if name == "zhipu":
        if not settings.zhipu_api_key:
            raise RuntimeError("GATEWAY_PROVIDER=zhipu requires ZHIPU_API_KEY")
        return ZhipuProvider(settings.zhipu_api_key, settings.zhipu_model)
    raise ValueError(f"unknown provider: {name}")
