"""Tests for the Flask app: token auth and the API surfaces."""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as a  # noqa: E402

TOKEN = "t" * 64


@pytest.fixture()
def client():
    a.API_TOKEN = TOKEN
    a.ALLOW_NO_AUTH = False
    a.app.config["TESTING"] = True
    return a.app.test_client()


def _auth(client, token=TOKEN):
    """Send the bearer token on every later request from this client."""
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"


# ── Authentication ──────────────────────────────────────────────────────

def test_api_requires_auth(client):
    r = client.get("/api/zones")
    assert r.status_code == 401
    assert r.get_json()["error"].startswith("Unauthorized")
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_valid_token_is_accepted(client, monkeypatch):
    monkeypatch.setattr(a.bm, "get_zones", lambda: [])
    _auth(client)
    assert client.get("/api/zones").status_code == 200


@pytest.mark.parametrize("header", [
    "Bearer wrong-token",
    "Bearer ",
    "Basic dXNlcjpwYXNz",
    TOKEN,
    "Bearer " + TOKEN + "x",
    "Bearer pässwörd",
])
def test_bad_authorization_headers_are_rejected(client, header):
    assert client.get("/api/zones", headers={"Authorization": header}).status_code == 401


def test_info_requires_token(client):
    assert client.get("/api/v1/info").status_code == 401


def test_info_describes_the_backend(client):
    _auth(client)
    d = client.get("/api/v1/info").get_json()["data"]
    assert d["service"] == "bind9-webui"
    assert d["type"] == "bind"
    assert d["version"] == a.VERSION
    assert d["api_version"] == 1 and d["api_versions"] == [1]
    assert "zones" in d["capabilities"]


def test_v1_prefix_reaches_the_same_routes(client, monkeypatch):
    monkeypatch.setattr(a.bm, "get_zones", lambda *a_, **k: [])
    _auth(client)
    v1 = client.get("/api/v1/zones")
    legacy = client.get("/api/zones")
    assert v1.status_code == legacy.status_code == 200
    assert v1.get_json() == legacy.get_json()


def test_v1_prefix_keeps_the_token_gate(client):
    assert client.get("/api/v1/zones").status_code == 401


@pytest.mark.parametrize("path", ["/api/v1x/info", "/api/v2/info", "/v1/api/info"])
def test_only_the_exact_v1_prefix_is_rewritten(client, path):
    _auth(client)
    assert client.get(path).status_code == 404


def test_password_login_is_gone(client):
    _auth(client)
    assert client.post("/api/login", json={"password": "x"}).status_code == 404
    assert client.get("/api/session").status_code == 404
    assert client.post("/api/logout").status_code == 404


def test_auth_disabled_when_no_token_and_opted_out(client):
    a.API_TOKEN = ""
    a.ALLOW_NO_AUTH = True
    assert client.get("/").get_json()["auth_required"] is False
    r = client.get("/api/zones")
    assert r.status_code in (200, 400)  # bypasses the 401 gate entirely


# ── Backup ──────────────────────────────────────────────────────────────

def test_backup_requires_auth(client):
    r = client.get("/api/backup")
    assert r.status_code == 401


def test_backup_returns_gzip(client, monkeypatch):
    monkeypatch.setattr(a.bm, "backup_data", lambda: b"\x1f\x8b-fake-bytes")
    _auth(client)
    r = client.get("/api/backup")
    assert r.status_code == 200
    assert r.mimetype == "application/gzip"
    assert r.data == b"\x1f\x8b-fake-bytes"


def test_restore_calls_backend(client, monkeypatch):
    _auth(client)
    calls = {}

    def fake_restore(data, **kwargs):
        calls["data"] = data
        return {"config_files": 4, "zone_files": 10}

    monkeypatch.setattr(a.bm, "restore_backup", fake_restore)
    r = client.post("/api/restore", data={"file": (io.BytesIO(b"PK-data"), "backup.tar.gz")},
                    content_type="multipart/form-data")
    assert r.status_code == 200
    assert calls["data"] == b"PK-data"


def test_restore_too_large_is_json_413(client, monkeypatch):
    _auth(client)
    monkeypatch.setitem(a.app.config, "MAX_CONTENT_LENGTH", 1024)
    r = client.post("/api/restore", data={"file": (io.BytesIO(b"x" * 4096), "backup.tar.gz")},
                    content_type="multipart/form-data")
    assert r.status_code == 413
    assert r.get_json()["ok"] is False


def test_restore_missing_file(client):
    _auth(client)
    r = client.post("/api/restore", data={}, content_type="multipart/form-data")
    assert r.status_code == 400


# ── Dig ────────────────────────────────────────────────────────────────

def test_dig_calls_backend(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a.bm, "dig", lambda q, rtype="A", server=None: {
        "query": q, "type": rtype, "server": server or "host", "output": "answer", "rc": 0})
    r = client.post("/api/dig", json={"q": "example.com", "type": "MX"})
    assert r.status_code == 200
    body = r.get_json()["data"]
    assert body["query"] == "example.com"
    assert body["type"] == "MX"


def test_dig_requires_query(client):
    _auth(client)
    r = client.post("/api/dig", json={})
    assert r.status_code == 400


# ── Zone create / preview wizard ───────────────────────────────────────

def test_zone_preview_returns_body(client):
    _auth(client)
    r = client.post("/api/zone/preview", json={
        "name": "example.com",
        "ttl": 3600,
        "records": [{"name": "www", "type": "A", "value": "10.0.0.1"}],
    })
    assert r.status_code == 200
    body = r.get_json()["data"]["body"]
    assert "$ORIGIN example.com." in body
    assert "$TTL 3600" in body
    assert "www\tIN\tA\t10.0.0.1" in body


def test_zone_create_rejects_invalid_name(client):
    _auth(client)
    r = client.post("/api/zone", json={"name": "bad name!",
                                       "ttl": 3600,
                                       "records": []})
    assert r.status_code == 400
    assert "Invalid zone name" in r.get_json()["error"]


def test_zone_create_raw_valid_body(client, monkeypatch):
    _auth(client)
    calls = {}
    monkeypatch.setattr(a.bm, "validate_zone_body",
                        lambda name, body: {"valid": True, "output": "OK", "error": ""})

    def fake_add(name, **kw):
        calls.update({"name": name, **kw})

    monkeypatch.setattr(a.bm, "add_zone", fake_add)
    r = client.post("/api/zone", json={"name": "raw.example.com", "body": "$TTL 3600\n"})
    assert r.status_code == 200
    assert calls["name"] == "raw.example.com"
    assert calls["body"] == "$TTL 3600\n"
    assert calls["zone_type"] == "master"


def test_zone_create_raw_invalid_body(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a.bm, "validate_zone_body",
                        lambda name, body: {"valid": False, "output": "", "error": "bad zone file"})

    def fake_add(name, **kw):
        raise AssertionError("add_zone must not be called for an invalid body")

    monkeypatch.setattr(a.bm, "add_zone", fake_add)
    r = client.post("/api/zone", json={"name": "raw.example.com", "body": "garbage"})
    assert r.status_code == 400
    assert "Zone file invalid" in r.get_json()["error"]


# ── API-only backend surface ─────────────────────────────────────────────

def test_root_is_api_info(client):
    r = client.get("/")
    assert r.status_code == 200
    body = r.get_json()
    assert body["service"] == "bind9-webui"
    assert body["api_only"] is True


def test_no_html_pages(client):
    # The UI was moved to the webui facade; the backend serves no HTML.
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 404


def test_healthz_open(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.data == b"ok\n"


def test_readyz_open(client):
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.data == b"ok\n"


def test_metrics_requires_auth(client):
    r = client.get("/metrics")
    assert r.status_code == 401


def test_metrics_with_token(client):
    _auth(client)
    r = client.get("/metrics")
    assert r.status_code == 200
    assert b"process_resident_memory_bytes" in r.data
    assert b"http_requests_total" in r.data


def test_metrics_open_when_auth_off(client):
    a.API_TOKEN = ""
    a.ALLOW_NO_AUTH = True
    r = client.get("/metrics")
    assert r.status_code == 200

# ── Hardening: missing or weak token ──────────────────────────────────────

def test_no_token_rejects_api_by_default(client):
    a.API_TOKEN = ""
    r = client.get("/api/zones")
    assert r.status_code == 503
    assert "API_TOKEN is not set" in r.get_json()["error"]
    assert client.get("/healthz").status_code == 200


def test_short_token_is_refused(client):
    a.API_TOKEN = "short"
    _auth(client, "short")
    r = client.get("/api/zones")
    assert r.status_code == 503
    assert "shorter than" in r.get_json()["error"]


def test_short_token_is_refused_even_with_opt_out(client):
    a.API_TOKEN = "short"
    a.ALLOW_NO_AUTH = True
    assert client.get("/api/zones").status_code == 503


def test_record_delete_passes_expect_to_backend(client, monkeypatch):
    _auth(client)
    seen = {}
    monkeypatch.setattr(a.bm, "remove_record",
                        lambda zone, idx, expect=None: seen.update(zone=zone, idx=idx, expect=expect))
    r = client.delete("/api/zone/example.com/record/3",
                      json={"expect": {"name": "www", "type": "A", "value": "1.2.3.4"}})
    assert r.status_code == 200
    assert seen == {"zone": "example.com", "idx": 3,
                    "expect": {"name": "www", "type": "A", "value": "1.2.3.4"}}
    r = client.delete("/api/zone/example.com/record/1")  # old clients: no body
    assert r.status_code == 200 and seen["expect"] is None


# ── Production server (waitress) ──────────────────────────────────────────

def test_server_options_defaults(monkeypatch):
    for var in ("LISTEN_HOST", "THREADS", "BIND9_WEBUI_PORT"):
        monkeypatch.delenv(var, raising=False)
    opts = a._server_options()
    assert opts["host"] == "0.0.0.0"
    assert opts["port"] == 5000
    assert opts["threads"] == 8
    assert opts["ident"] == ""
    # Flask enforces the exact limit; waitress only stops far bigger bodies.
    assert opts["max_request_body_size"] > a.app.config["MAX_CONTENT_LENGTH"]


def test_server_options_from_env(monkeypatch):
    monkeypatch.setenv("LISTEN_HOST", "127.0.0.1")
    monkeypatch.setenv("THREADS", "3")
    monkeypatch.setenv("BIND9_WEBUI_PORT", "9999")
    opts = a._server_options()
    assert (opts["host"], opts["port"], opts["threads"]) == ("127.0.0.1", 9999, 3)


def test_server_options_ignore_bad_numbers(monkeypatch):
    monkeypatch.setenv("THREADS", "lots")
    monkeypatch.setenv("BIND9_WEBUI_PORT", "")
    opts = a._server_options()
    assert opts["threads"] == 8 and opts["port"] == 5000
    monkeypatch.setenv("THREADS", "0")
    assert a._server_options()["threads"] == 1


def test_main_runs_waitress(monkeypatch):
    import waitress
    seen = {}
    monkeypatch.setattr(waitress, "serve", lambda app, **kw: seen.update(app=app, **kw))
    a.main()
    assert seen["app"] is a.app
    assert seen["threads"] >= 1


# ── Write lock: one change at a time ──────────────────────────────────────

def test_write_waits_for_the_lock_and_gives_up(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a, "WRITE_LOCK_TIMEOUT", 0.05)
    assert a._WRITE_LOCK.acquire(blocking=False)
    try:
        r = client.post("/api/control/flush")
        assert r.status_code == 503
        assert "Another change" in r.get_json()["error"]
        assert client.get("/healthz").status_code == 200   # reads don't wait
    finally:
        a._WRITE_LOCK.release()


def test_write_lock_released_after_each_request(client):
    _auth(client)
    client.post("/api/control/flush")
    assert a._WRITE_LOCK.acquire(blocking=False)
    a._WRITE_LOCK.release()


def test_write_lock_released_after_an_error(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a.app, "testing", False)  # turn the exception into a 500
    def boom(*a_, **k):
        raise ValueError("boom")
    monkeypatch.setattr(a.bm, "flush_cache", boom)
    r = client.post("/api/control/flush")
    assert r.status_code >= 400  # failed, whether caught by the route or not
    assert a._WRITE_LOCK.acquire(blocking=False)
    a._WRITE_LOCK.release()


def test_unauthenticated_writes_never_take_the_lock(client, monkeypatch):
    monkeypatch.setattr(a, "WRITE_LOCK_TIMEOUT", 0.05)
    assert a._WRITE_LOCK.acquire(blocking=False)
    try:
        assert client.post("/api/control/flush").status_code == 401
    finally:
        a._WRITE_LOCK.release()


# ── Change log ──────────────────────────────────────────────────────────

def test_changes_are_logged_with_the_portal_user(client, caplog):
    _auth(client)
    caplog.set_level("INFO", logger="bind9-webui")
    client.post("/api/zone", json={}, headers={"X-Webui-User": "olivia"})
    client.get("/api/zones", headers={"X-Webui-User": "olivia"})
    lines = [r.getMessage() for r in caplog.records if r.name == "bind9-webui" and "by " in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("POST /api/zone -> ") and lines[0].endswith(" by olivia")


def test_refused_requests_are_not_logged_as_changes(client, caplog):
    caplog.set_level("INFO", logger="bind9-webui")
    client.post("/api/zone", json={}, headers={"X-Webui-User": "mallory"})
    assert not [r for r in caplog.records if "mallory" in r.getMessage()]
