"""End-to-end tests against the MockProvider (no network needed)."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from conftest import ADMIN


def make_key(client, **overrides):
    payload = {"name": "test-key", **overrides}
    resp = client.post("/admin/keys", json=payload, headers=ADMIN)
    assert resp.status_code == 201, resp.text
    return resp.json()


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def wait_job(client, key, job_id, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/v1/videos/{job_id}", headers=bearer(key))
        assert resp.status_code == 200, resp.text
        data = resp.json()
        if data["status"] in ("succeeded", "failed"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_health(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_create_key_returns_secret_once(client):
    data = make_key(client, name="once", daily_limit=5)
    assert data["key"].startswith("vg_")
    assert data["key_prefix"] == data["key"][:11]
    listing = client.get("/admin/keys", headers=ADMIN).json()
    same = [k for k in listing if k["id"] == data["id"]]
    assert same and "key" not in same[0]


def test_submit_and_poll_job(client):
    key = make_key(client, name="happy")["key"]

    resp = client.post(
        "/v1/videos",
        headers=bearer(key),
        json={"prompt": "江南烟雨，行人撑伞踱步", "duration": 4},
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued"
    assert body["quota"]["daily_used"] == 1

    job = wait_job(client, key, body["job_id"])
    assert job["status"] == "succeeded"
    assert job["video_url"].endswith(".mp4")

    usage = client.get("/v1/usage", headers=bearer(key)).json()
    assert usage["usage"]["daily_jobs"] == 1
    assert usage["usage"]["month_seconds"] == 4
    assert usage["usage"]["active_jobs"] == 0


def test_missing_or_invalid_key(client):
    assert client.post("/v1/videos", json={"prompt": "x"}).status_code == 401
    assert client.post("/v1/videos", headers=bearer("vg_nope"), json={"prompt": "x"}).status_code == 401


def test_revoked_key_is_rejected(client):
    created = make_key(client, name="to-revoke")
    assert client.post("/v1/videos", headers=bearer(created["key"]), json={"prompt": "x"}).status_code == 202

    resp = client.post(f"/admin/keys/{created['id']}/revoke", headers=ADMIN)
    assert resp.status_code == 200
    assert client.get("/v1/usage", headers=bearer(created["key"])).status_code == 401


def test_duration_over_limit_rejected(client):
    key = make_key(client, name="maxdur", max_duration=10)["key"]
    resp = client.post("/v1/videos", headers=bearer(key), json={"prompt": "x", "duration": 11})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "duration_exceeds_limit"


def test_invalid_resolution_rejected(client):
    key = make_key(client, name="badres")["key"]
    resp = client.post("/v1/videos", headers=bearer(key), json={"prompt": "x", "resolution": "999p"})
    assert resp.status_code == 422


def test_daily_job_limit(client):
    key = make_key(client, name="daily", daily_limit=1, monthly_seconds=600)["key"]

    first = client.post("/v1/videos", headers=bearer(key), json={"prompt": "one", "duration": 5})
    assert first.status_code == 202
    wait_job(client, key, first.json()["job_id"])

    second = client.post("/v1/videos", headers=bearer(key), json={"prompt": "two", "duration": 5})
    assert second.status_code == 429
    detail = second.json()["detail"]
    assert detail["code"] == "daily_limit_exceeded"
    assert "Retry-After" in second.headers


def test_monthly_seconds_limit(client):
    key = make_key(client, name="monthly", daily_limit=50, monthly_seconds=10, max_duration=8)["key"]

    first = client.post("/v1/videos", headers=bearer(key), json={"prompt": "one", "duration": 6})
    assert first.status_code == 202
    wait_job(client, key, first.json()["job_id"])

    second = client.post("/v1/videos", headers=bearer(key), json={"prompt": "two", "duration": 6})
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "monthly_seconds_exceeded"


def test_concurrency_limit(client):
    key = make_key(client, name="conc", daily_limit=50, monthly_seconds=600, max_concurrent=1)["key"]

    first = client.post("/v1/videos", headers=bearer(key), json={"prompt": "one", "duration": 4})
    assert first.status_code == 202

    # The mock takes 0.8s; a second submit in that window must be rejected.
    second = client.post("/v1/videos", headers=bearer(key), json={"prompt": "two", "duration": 4})
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "concurrency_limit_exceeded"

    wait_job(client, key, first.json()["job_id"])
    third = client.post("/v1/videos", headers=bearer(key), json={"prompt": "three", "duration": 4})
    assert third.status_code == 202


def test_job_isolation_between_keys(client):
    key_a = make_key(client, name="a")["key"]
    key_b = make_key(client, name="b")["key"]

    created = client.post("/v1/videos", headers=bearer(key_a), json={"prompt": "a", "duration": 3})
    job_id = created.json()["job_id"]

    assert client.get(f"/v1/videos/{job_id}", headers=bearer(key_b)).status_code == 404
    listed = client.get("/v1/videos", headers=bearer(key_b)).json()
    assert all(j["job_id"] != job_id for j in listed)


def test_webhook_is_delivered(client):
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            received.append(json.loads(self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):  # silence test output
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        key = make_key(client, name="hook")["key"]
        resp = client.post(
            "/v1/videos",
            headers=bearer(key),
            json={
                "prompt": "webhook test",
                "duration": 3,
                "callback_url": f"http://127.0.0.1:{port}/hook",
            },
        )
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]

        assert wait_until(lambda: len(received) == 1), "webhook was not delivered"
        payload = received[0]
        assert payload["event"] == "video.succeeded"
        assert payload["job_id"] == job_id
        assert payload["status"] == "succeeded"

        assert wait_until(
            lambda: client.get(f"/v1/videos/{job_id}", headers=bearer(key)).json()["callback_status"] == "ok:200"
        )
    finally:
        server.shutdown()
        server.server_close()


def test_admin_endpoints_require_token(client):
    assert client.get("/admin/keys").status_code == 401
    assert client.post("/admin/keys", json={"name": "x"}).status_code == 401
    assert client.get("/admin/usage", headers={"X-Admin-Token": "wrong"}).status_code == 401
