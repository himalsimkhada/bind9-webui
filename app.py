import hmac
import io
import logging
import os
import re
import threading
import time

from flask import Flask, Response, g, jsonify, request, send_file
import bind_manager as bm
import metrics

app = Flask(__name__)
log = logging.getLogger("bind9-webui")


def _env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# Who may call this API: the webui portal, which sends API_TOKEN as a bearer
# token on every request. There is no human login here; people log in to the
# portal, and the portal holds one token per backend. With no API_TOKEN the API
# refuses to serve anything (except probes) unless ALLOW_NO_AUTH=true.
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
ALLOW_NO_AUTH = _env_flag("ALLOW_NO_AUTH")
MIN_TOKEN_LENGTH = 32
VERSION = "2.1.0"  # the release workflow checks the git tag against this

# Upload limit (backups for restore). Larger requests get a 413.
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "32")) * 1024 * 1024


# ── API versioning ──────────────────────────────────────────────────────────
# The API is served at /api/v1/... (current version). The unversioned /api/...
# paths are an alias of v1, kept so existing scripts keep working; a future
# breaking change would become /api/v2 next to v1.
API_VERSION = 1


class _ApiVersionPrefix:
    """WSGI middleware: route /api/v1/... to the /api/... routes."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == "/api/v1" or path.startswith("/api/v1/"):
            environ["PATH_INFO"] = "/api" + path[len("/api/v1"):]
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _ApiVersionPrefix(app.wsgi_app)


@app.errorhandler(413)
def _too_large(_e):
    mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
    return jsonify({"ok": False, "error": f"Upload too large (limit {mb} MB, set MAX_UPLOAD_MB)"}), 413


def _token_problem():
    """Why the API cannot authenticate anyone, or None when it can."""
    if not API_TOKEN:
        return "API_TOKEN is not set"
    if len(API_TOKEN) < MIN_TOKEN_LENGTH:
        return f"API_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters"
    return None


def _auth_disabled():
    return ALLOW_NO_AUTH and not API_TOKEN


if _token_problem():
    if _auth_disabled():
        log.warning("Authentication is DISABLED (ALLOW_NO_AUTH=true). Anyone who can reach this API can control BIND.")
    else:
        log.error("%s: the API will reject requests. Generate one with "
                  "`openssl rand -hex 32` and add it to this service in the webui portal.", _token_problem())


def _bearer_ok():
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value:
        return False
    return hmac.compare_digest(value.encode(), API_TOKEN.encode())


def _ok(data=None, msg=None):
    r = {"ok": True}
    if data is not None:
        r["data"] = data
    if msg:
        r["message"] = msg
    return jsonify(r)


def _err(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


_ZONE_NAME_RE = re.compile(r"^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)*\.?$")


def _valid_zone_name(name):
    if len(name) > 253 or ".." in name:
        return False
    return bool(_ZONE_NAME_RE.match(name)) and "." in name.rstrip(".")


# Health/readiness and the API-info root live outside the auth gate.
OPEN_PATHS = ("/healthz", "/readyz", "/")


@app.before_request
def record_metrics():
    metrics.record_request_started()


@app.after_request
def record_status(response):
    metrics.record_request_finished(response.status_code)
    return response


# The portal names the user acting in X-Webui-User. It is informational (the
# token is the auth), but it puts who changed what into this service's log.
_READ_METHODS = ("GET", "HEAD", "OPTIONS")


@app.after_request
def log_changes(resp):
    if request.method in _READ_METHODS or request.url_rule is None or resp.status_code in (401, 503):
        return resp
    user = "".join(ch for ch in request.headers.get("X-Webui-User", "") if ch.isprintable())[:64]
    log.info("%s %s -> %s by %s", request.method, request.path, resp.status_code, user or "(no user)")
    return resp


@app.before_request
def protect_endpoints():
    # Let unmatched routes fall through to Flask's 404, not the auth gate.
    if request.url_rule is None:
        return None
    if request.path in OPEN_PATHS:
        return None
    problem = _token_problem()
    if problem:
        if _auth_disabled():
            return None
        return _err(f"Authentication is not configured: {problem} "
                    "(or set ALLOW_NO_AUTH=true to run without one)", code=503)
    if not _bearer_ok():
        resp, code = _err("Unauthorized: send the API token as 'Authorization: Bearer <token>'", code=401)
        resp.headers["WWW-Authenticate"] = "Bearer"
        return resp, code
    return None


# One change at a time: two saves editing the same file at once could lose
# one of them. Reads still run in parallel. Registered after the auth check,
# so unauthenticated requests never wait for (or hold) the lock.
_WRITE_LOCK = threading.Lock()
WRITE_LOCK_TIMEOUT = 60  # seconds a change waits for the one before it


@app.before_request
def serialize_writes():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if not _WRITE_LOCK.acquire(timeout=WRITE_LOCK_TIMEOUT):
        return _err("Another change is still running; try again shortly", 503)
    g.holds_write_lock = True
    return None


@app.teardown_request
def release_write_lock(_exc):
    if g.pop("holds_write_lock", False):
        _WRITE_LOCK.release()


@app.route("/")
def index():
    return jsonify({
        "service": "bind9-webui",
        "api_only": True,
        "auth_required": not _auth_disabled(),
        "hint": "This is the API backend. Manage BIND9 from the webui facade.",
    })


# ── Probes & metrics ─────────────────────────────────────────────────────

@app.route("/healthz")
def healthz():
    return Response("ok\n", mimetype="text/plain")


@app.route("/readyz")
def readyz():
    if metrics.ready():
        return Response("ok\n", mimetype="text/plain")
    return Response("not ready\n", mimetype="text/plain", status=503)


@app.route("/metrics")
def api_metrics():
    return Response(metrics.metrics_text(),
                    mimetype="text/plain; version=0.0.4; charset=utf-8")


# What this backend offers, for the portal's compatibility check. Add a
# capability when adding a feature the portal may need to detect.
CAPABILITIES = (
    "status",
    "control",
    "zones",
    "records",
    "map-hosts",
    "config-files",
    "logs",
    "dig",
    "backup",
)


@app.route("/api/info")
def api_info():
    """Service identity, versions and capabilities (behind the token, so a
    200 also tells the portal its token works)."""
    return _ok({
        "service": "bind9-webui",
        "type": "bind",
        "version": VERSION,
        "api_version": API_VERSION,
        "api_versions": [API_VERSION],
        "capabilities": list(CAPABILITIES),
    })


@app.route("/api/status")
def api_status():
    try:
        return _ok(bm.get_status())
    except Exception as e:
        return _err(e)


@app.route("/api/status/structured")
def api_status_structured():
    try:
        return _ok(bm.get_status_structured())
    except Exception as e:
        return _err(e)


@app.route("/api/zones")
def api_zones():
    return _ok(bm.get_zones())


@app.route("/api/zone/<name>")
def api_zone_detail(name):
    try:
        text = bm.get_zone_file(name)
        path = bm.get_zone_path(name)
        zones = bm.get_zones()
        zone = next((z for z in zones if z["name"] == name), None)
        source = zone["source"] if zone else "unknown"
        protected = zone.get("protected", False) if zone else False
        records, soa = bm.parse_zone_records(text)
        return _ok({"zone": name, "records": records, "soa": soa, "raw": text,
                    "path": path, "source": source, "protected": protected,
                    **bm.zone_edit_status(text, name)})
    except Exception as e:
        return _err(e)


@app.route("/api/zone/<name>/file", methods=["PUT"])
def api_zone_update_file(name):
    data = request.json or {}
    content = data.get("content", "")
    try:
        path = bm.write_zone_file(name, content)
        return _ok(msg=f"Zone file saved to {path}")
    except Exception as e:
        return _err(e)


@app.route("/api/zone/<name>/source", methods=["POST"])
def api_zone_move_source(name):
    data = request.json or {}
    target = data.get("target", "default")
    try:
        bm.move_zone_source(name, target)
        return _ok(msg=f"Zone {name} moved to {target} config")
    except Exception as e:
        return _err(e)


@app.route("/api/map-hosts", methods=["POST"])
def api_map_hosts():
    data = request.json or {}
    text = data.get("text", "")
    if not text:
        return _err("No host lines provided")
    try:
        return _ok(bm.map_hosts(text))
    except Exception as e:
        return _err(e)


# ── Zone CRUD ───────────────────────────────────────────────────────────────

@app.route("/api/zone", methods=["POST"])
def api_zone_create():
    data = request.json or {}
    name = data.get("name", "").strip()
    if not name:
        return _err("Zone name required")
    if not _valid_zone_name(name):
        return _err("Invalid zone name (letters, digits, dots, hyphens only)")
    body = data.get("body")
    if body is not None and body.strip():
        check = bm.validate_zone_body(name, body)
        if not check["valid"]:
            return _err(f"Zone file invalid:\n{(check['error'] or check['output']).strip()}")
    try:
        bm.add_zone(
            name,
            zone_type=data.get("type", "master"),
            records=data.get("records"),
            body=body,
            ttl=int(data.get("ttl", 3600) or 3600),
        )
        return _ok(msg=f"Zone {name} created")
    except Exception as e:
        return _err(e)


@app.route("/api/zone/preview", methods=["POST"])
def api_zone_preview():
    data = request.json or {}
    name = data.get("name", "").strip()
    if not name:
        return _err("Zone name required")
    if not _valid_zone_name(name):
        return _err("Invalid zone name (letters, digits, dots, hyphens only)")
    try:
        body = bm.build_zone_file(
            name,
            data.get("records", []),
            soa={"primary_ns": f"ns1.{name}.", "admin_email": f"admin.{name}"},
            ttl=int(data.get("ttl", 3600) or 3600),
        )
        return _ok(data={"body": body})
    except Exception as e:
        return _err(e)


@app.route("/api/zone/<name>", methods=["DELETE"])
def api_zone_delete(name):
    try:
        bm.remove_zone(name)
        return _ok(msg=f"Zone {name} removed")
    except Exception as e:
        return _err(e)


# ── Records ─────────────────────────────────────────────────────────────────

@app.route("/api/zone/<name>/records", methods=["PUT"])
def api_zone_update_records(name):
    data = request.json or {}
    records = data.get("records", [])
    try:
        bm.update_zone_records(name, records)
        return _ok(msg="Records updated")
    except Exception as e:
        return _err(e)


@app.route("/api/zone/<name>/record", methods=["POST"])
def api_record_add(name):
    data = request.json or {}
    required = ["name", "type", "value"]
    for f in required:
        if f not in data:
            return _err(f"Missing field: {f}")
    try:
        bm.add_record(name, data["name"], data["type"], data["value"],
                      ttl=data.get("ttl"))
        return _ok(msg="Record added")
    except Exception as e:
        return _err(e)


@app.route("/api/zone/<name>/record/<int:idx>", methods=["DELETE"])
def api_record_delete(name, idx):
    # Optional {"expect": {"name", "type", "value"}}: the record the client saw
    # at this index. The delete is refused if the zone changed since then.
    data = request.get_json(silent=True) or {}
    expect = data.get("expect") if isinstance(data, dict) else None
    try:
        bm.remove_record(name, idx, expect=expect if isinstance(expect, dict) else None)
        return _ok(msg="Record removed")
    except Exception as e:
        return _err(e)


# ── Configuration ───────────────────────────────────────────────────────────

CONF_FILES = {
    "named.conf": bm.NAMED_CONF,
    "named.conf.options": bm.NAMED_CONF_OPTIONS,
    "named.conf.local": bm.NAMED_CONF_LOCAL,
    "named.conf.default-zones": bm.NAMED_CONF_DEFAULT_ZONES,
}


@app.route("/api/config/files")
def api_config_files():
    return _ok(list(CONF_FILES.keys()))


@app.route("/api/config/file/<path:name>")
def api_config_get(name):
    path = CONF_FILES.get(name)
    if path is None:
        return _err("Unknown config file")
    return _ok(bm.read_conf_file(path))


@app.route("/api/config/file/<path:name>", methods=["PUT"])
def api_config_set(name):
    path = CONF_FILES.get(name)
    if path is None:
        return _err("Unknown config file")
    data = request.json or {}
    content = data.get("content", "")
    try:
        res = bm.write_conf_file(path, content)
        if not res["valid"]:
            # The config was already failing named-checkconf before this save.
            return _ok(res, msg=f"{name} saved, but named-checkconf still reports errors")
        return _ok(res, msg=f"{name} saved")
    except Exception as e:
        return _err(e)


@app.route("/api/config/check")
def api_config_check():
    return _ok(bm.check_config())


@app.route("/api/zone/<name>/check")
def api_zone_check(name):
    try:
        return _ok(bm.check_zone(name))
    except Exception as e:
        return _err(e)


# ── Logs ────────────────────────────────────────────────────────────────────

@app.route("/api/logs")
def api_logs():
    lines = request.args.get("lines", 100, type=int)
    query = request.args.get("query", "")
    return _ok(bm.get_logs(lines=lines, query=query))


# ── Backup / Restore ────────────────────────────────────────────────────────

@app.route("/api/backup")
def api_backup():
    try:
        data = bm.backup_data()
        ts = time.strftime("%Y-%m-%d_%H%M%S")
        return send_file(
            io.BytesIO(data),
            mimetype="application/gzip",
            as_attachment=True,
            download_name=f"bind9-backup-{ts}.tar.gz",
        )
    except Exception as e:
        return _err(e)


@app.route("/api/restore", methods=["POST"])
def api_restore():
    f = request.files.get("file")
    if not f:
        return _err("No backup file uploaded")
    try:
        res = bm.restore_backup(f.read())
        return _ok(res, msg="Backup restored")
    except Exception as e:
        return _err(e)


# ── Dig ─────────────────────────────────────────────────────────────────────

@app.route("/api/dig", methods=["POST"])
def api_dig():
    data = request.json or {}
    query = data.get("q", "").strip()
    rtype = (data.get("type") or "A").strip()
    server = data.get("server", "").strip() or None
    if not query:
        return _err("Query required (e.g. example.com or 8.8.8.8)")
    try:
        return _ok(bm.dig(query, rtype=rtype, server=server))
    except Exception as e:
        return _err(e)


# ── rndc Controls ───────────────────────────────────────────────────────────

@app.route("/api/control/reload", methods=["POST"])
def api_reload():
    try:
        return _ok(bm.reload_config())
    except Exception as e:
        return _err(e)


@app.route("/api/control/flush", methods=["POST"])
def api_flush():
    try:
        return _ok(bm.flush_cache())
    except Exception as e:
        return _err(e)


@app.route("/api/control/stats", methods=["POST"])
def api_stats():
    try:
        return _ok(bm.get_stats())
    except Exception as e:
        return _err(e)


@app.route("/api/control/querylog", methods=["POST"])
def api_querylog():
    data = request.json or {}
    try:
        return _ok(bm.query_log(data.get("enable", True)))
    except Exception as e:
        return _err(e)


# ── Production server ───────────────────────────────────────────────────────
# waitress: one process, several threads. One process on purpose: the write
# lock and the request metrics live in memory, and separate worker
# processes would each keep their own copy.

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        log.warning("Ignoring invalid %s=%r; using %s", name, os.environ.get(name), default)
        return default


def _server_options():
    """waitress settings, from the environment."""
    return {
        "host": os.environ.get("LISTEN_HOST", "0.0.0.0"),
        "port": _env_int("BIND9_WEBUI_PORT", 5000),
        "threads": max(1, _env_int("THREADS", 8)),
        # Refuse oversized bodies before buffering them all. The slack leaves
        # the exact limit to Flask, which answers with a JSON error.
        "max_request_body_size": app.config["MAX_CONTENT_LENGTH"] + 1024 * 1024,
        "ident": "",  # no "Server:" header
    }


def main():
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = _server_options()
    log.info("bind9-webui API listening on %s:%s (%s threads)", opts["host"], opts["port"], opts["threads"])
    serve(app, **opts)


if __name__ == "__main__":
    main()
