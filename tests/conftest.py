"""Pytest fixtures. Environment must be set before importing app.config."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="video_gateway_test_")
os.environ["GATEWAY_DB"] = str(Path(_tmp) / "test.db")
os.environ["GATEWAY_ADMIN_TOKEN"] = "test-admin-token"
os.environ["GATEWAY_PROVIDER"] = "mock"
os.environ["MOCK_DELAY"] = "0.3"
os.environ["WORKER_INTERVAL"] = "0.03"

import pytest
from fastapi.testclient import TestClient

from app.main import app

ADMIN = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c
