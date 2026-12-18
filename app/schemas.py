"""Request / response models."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, HttpUrl


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    daily_limit: int = Field(default=20, ge=1, le=10000)
    monthly_seconds: int = Field(default=300, ge=10, le=100000)
    max_concurrent: int = Field(default=2, ge=1, le=50)
    max_duration: int = Field(default=10, ge=1, le=60)


class VideoCreate(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    duration: int = Field(default=5, ge=1, le=60)
    resolution: str = Field(default="720p", pattern=r"^(480p|720p|1080p|4k)$")
    aspect_ratio: str = Field(default="16:9", pattern=r"^\d+:\d+$")
    callback_url: Optional[HttpUrl] = None
