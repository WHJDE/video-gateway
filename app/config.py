"""Runtime settings, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    db_path: str
    admin_token: str
    provider: str
    mock_delay: float
    worker_interval: float
    public_base_url: str
    zhipu_api_key: str
    zhipu_model: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            db_path=os.getenv("GATEWAY_DB", str(BASE_DIR / "data" / "gateway.db")),
            admin_token=os.getenv("GATEWAY_ADMIN_TOKEN", "dev-admin-token"),
            provider=os.getenv("GATEWAY_PROVIDER", "mock"),
            mock_delay=float(os.getenv("MOCK_DELAY", "0.6")),
            worker_interval=float(os.getenv("WORKER_INTERVAL", "0.1")),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "http://localhost:8000"),
            zhipu_api_key=os.getenv("ZHIPU_API_KEY", ""),
            zhipu_model=os.getenv("ZHIPU_MODEL", "cogvideox-flash"),
        )


settings = Settings.from_env()

__all__ = ["BASE_DIR", "Settings", "settings"]
