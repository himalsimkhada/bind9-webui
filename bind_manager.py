import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

BIND_CONF_DIR = os.environ.get("BIND_CONF_DIR", "/etc/bind")
NAMED_CONF = f"{BIND_CONF_DIR}/named.conf"
NAMED_CONF_OPTIONS = f"{BIND_CONF_DIR}/named.conf.options"
NAMED_CONF_LOCAL = f"{BIND_CONF_DIR}/named.conf.local"
NAMED_CONF_DEFAULT_ZONES = f"{BIND_CONF_DIR}/named.conf.default-zones"
ZONE_CACHE_DIR = "/var/cache/bind"
# Where zone data files (db.<zone>) are written. Defaults to BIND_CONF_DIR for
# bare-metal; override to a shared writable volume in Docker (ZONE_DIR).
ZONE_DIR = os.environ.get("ZONE_DIR", BIND_CONF_DIR)
# Ensure the zone-data directory exists (fresh shared volumes start without it).
os.makedirs(ZONE_DIR, exist_ok=True)
RNDCTIMEOUT = 5

_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def _sudo():
    """Prefix for privileged commands. Root (Docker) needs no sudo, bare-metal user does."""
    return [] if _IS_ROOT else ["sudo", "-n"]


# Commands never go through a shell: every call passes an argument list, so
# zone names, paths and dig queries can't inject shell syntax.

# A DNS name as BIND and the API accept it. Also rejects a leading "-", so a
# name can never be read as a command-line option.
_ZONE_NAME_RE = re.compile(r"^[A-Za-z0-9_]([A-Za-z0-9_-]*)(\.[A-Za-z0-9_-]+)*\.?$")


def valid_zone_name(name):
    """True for a syntactically valid zone name (letters, digits, -, _ and dots)."""
    if not isinstance(name, str) or not name or len(name) > 253 or ".." in name:
        return False
    if name in (".",):
        return True
    return bool(_ZONE_NAME_RE.match(name))


def _require_zone_name(name):
    if not valid_zone_name(name):
        raise RuntimeError(f"Invalid zone name: {name!r}")
    return name


def _allowed_roots():
    # /var/lib/bind (Debian dynamic zones) and /var/named (RHEL) are the
    # distros' standard zone-data directories.
    roots = {BIND_CONF_DIR, ZONE_DIR, ZONE_CACHE_DIR, "/var/lib/bind", "/var/named"}
    return [os.path.realpath(r) for r in roots if r]


def _safe_path(path):
    """Resolve a path and refuse it unless it lies inside a BIND directory.

    Zone file paths come from named.conf.local, which API users can edit, so
    they must not be able to point reads, writes or deletes anywhere else.
    """
    real = os.path.realpath(str(path))
    for root in _allowed_roots():
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return real
    raise RuntimeError(f"Refusing to touch {path}: outside the BIND directories")


def _rndc_cmd(*args):
    """Build an rndc argv, connecting over TCP when RNDC_HOST is set."""
    cmd = _sudo() + ["rndc"]
    host = os.environ.get("RNDC_HOST", "").strip()
    port = os.environ.get("RNDC_PORT", "953").strip()
    key = os.environ.get("RNDC_KEY", f"{BIND_CONF_DIR}/rndc.key")
    if host:
        cmd += ["-s", host, "-p", port]
    cmd += ["-k", key]
    return cmd + list(args)


def _run(cmd, check=False):
    if isinstance(cmd, str):
        raise TypeError("_run takes an argument list, not a shell string")
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=RNDCTIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Command timed out")
    except FileNotFoundError:
        raise RuntimeError(f"Command not found: {cmd[0]}")
    if check and r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"Command failed: {cmd[0]}")
    return r.stdout.strip(), r.stderr.strip(), r.returncode


def rndc(*args):
    out, err, rc = _run(_rndc_cmd(*args))
    if rc != 0:
        raise RuntimeError(err or f"rndc {' '.join(args)} failed")
    return out


def _read_file(path):
    try:
        return Path(path).read_text()
    except FileNotFoundError:
        return ""
    except PermissionError:
        out, _, _ = _run(_sudo() + ["cat", "--", str(path)])
        return out


def _write_file(path, content):
    path = str(path)
    if _IS_ROOT:
        # Same semantics as the old `cp`: overwrite in place (keeps the file's
        # owner) and make it world-readable.
        Path(path).write_text(content)
        os.chmod(path, 0o644)
        return
    fd, tmp = tempfile.mkstemp(prefix="bindui-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        _run(_sudo() + ["cp", "--", tmp, path], check=True)
        _run(_sudo() + ["chmod", "644", "--", path])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _remove_file(path):
    path = _safe_path(path)
    if _IS_ROOT:
        os.remove(path)
    else:
        _run(_sudo() + ["rm", "-f", "--", path], check=True)


_OWNER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(:[A-Za-z0-9_][A-Za-z0-9_.-]*)?$")


def _chown_zone(path):
    """Make a zone file writable by the BIND runtime user (Docker)."""
    owner = os.environ.get("ZONE_OWNER", "").strip()
    if owner:
        if not _OWNER_RE.match(owner):
            raise RuntimeError("ZONE_OWNER must look like user or user:group")
        _run(_sudo() + ["chown", owner, "--", str(path)])


# ── Config File Read/Write ──────────────────────────────────────────────────

def read_conf_file(path):
    return _read_file(path)


def write_conf_file(path, content):
    _write_file(path, content)


# ── Config Parsing ──────────────────────────────────────────────────────────

def _strip_comments(text):
    text = re.sub(r'//.*', '', text)
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    return text


def _find_block(text, keyword):
    pattern = re.compile(
        rf'{keyword}\s*(?:\"([^\"]*)\"\s*)?{{(.*?)}}',
        re.DOTALL
    )
    results = []
    for m in pattern.finditer(text):
        name = m.group(1) or ""
        body = m.group(2).strip()
        results.append((name, body))
    return results


def get_zones():
    zones = []
    raw_local = _strip_comments(_read_file(NAMED_CONF_LOCAL))
    raw_defaults = _strip_comments(_read_file(NAMED_CONF_DEFAULT_ZONES))

    protected_defaults = {"localhost", "127.in-addr.arpa", "0.in-addr.arpa",
                          "255.in-addr.arpa", "."}

    for source, text in [("local", raw_local), ("default", raw_defaults)]:
        for name, body in _find_block(text, "zone"):
            ftype = re.search(r'type\s+(\w+)', body)
            ffile = re.search(r'file\s+"([^"]+)"', body)
            zname = name.strip('"')
            zones.append({
                "name": zname,
                "type": ftype.group(1) if ftype else "unknown",
                "file": ffile.group(1) if ffile else "",
                "source": source,
                "protected": source == "default" and zname in protected_defaults,
            })
    return zones


def _resolve_zone_path(zone_file):
    """Find a zone's data file. Raises if it points outside the BIND directories."""
    if not zone_file:
        raise RuntimeError("Zone has no file")
    if os.path.isabs(zone_file):
        return _safe_path(zone_file)
    for base in (BIND_CONF_DIR, ZONE_DIR, ZONE_CACHE_DIR):
        path = f"{base}/{zone_file}"
        if os.path.exists(path):
            return _safe_path(path)
    return _safe_path(f"{ZONE_DIR}/{zone_file}")


def _zone_path_or_none(zone_file):
    try:
        return _resolve_zone_path(zone_file)
    except RuntimeError:
        return None


def get_zone_file(zone_name):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")
    return _read_file(_resolve_zone_path(zone['file']))


def get_zone_path(zone_name):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")
    return _resolve_zone_path(zone['file'])


def write_zone_file(zone_name, content):
    content = content + "\n" if not content.endswith("\n") else content
    path = get_zone_path(zone_name)
    _write_file(path, content)
    _chown_zone(path)
    rndc("reload")
    return path


def parse_zone_records(zone_text):
    records = []
    ttl_match = re.search(r'\$TTL\s+(\d+)', zone_text)
    default_ttl = int(ttl_match.group(1)) if ttl_match else 3600

    soa_match = re.search(
        r'@\s+IN\s+SOA\s+(\S+)\s+(\S+)\s*\((.*?)\)',
        zone_text, re.DOTALL
    )
    soa = None
    if soa_match:
        soa = {
            "primary_ns": soa_match.group(1),
            "admin_email": soa_match.group(2).replace(".", "@", 1) if "@" not in soa_match.group(2) else soa_match.group(2),
            "raw": soa_match.group(0),
        }

    for line in zone_text.splitlines():
        line = line.strip()
        if not line or line.startswith("$") or line.startswith(";") or line.startswith("(") or line.startswith(")"):
            continue
        if "SOA" in line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        if parts[0] in ("$TTL", "$ORIGIN"):
            continue
        name = parts[0]
        idx = 1
        ttl = default_ttl
        if parts[idx].isdigit():
            ttl = int(parts[idx])
            idx += 1
        if idx >= len(parts) or parts[idx] != "IN":
            continue
        idx += 1
        if idx >= len(parts):
            continue
        rtype = parts[idx]
        value = " ".join(parts[idx + 1:])
        records.append({
            "name": name,
            "ttl": ttl,
            "type": rtype,
            "value": value,
            "raw": line,
        })
    return records, soa


def build_zone_file(zone_name, records, soa=None, ttl=3600, origin=None):
    lines = []
    origin = origin or zone_name
    lines.append(f"$TTL {ttl}")
    lines.append(f"$ORIGIN {origin}.")
    lines.append("")

    if soa:
        lines.append(f"@ IN SOA {soa['primary_ns']} {soa['admin_email'].replace('@', '.')} (")
        lines.append("    2024010101  ; serial")
        lines.append("    3600        ; refresh")
        lines.append("    900         ; retry")
        lines.append("    604800      ; expire")
        lines.append("    86400       ; minimum")
        lines.append(")")
        lines.append("")

    for r in records:
        name = r.get("name", "@")
        rtype = r.get("type", "A")
        value = r.get("value", "")
        lines.append(f"{name}\tIN\t{rtype}\t{value}")

    lines.append("")
    return "\n".join(lines)


# ── Zone Management ─────────────────────────────────────────────────────────

_ZONE_TYPES = {"master", "primary", "slave", "secondary", "forward", "stub", "hint"}


def add_zone(zone_name, zone_type="master", records=None, body=None, ttl=3600):
    _require_zone_name(zone_name)
    if zone_type not in _ZONE_TYPES:
        raise RuntimeError(f"Invalid zone type: {zone_type!r}")
    zones = get_zones()
    if any(z["name"] == zone_name for z in zones):
        raise RuntimeError(f"Zone {zone_name} already exists")

    zone_file = f"db.{zone_name.rstrip('.')}"
    zone_path = _safe_path(f"{ZONE_DIR}/{zone_file}")

    if body is not None and body.strip():
        content = body
    else:
        if records is None:
            records = [
                {"name": "@", "type": "NS", "value": f"ns1.{zone_name}.", "ttl": 3600},
                {"name": "ns1", "type": "A", "value": "127.0.0.1", "ttl": 3600},
            ]

        default_soa = {
            "primary_ns": f"ns1.{zone_name}.",
            "admin_email": f"admin.{zone_name}",
        }
        content = build_zone_file(zone_name, records, soa=default_soa, ttl=ttl)
    _write_file(zone_path, content)
    _chown_zone(zone_path)

    zone_block = f'zone "{zone_name}" {{\n    type {zone_type};\n    file "{zone_path}";\n}};\n\n'

    existing = _read_file(NAMED_CONF_LOCAL)
    _write_file(NAMED_CONF_LOCAL, existing + zone_block)

    rndc("reload")
    return True


def validate_zone_body(zone_name, body):
    """Run named-checkzone against a temp copy of the body (origin = zone_name)."""
    fd, tmp = tempfile.mkstemp(prefix="bindui-wz-", suffix=".zone")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
        _require_zone_name(zone_name)
        out, err, rc = _run(_sudo() + ["named-checkzone", zone_name, tmp])
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return {"valid": rc == 0, "output": out, "error": err}


def remove_zone(zone_name):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")
    if zone.get("protected"):
        raise RuntimeError(f"'{zone_name}' is a protected system zone and cannot be deleted")

    conf = _read_file(NAMED_CONF_LOCAL)
    pattern = re.compile(
        rf'zone\s+"{re.escape(zone_name)}"\s*\{{.*?\}};\s*',
        re.DOTALL
    )
    new_conf = pattern.sub("", conf)
    _write_file(NAMED_CONF_LOCAL, new_conf)

    defaults_conf = _read_file(NAMED_CONF_DEFAULT_ZONES)
    new_defaults_conf = pattern.sub("", defaults_conf)
    if new_defaults_conf != defaults_conf:
        _write_file(NAMED_CONF_DEFAULT_ZONES, new_defaults_conf)

    if zone["file"]:
        # Only delete files inside the BIND directories; anything else is left alone.
        fpath = _zone_path_or_none(zone['file'])
        if fpath and os.path.isfile(fpath):
            _remove_file(fpath)

    rndc("reload")
    return True


def move_zone_source(zone_name, target):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")

    if target not in ("default", "local"):
        raise RuntimeError("Target must be 'default' or 'local'")

    if zone["source"] == target:
        raise RuntimeError(f"Zone {zone_name} is already in {target} config")

    pattern = re.compile(
        rf'zone\s+"{re.escape(zone_name)}"\s*\{{.*?\}};\s*',
        re.DOTALL
    )

    from_conf = NAMED_CONF_LOCAL if zone["source"] == "local" else NAMED_CONF_DEFAULT_ZONES
    to_conf = NAMED_CONF_LOCAL if target == "local" else NAMED_CONF_DEFAULT_ZONES

    block_match = re.search(
        rf'zone\s+"{re.escape(zone_name)}"\s*\{{.*?\}};\s*',
        _read_file(from_conf), re.DOTALL
    )
    if not block_match:
        raise RuntimeError(f"Could not find zone block for {zone_name}")

    block = block_match.group(0)

    src = _read_file(from_conf)
    new_src = pattern.sub("", src)
    _write_file(from_conf, new_src)

    dst = _read_file(to_conf)
    _write_file(to_conf, dst.rstrip() + "\n\n" + block)

    rndc("reload")
    return True


def update_zone_records(zone_name, records):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")

    soa = {
        "primary_ns": f"ns1.{zone_name}.",
        "admin_email": f"admin.{zone_name}",
    }

    existing_text = get_zone_file(zone_name)
    existing_records, existing_soa = parse_zone_records(existing_text)
    if existing_soa:
        soa = existing_soa

    content = build_zone_file(zone_name, records, soa=soa)

    zone_path = _resolve_zone_path(zone['file'])
    _write_file(zone_path, content)
    _chown_zone(zone_path)

    rndc("reload")
    return True


def add_record(zone_name, name, rtype, value, ttl=3600):
    existing_text = get_zone_file(zone_name)
    records, soa = parse_zone_records(existing_text)

    records.append({
        "name": name,
        "ttl": ttl,
        "type": rtype,
        "value": value,
    })

    return update_zone_records(zone_name, records)


def remove_record(zone_name, record_index):
    existing_text = get_zone_file(zone_name)
    records, soa = parse_zone_records(existing_text)

    if record_index < 0 or record_index >= len(records):
        raise RuntimeError("Invalid record index")

    records.pop(record_index)
    return update_zone_records(zone_name, records)


# ── Bulk Host Mapping ────────────────────────────────────────────────────────

def _find_zone_for_host(host, zone_names):
    host = host.rstrip(".").lower()
    labels = host.split(".")
    for i in range(len(labels)):
        zone = ".".join(labels[i:])
        if zone in zone_names:
            name = ".".join(labels[:i]) if i > 0 else "@"
            return zone, name
    return None, None


def map_hosts(text):
    zones = get_zones()
    zone_names = set(z["name"] for z in zones)
    results = []

    created_hosts = set()
    missing_zones = {}
    duplicate_skips = 0
    bad_lines = 0
    created_count = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        parts = line.split()
        if len(parts) < 2:
            bad_lines += 1
            results.append({"type": "SKIP", "line": line, "message": "no IP + host"})
            continue
        ip = parts[0]
        hosts = parts[1:]

        if not re.match(r'^\d{1,3}(\.\d{1,3}){3}$', ip) and not re.match(r'^[0-9a-fA-F:]+$', ip):
            bad_lines += 1
            results.append({"type": "SKIP", "line": line, "message": f"unrecognized IP: {ip}"})
            continue

        for host in hosts:
            zone, name = _find_zone_for_host(host, zone_names)
            if not zone:
                missing_zones.setdefault(host, []).append(host)
                results.append({"type": "NO_ZONE", "host": host, "ip": ip,
                                "message": f"no matching zone found for '{host}'"})
                continue

            key = (ip, host)
            if key in created_hosts:
                duplicate_skips += 1
                results.append({"type": "DUP", "zone": zone, "host": host, "ip": ip,
                                "message": "already added"})
                continue
            created_hosts.add(key)

            try:
                add_record(zone, name, "A", ip)
                created_count += 1
                results.append({"type": "ADD", "zone": zone, "host": host, "name": name, "ip": ip,
                                "message": f"A record {host} -> {ip} (zone {zone}, name {name})"})
            except Exception as e:
                results.append({"type": "ERROR", "zone": zone, "host": host, "ip": ip,
                                "message": str(e)})

    return {
        "results": results,
        "summary": {
            "created": created_count,
            "duplicates_skipped": duplicate_skips,
            "missing_zones": len(missing_zones),
            "bad_lines": bad_lines,
            "missing_zone_names": sorted(missing_zones.keys()),
        },
    }


# ── rndc Controls ───────────────────────────────────────────────────────────

def reload_config():
    return rndc("reload")


def reload_zone(zone_name):
    return rndc("reload", _require_zone_name(zone_name))


def flush_cache():
    return rndc("flush")


def get_stats():
    _run(_rndc_cmd("stats"))
    stats_file = "/var/cache/bind/named.stats"
    content = _read_file(stats_file)
    return content


def get_status():
    return rndc("status")


def get_status_structured():
    raw = get_status()
    info = {}
    mapping = {
        "version": "version",
        "running on": "host",
        "boot time": "boot_time",
        "last configured": "last_configured",
        "configuration file": "config_file",
        "CPUs found": "cpus",
        "worker threads": "workers",
        "number of zones": "zones",
        "debug level": "debug_level",
        "xfers running": "xfers_running",
        "xfers deferred": "xfers_deferred",
        "soa queries in progress": "soa_queries",
        "query logging is": "query_logging",
        "recursive clients": "recursive_clients",
        "tcp clients": "tcp_clients",
        "TCP high-water": "tcp_highwater",
        "server is up and running": "running",
    }
    for line in raw.splitlines():
        line = line.strip()
        for key, field in mapping.items():
            if line.lower().startswith(key):
                value = line[len(key):].strip(": ")
                if field == "running":
                    value = True
                info[field] = value
    return info


def query_log(status=True):
    return rndc("querylog", "on" if status else "off")


# ── Logs ────────────────────────────────────────────────────────────────────

def get_logs(lines=100, query=""):
    out = ""
    log_file = os.environ.get("LOG_FILE", "").strip()
    try:
        lines = max(1, min(int(lines), 10000))
    except (TypeError, ValueError):
        lines = 100
    n = str(lines)
    candidates = []
    if log_file:
        candidates.append(("LOG_FILE", ["tail", "-n", n, "--", log_file], None))
    else:
        candidates = [
            ("journalctl", _sudo() + ["journalctl", "-u", "named", "--no-pager", "-n", n], None),
            ("syslog", _sudo() + ["tail", "-n", n, "--", "/var/log/syslog"], "named"),
            ("bind lib log", ["tail", "-n", n, "--", "/var/lib/bind/named.log"], None),
            ("bind var log", ["tail", "-n", n, "--", "/var/log/bind/named.log"], None),
        ]

    last_err = ""
    for name, cmd, grep in candidates:
        try:
            o, e, _ = _run(cmd)
        except RuntimeError as exc:
            o, e = "", str(exc)
        if o and grep:
            o = "\n".join(ln for ln in o.splitlines() if grep in ln.lower())
        if o:
            out = o
            break
        if e:
            last_err = name

    if query:
        filtered = [ln for ln in out.splitlines() if query.lower() in ln.lower()]
        out = "\n".join(filtered)
    if not out:
        if log_file:
            out = f"No logs from {log_file} ({last_err or 'file missing/empty'}). Set LOG_FILE to an existing BIND log file (see .env.example)."
        elif last_err != "journalctl":
            out = "No named logs found."
        else:
            out = "No logs found (journalctl unavailable in this container; set LOG_FILE to a mounted BIND log file)."
    return out


# ── Validation ──────────────────────────────────────────────────────────────

def check_config():
    out, err, rc = _run(_sudo() + ["named-checkconf", NAMED_CONF])
    return {"valid": rc == 0, "error": err or out}


def check_zone(zone_name):
    zones = get_zones()
    zone = next((z for z in zones if z["name"] == zone_name), None)
    if not zone:
        raise RuntimeError(f"Zone {zone_name} not found")

    _require_zone_name(zone_name)
    zone_path = _resolve_zone_path(zone['file'])
    out, err, rc = _run(_sudo() + ["named-checkzone", zone_name, zone_path])
    return {"valid": rc == 0, "output": out, "error": err}


# ── Backup / Restore ────────────────────────────────────────────────────────
# The backup is an in-memory gzipped tarball containing the four BIND config
# files, every referenced zone data file, and the rndc key.

BACKUP_MEMBERS = {
    "named.conf": NAMED_CONF,
    "named.conf.options": NAMED_CONF_OPTIONS,
    "named.conf.local": NAMED_CONF_LOCAL,
    "named.conf.default-zones": NAMED_CONF_DEFAULT_ZONES,
}


def backup_data():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, path in BACKUP_MEMBERS.items():
            content = _read_file(path)
            if not content:
                continue
            info = tarfile.TarInfo(name=f"bind-config/{name}")
            data = content.encode()
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        seen = set()
        for zone in get_zones():
            fpath = _zone_path_or_none(zone['file'])
            if not fpath or not os.path.exists(fpath) or fpath in seen:
                continue
            seen.add(fpath)
            info = tarfile.TarInfo(name=f"zones/{os.path.basename(fpath)}")
            raw = Path(fpath).read_bytes()
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))

        key_path = os.environ.get("RNDC_KEY", f"{BIND_CONF_DIR}/rndc.key")
        if os.path.exists(key_path):
            info = tarfile.TarInfo(name="keys/rndc.key")
            raw = Path(key_path).read_bytes()
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


_SAFE_BASENAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def _restore_zone_path(basename):
    """Match a backed-up zone file to the path an existing zone uses, else BIND_CONF_DIR."""
    if not _SAFE_BASENAME_RE.match(basename):
        raise RuntimeError(f"Backup contains an unsafe zone file name: {basename!r}")
    for zone in get_zones():
        fpath = _zone_path_or_none(zone['file'])
        if fpath and os.path.basename(fpath) == basename:
            return fpath
    return _safe_path(f"{BIND_CONF_DIR}/{basename}")


def restore_backup(data):
    """Restore config + zone files from a backup tarball, validating before/after."""
    member_data = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.replace("\\", "/")
            member_data[name] = tf.extractfile(member).read()

    if not any(n.endswith("/named.conf") for n in member_data):
        raise RuntimeError("Backup does not contain a named.conf — refusing to restore")

    def _find_member(basename):
        """Locate a tarball entry by filename, ignoring the bind-config/ prefix."""
        if basename in member_data:
            return basename
        prefixed = f"bind-config/{basename}"
        return prefixed if prefixed in member_data else None

    # Map zone file basenames -> real zone names so named-checkzone can validate.
    basename_to_zone = {}
    for z in get_zones():
        p = _zone_path_or_none(z['file'])
        if p:
            basename_to_zone[os.path.basename(p)] = z['name']

    # Resolve (and validate) every destination before anything is written.
    zone_dests = {}
    for arc in member_data:
        if arc.startswith("zones/") and arc != "zones/":
            zone_dests[arc] = _restore_zone_path(os.path.basename(arc))

    # Snapshot everything we are about to overwrite so we can roll back.
    backup_dir = Path(f"/tmp/bind_ui_restore_{os.getpid()}")
    shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    target_map = []
    for name, path in BACKUP_MEMBERS.items():
        arc = _find_member(name)
        if arc is None:
            continue
        if os.path.exists(path):
            shutil.copy2(path, backup_dir / f"conf-{name}")
        target_map.append((path, member_data[arc]))

    zone_map = []
    for arc, dest in zone_dests.items():
        payload = member_data[arc]
        if os.path.exists(dest):
            shutil.copy2(dest, backup_dir / f"zone-{os.path.basename(arc)}")
        zone_map.append((dest, payload))

    try:
        for path, payload in target_map + zone_map:
            _write_file(path, payload.decode(errors="replace"))
            _chown_zone(path)

        result = check_config()
        if not result["valid"]:
            raise RuntimeError(f"Restored config failed named-checkconf: {result['error']}")

        # Zone files are advisory: report failures as warnings, not fatal. A bad
        # zone file only drops that one zone (named keeps running), exactly like
        # the pre-restore state; the config gate above still protects the server.
        warnings = []
        for dest, _ in zone_map:
            zname = basename_to_zone.get(os.path.basename(dest)) or os.path.basename(dest).removeprefix("db.")
            if not valid_zone_name(zname):
                warnings.append(f"{os.path.basename(dest)}: cannot infer a zone name to check it")
                continue
            out, err, rc = _run(_sudo() + ["named-checkzone", zname, dest])
            if rc != 0:
                warnings.append(f"{zname}: {(err or out).strip()}")

        rndc("reload")
        return {"config_files": len(target_map), "zone_files": len(zone_map), "warnings": warnings}
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)


# ── Dig ─────────────────────────────────────────────────────────────────────

_DIG_QUERY_RE = re.compile(r"^[A-Za-z0-9_*][A-Za-z0-9._:*/-]*$")
_DIG_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,15}$")
_DIG_SERVER_RE = re.compile(r"^[A-Za-z0-9_:][A-Za-z0-9.:_-]*$")


def dig(query, rtype="A", server=None):
    # Each value must start with a letter/digit so dig never reads it as an
    # option (e.g. "-f /etc/bind/rndc.key"), and dig runs without sudo.
    query = (query or "").strip()
    rtype = (rtype or "A").strip()
    server = (server or "").strip()
    if len(query) > 255 or not _DIG_QUERY_RE.match(query):
        raise RuntimeError("Invalid query: use a domain name or IP address")
    if not _DIG_TYPE_RE.match(rtype):
        raise RuntimeError("Invalid record type")
    cmd = ["dig"]
    if server:
        if len(server) > 255 or not _DIG_SERVER_RE.match(server):
            raise RuntimeError("Invalid nameserver")
        cmd.append(f"@{server}")
    cmd += [query, rtype, "+time=3", "+tries=1", "+nocmd", "+nostats"]
    out, err, rc = _run(cmd, check=False)
    return {
        "query": query,
        "type": rtype,
        "server": server,
        "output": (out or err).strip(),
        "rc": rc,
    }
