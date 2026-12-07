"""Route-level tests for GET /report/api — the admin gate and its error paths.

The unit tests in test_report.py exercise aggregate()/_parse_range() directly;
these go through the Flask app so the auth gate (401/403), success (200), bad
range (400), and busy/single-flight (503) paths are all covered.
"""
import datetime
import json
import os
import shutil
import subprocess

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        shutil.which("htpasswd") is None,
        reason="htpasswd binary not found (install apache2-utils)",
    ),
]


def _ms(y, mo, d, h=12):
    return int(
        datetime.datetime(y, mo, d, h, 0, tzinfo=datetime.timezone.utc).timestamp()
        * 1000
    )


def _seed_reqlog():
    reqdir = os.environ["REQLOG_DIR"]
    os.makedirs(reqdir, exist_ok=True)
    row = {
        "started_at": _ms(2026, 12, 3),
        "client_ip": "10.1.1.20",
        "consumer": {"username": "proj-a"},
        "service": {"name": "svc-gemma-27b"},
        "response": {"status": 200, "size": 800},
        "request": {"size": 400},
        "tokens_total": 500,
        "tokens_prompt": 300,
        "tokens_completion": 200,
    }
    with open(os.path.join(reqdir, "requests.log"), "w", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


@pytest.fixture
def app(tmp_data_dir, monkeypatch):
    pw = os.environ["HTPASSWD_FILE"]
    subprocess.run(["htpasswd", "-bc", pw, "alice", "secret123"],
                   check=True, capture_output=True)
    subprocess.run(["htpasswd", "-b", pw, "bob", "secret123"],
                   check=True, capture_output=True)
    monkeypatch.setenv("SMTP_HOST", "mail.internal")
    monkeypatch.setenv("REQLOG_DIR", os.path.join(tmp_data_dir, "reqlog"))
    os.makedirs(os.path.join(tmp_data_dir, "reqlog"), exist_ok=True)
    with open(os.environ["USERS_FILE"], "w", encoding="utf-8") as f:
        json.dump({"version": 1, "users": {
            "alice": {"role": "admin", "email": "a@b.c",
                      "created_at": "n", "updated_at": "n"},
            "bob": {"role": "user", "email": "b@b.c",
                    "created_at": "n", "updated_at": "n"},
        }}, f)
    from app import create_app
    return create_app()


def _login(app, username, password="secret123"):
    c = app.test_client()
    c.post("/auth/login", json={"username": username, "password": password})
    return c


def test_api_admin_gets_200_with_rows(app):
    _seed_reqlog()
    c = _login(app, "alice")
    r = c.get("/report/api?from=2026-12-01&to=2026-12-10")
    assert r.status_code == 200
    data = r.get_json()
    assert "rows" in data and "meta" in data
    assert any(row["consumer"] == "proj-a" for row in data["rows"])


def test_api_anonymous_gets_401(app):
    c = app.test_client()  # no login
    r = c.get("/report/api?from=2026-12-01&to=2026-12-10")
    assert r.status_code == 401


def test_api_non_admin_gets_403(app):
    c = _login(app, "bob")  # role=user
    r = c.get("/report/api?from=2026-12-01&to=2026-12-10")
    assert r.status_code == 403


def test_api_inverted_range_gets_400(app):
    c = _login(app, "alice")
    r = c.get("/report/api?from=2026-12-10&to=2026-12-01")
    assert r.status_code == 400


def test_api_concurrent_scan_gets_503(app):
    import report
    c = _login(app, "alice")
    assert report._scan_lock.acquire(blocking=False)
    try:
        r = c.get("/report/api?from=2026-12-01&to=2026-12-10")
        assert r.status_code == 503
    finally:
        report._scan_lock.release()
