import io
import ipaddress
import os
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

BIND_CONF_DIR = os.environ.get("BIND_CONF_DIR", "/etc/bind")
NAMED_CONF = f"{BIND_CONF_DIR}/named.conf"
NAMED_CONF_OPTIONS = f"{BIND_CONF_DIR}/named.conf.options"
NAMED_CONF_LOCAL = f"{BIND_CONF_DIR}/named.conf.local"
NAMED_CONF_DEFAULT_ZONES = f"{BIND_CONF_DIR}/named.conf.default-zones"
ZONE_CACHE_DIR = "/var/cache/bind"
# Limits on what a restore may unpack (guards against gzip bombs).
RESTORE_MAX_BYTES = int(os.environ.get("RESTORE_MAX_MB", "200")) * 1024 * 1024
RESTORE_MAX_FILES = int(os.environ.get("RESTORE_MAX_FILES", "5000"))
# Where zone data files (db.<zone>) are written. Defaults to BIND_CONF_DIR for
# bare-metal; override to a shared writable volume in Docker (ZONE_DIR).
ZONE_DIR = os.environ.get("ZONE_DIR", BIND_CONF_DIR)
# Ensure the zone-data directory exists (fresh shared volumes start without it).
# Best effort: without permission (non-root, CI, tests) importing must not fail.
try:
    os.makedirs(ZONE_DIR, exist_ok=True)
except OSError:
    pass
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
        raise RuntimeError("Command timed out") from None
    except FileNotFoundError:
        raise RuntimeError(f"Command not found: {cmd[0]}") from None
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


def _write_conf_checked(changes):
    """Write config files and keep them only if named-checkconf still passes.

    changes: list of (path, new_content). If the config was valid before and is
    invalid afterwards, every file is put back and the change is rejected. If
    it was already invalid beforehand (often an environment issue), the write
    is kept and the returned result reports the problem.
    """
    before = check_config()
    old = [(p, _read_file(p)) for p, _ in changes]
    for p, c in changes:
        _write_file(p, c)
    after = check_config()
    if before["valid"] and not after["valid"]:
        for p, c in old:
            _write_file(p, c)
        raise RuntimeError(f"Change rejected, named-checkconf failed:\n{after['error']}".strip())
    return after


def write_conf_file(path, content):
    """Save a config file. Returns the named-checkconf result after the save."""
    return _write_conf_checked([(path, content)])


# ── Config Parsing ──────────────────────────────────────────────────────────

def _mask_conf(text, strings=True):
    """Blank out comments (and string contents when strings=True), keeping offsets.

    named.conf allows //, # and /* */ comments; braces or keywords inside them
    (or inside quoted strings) must not confuse the zone-block scanner.
    """
    out = list(text)
    i, n = 0, len(text)

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if strings:
                blank(i + 1, j)
            i = j + 1
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            blank(i, j)
            i = j
        else:
            i += 1
    return "".join(out)


_ZONE_HEAD_RE = re.compile(
    r'(?<![\w.-])zone\s+(?:"([^"]*)"|([A-Za-z0-9._-]+))(?:\s+(?:IN|CHAOS|HS|in|chaos|hs))?\s*\{'
)


def _find_zone_blocks(text):
    """Locate zone statements, counting nested braces.

    Returns [(name, start, end, body)]. text[start:end] is the whole statement
    including its closing "};" and the rest of that line, so
    text[:start] + text[end:] removes it cleanly.
    """
    no_comments = _mask_conf(text, strings=False)
    masked = _mask_conf(text, strings=True)
    n = len(text)
    blocks = []
    for m in _ZONE_HEAD_RE.finditer(no_comments):
        if masked[m.start()] != "z":  # the word "zone" inside a string
            continue
        name = m.group(1) if m.group(1) is not None else m.group(2)
        open_idx = m.end() - 1
        depth, i = 0, open_idx
        while i < n:
            if masked[i] == "{":
                depth += 1
            elif masked[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if depth != 0:
            raise RuntimeError(f'Unbalanced braces in zone "{name}"')
        close = i
        j = close + 1
        while j < n and masked[j] in " \t":
            j += 1
        if j < n and masked[j] == ";":
            j += 1
        # Swallow trailing blank space through the last newline before the next statement.
        k = j
        while k < n and text[k] in " \t\r\n":
            if text[k] == "\n":
                j = k + 1
            k += 1
        if k >= n:
            j = n
        blocks.append((name, m.start(), j, text[open_idx + 1:close]))
    return blocks


def _remove_zone_blocks(text, zone_name):
    """Return (text without any zone statement for zone_name, the first removed block or None)."""
    removed = None
    for name, start, end, _ in reversed(_find_zone_blocks(text)):
        if name == zone_name:
            removed = text[start:end]
            text = text[:start] + text[end:]
    return text, removed


def get_zones():
    zones = []
    protected_defaults = {"localhost", "127.in-addr.arpa", "0.in-addr.arpa",
                          "255.in-addr.arpa", "."}

    for source, path in [("local", NAMED_CONF_LOCAL), ("default", NAMED_CONF_DEFAULT_ZONES)]:
        for name, _, _, body in _find_zone_blocks(_read_file(path)):
            body_no_comments = _mask_conf(body, strings=False)
            body_masked = _mask_conf(body, strings=True)
            ftype = re.search(r'(?<![\w-])type\s+(\w+)', body_masked)
            ffile = re.search(r'(?<![\w-])file\s+"([^"]+)"', body_no_comments)
            zones.append({
                "name": name,
                "type": ftype.group(1) if ftype else "unknown",
                "file": ffile.group(1) if ffile else "",
                "source": source,
                "protected": source == "default" and name in protected_defaults,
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


# ── Zone File Parsing ───────────────────────────────────────────────────────
# A small master-file (RFC 1035) reader that keeps enough detail to edit a
# zone without losing records: optional TTL/class in either order, owners
# inherited from the previous line, ( ... ) continuations, quoted strings and
# comments. Anything it can't represent faithfully ($INCLUDE, $GENERATE, more
# than one $ORIGIN, unparseable lines) makes the structured editor refuse the
# zone instead of silently rewriting it; the raw editor still works.

_CLASSES = {"IN", "CH", "CS", "HS"}
_TTL_RE = re.compile(r"^(\d+[smhdwSMHDW]?)+$")
_TTL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_RTYPE_RE = re.compile(r"^[A-Z][A-Z0-9-]*$")


def _ttl_seconds(tok):
    return sum(int(num) * _TTL_UNITS[unit.lower()]
               for num, unit in re.findall(r"(\d+)([smhdwSMHDW]?)", tok))


def _zone_entries(text):
    """Split zone text into logical entries, joining ( ... ) continuations.

    Each entry: tokens, inherited (line starts with blank -> previous owner),
    start/end character offsets covering the entry and its newline.
    """
    entries = []
    i, n = 0, len(text)
    while i < n:
        start = i
        tokens = []
        depth = 0
        inherited = text[i] in " \t"
        while i < n:
            c = text[i]
            if c == '"':
                j = i + 1
                while j < n and text[j] not in '"\n':
                    j += 2 if text[j] == "\\" else 1
                end = j + 1 if j < n and text[j] == '"' else j
                tokens.append(text[i:end])
                i = end
            elif c == ";":
                j = text.find("\n", i)
                i = n if j == -1 else j
            elif c == "(":
                depth += 1
                i += 1
            elif c == ")":
                depth = max(0, depth - 1)
                i += 1
            elif c == "\n":
                i += 1
                if depth == 0:
                    break
            elif c in " \t\r":
                i += 1
            else:
                j = i
                while j < n and text[j] not in ' \t\r\n;()"':
                    j += 2 if text[j] == "\\" else 1
                tokens.append(text[i:j])
                i = j
        entries.append({"tokens": tokens, "inherited": inherited, "start": start, "end": i})
    return entries


def _soa_display_email(rname):
    """hostmaster.example.com. -> hostmaster@example.com. (first unescaped dot)."""
    if "@" in rname:
        return rname
    m = re.search(r"(?<!\\)\.", rname)
    return rname if not m else rname[:m.start()] + "@" + rname[m.end():]


def _parse_zone(text):
    """Parse zone text. Records/SOA carry _start/_end offsets for in-place edits."""
    default_ttl = None
    origins = []
    problems = []
    soa = None
    records = []
    last_owner = None
    for e in _zone_entries(text):
        t = e["tokens"]
        if not t:
            continue
        raw = text[e["start"]:e["end"]].strip()
        if t[0].startswith("$"):
            directive = t[0].upper()
            if directive == "$TTL" and len(t) > 1 and _TTL_RE.match(t[1]):
                default_ttl = _ttl_seconds(t[1])
            elif directive == "$ORIGIN" and len(t) > 1:
                origins.append(t[1])
            else:
                problems.append(f"unsupported directive {directive}")
            continue
        if e["inherited"]:
            owner, rest = last_owner, t
        else:
            owner, rest = t[0], t[1:]
        ttl = klass = None
        while rest:
            tok = rest[0]
            if klass is None and tok.upper() in _CLASSES:
                klass = tok.upper()
            elif ttl is None and _TTL_RE.match(tok):
                ttl = _ttl_seconds(tok)
            else:
                break
            rest = rest[1:]
        if owner is None or not rest or not _RTYPE_RE.match(rest[0].upper()):
            problems.append(f"could not parse: {raw[:80]}")
            continue
        last_owner = owner
        rtype = rest[0].upper()
        fields = rest[1:]
        if rtype == "SOA":
            if len(fields) < 7 or not fields[2].isdigit():
                problems.append("could not parse the SOA record")
                continue
            soa = {
                "owner": owner,
                "ttl": ttl,
                "primary_ns": fields[0],
                "rname": fields[1],
                "admin_email": _soa_display_email(fields[1]),
                "serial": int(fields[2]),
                "refresh": fields[3],
                "retry": fields[4],
                "expire": fields[5],
                "minimum": fields[6],
                "raw": raw,
                "_start": e["start"],
                "_end": e["end"],
            }
            continue
        records.append({
            "name": owner,
            "ttl": ttl if ttl is not None else (default_ttl or 3600),
            "explicit_ttl": ttl,
            "class": klass or "IN",
            "type": rtype,
            "value": " ".join(fields),
            "raw": raw,
            "_start": e["start"],
            "_end": e["end"],
            "_inherited": e["inherited"],
        })
    return {"default_ttl": default_ttl, "origins": origins, "problems": problems,
            "soa": soa, "records": records}


def _public(d):
    return {k: v for k, v in d.items() if not k.startswith("_")} if d else d


def parse_zone_records(zone_text):
    z = _parse_zone(zone_text)
    return [_public(r) for r in z["records"]], _public(z["soa"])


def _structured_edit_problem(z, zone_name):
    """Why the record editor can't safely rewrite this zone (None if it can)."""
    if z["problems"]:
        return "; ".join(dict.fromkeys(z["problems"]))
    apex = zone_name.rstrip(".").lower()
    for origin in z["origins"]:
        if origin.rstrip(".").lower() != apex:
            return f"$ORIGIN {origin} differs from the zone name"
    if len(z["origins"]) > 1:
        return "more than one $ORIGIN"
    if any(r["class"] != "IN" for r in z["records"]):
        return "records with a class other than IN"
    return None


def zone_edit_status(zone_text, zone_name):
    """For the API: can the structured record editor change this zone?"""
    problem = _structured_edit_problem(_parse_zone(zone_text), zone_name)
    return {"structured_edit": problem is None, "structured_edit_problem": problem}


def _require_structured(z, zone_name):
    problem = _structured_edit_problem(z, zone_name)
    if problem:
        raise RuntimeError(
            f"The record editor can't safely rewrite this zone ({problem}). "
            "Edit it in the raw zone file editor instead.")


# ── Serial numbers ──────────────────────────────────────────────────────────

def _next_serial(current):
    """Next SOA serial: today's YYYYMMDD00, or current + 1 if that is not higher."""
    today = int(time.strftime("%Y%m%d")) * 100
    current = int(current or 0)
    nxt = today if current < today else current + 1
    if nxt > 4294967295:
        raise RuntimeError("SOA serial would overflow; reset it manually in the raw editor")
    return nxt


def _render_soa(soa, serial):
    ttl = f" {soa['ttl']}" if soa.get("ttl") is not None else ""
    return (f"{soa.get('owner', '@')}{ttl} IN SOA {soa['primary_ns']} {soa['rname']} (\n"
            f"    {serial:<11} ; serial\n"
            f"    {soa['refresh']:<11} ; refresh\n"
            f"    {soa['retry']:<11} ; retry\n"
            f"    {soa['expire']:<11} ; expire\n"
            f"    {soa['minimum']:<11} ; minimum\n"
            ")\n")


def _with_serial(text, serial):
    """Return text with the SOA serial set to serial (SOA block re-rendered)."""
    soa = _parse_zone(text)["soa"]
    if not soa:
        return text
    return text[:soa["_start"]] + _render_soa(soa, serial) + text[soa["_end"]:]


def _bump_serial(text):
    soa = _parse_zone(text)["soa"]
    return _with_serial(text, _next_serial(soa["serial"])) if soa else text


# ── Building / saving zone files ────────────────────────────────────────────

_REC_NAME_RE = re.compile(r'^[^\s;()"]+$')


def _clean_records(records):
    """Validate records from the API; returns normalized dicts."""
    if not isinstance(records, list):
        raise RuntimeError("records must be a list")
    clean = []
    for i, r in enumerate(records):
        if not isinstance(r, dict):
            raise RuntimeError(f"Record {i + 1}: must be an object")
        name = str(r.get("name") or "@").strip()
        rtype = str(r.get("type") or "").strip().upper()
        value = str(r.get("value") or "").strip()
        ttl = r.get("explicit_ttl", r.get("ttl"))
        if not _REC_NAME_RE.match(name):
            raise RuntimeError(f"Record {i + 1}: invalid name {name!r}")
        if not _RTYPE_RE.match(rtype) or rtype == "SOA":
            raise RuntimeError(f"Record {i + 1}: invalid type {rtype!r}")
        if not value or "\n" in value or "\r" in value:
            raise RuntimeError(f"Record {i + 1}: value must be a single non-empty line")
        if ttl in ("", None):
            ttl = None
        else:
            try:
                ttl = int(ttl)
            except (TypeError, ValueError):
                raise RuntimeError(f"Record {i + 1}: TTL must be a number") from None
            if not 0 <= ttl <= 2147483647:
                raise RuntimeError(f"Record {i + 1}: TTL out of range")
        clean.append({"name": name, "type": rtype, "value": value, "ttl": ttl})
    return clean


def _record_line(r, default_ttl):
    ttl = r.get("ttl")
    if ttl is not None and int(ttl) != int(default_ttl):
        return f"{r['name']}\t{int(ttl)}\tIN\t{r['type']}\t{r['value']}"
    return f"{r['name']}\tIN\t{r['type']}\t{r['value']}"


def build_zone_file(zone_name, records, soa=None, ttl=3600, origin=None):
    lines = []
    origin = (origin or zone_name).rstrip(".")
    lines.append(f"$TTL {ttl}")
    lines.append(f"$ORIGIN {origin}.")
    lines.append("")

    if soa:
        soa_ttl = f" {soa['ttl']}" if soa.get("ttl") is not None else ""
        rname = soa.get("rname") or soa["admin_email"].replace("@", ".")
        serial = soa.get("serial") or _next_serial(0)
        lines.append(f"@{soa_ttl} IN SOA {soa['primary_ns']} {rname} (")
        lines.append(f"    {serial:<11} ; serial")
        lines.append(f"    {soa.get('refresh', 3600):<11} ; refresh")
        lines.append(f"    {soa.get('retry', 900):<11} ; retry")
        lines.append(f"    {soa.get('expire', 604800):<11} ; expire")
        lines.append(f"    {soa.get('minimum', 86400):<11} ; minimum")
        lines.append(")")
        lines.append("")

    for r in records:
        lines.append(_record_line({
            "name": r.get("name", "@"),
            "type": r.get("type", "A"),
            "value": r.get("value", ""),
            "ttl": r.get("explicit_ttl", r.get("ttl")),
        }, ttl))

    lines.append("")
    return "\n".join(lines)


def _save_zone(zone_name, path, content):
    """Validate with named-checkzone, then write and reload. Nothing is written if invalid."""
    check = validate_zone_body(zone_name, content)
    if not check["valid"]:
        raise RuntimeError(f"Zone file invalid, nothing was saved:\n{(check['error'] or check['output']).strip()}")
    _write_file(path, content)
    _chown_zone(path)
    rndc("reload")
    return path


def write_zone_file(zone_name, content):
    """Save raw zone text. Bumps the SOA serial if the edit didn't raise it."""
    content = content + "\n" if not content.endswith("\n") else content
    path = get_zone_path(zone_name)
    old_soa = _parse_zone(_read_file(path))["soa"]
    new_soa = _parse_zone(content)["soa"]
    if old_soa and new_soa and new_soa["serial"] <= old_soa["serial"]:
        content = _with_serial(content, _next_serial(old_soa["serial"]))
    return _save_zone(zone_name, path, content)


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
        content = body if body.endswith("\n") else body + "\n"
    else:
        if records is None:
            records = [
                {"name": "@", "type": "NS", "value": f"ns1.{zone_name}."},
                {"name": "ns1", "type": "A", "value": "127.0.0.1"},
            ]
        records = _clean_records(records)

        default_soa = {
            "primary_ns": f"ns1.{zone_name}.",
            "admin_email": f"admin.{zone_name}",
        }
        content = build_zone_file(zone_name, records, soa=default_soa, ttl=ttl)

    check = validate_zone_body(zone_name, content)
    if not check["valid"]:
        raise RuntimeError(f"Zone file invalid:\n{(check['error'] or check['output']).strip()}")
    _write_file(zone_path, content)
    _chown_zone(zone_path)

    zone_block = f'zone "{zone_name}" {{\n    type {zone_type};\n    file "{zone_path}";\n}};\n\n'
    existing = _read_file(NAMED_CONF_LOCAL)
    try:
        _write_conf_checked([(NAMED_CONF_LOCAL, existing + zone_block)])
    except RuntimeError:
        try:
            _remove_file(zone_path)
        except (RuntimeError, OSError):
            pass
        raise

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

    changes = []
    for conf_path in (NAMED_CONF_LOCAL, NAMED_CONF_DEFAULT_ZONES):
        conf = _read_file(conf_path)
        new_conf, removed = _remove_zone_blocks(conf, zone_name)
        if removed is not None:
            changes.append((conf_path, new_conf))
    if changes:
        _write_conf_checked(changes)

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

    from_conf = NAMED_CONF_LOCAL if zone["source"] == "local" else NAMED_CONF_DEFAULT_ZONES
    to_conf = NAMED_CONF_LOCAL if target == "local" else NAMED_CONF_DEFAULT_ZONES

    new_src, block = _remove_zone_blocks(_read_file(from_conf), zone_name)
    if block is None:
        raise RuntimeError(f"Could not find zone block for {zone_name}")
    block = block.rstrip() + "\n"

    dst = _read_file(to_conf)
    _write_conf_checked([(from_conf, new_src), (to_conf, dst.rstrip() + "\n\n" + block)])

    rndc("reload")
    return True


def update_zone_records(zone_name, records):
    """Replace all records (not the SOA). Keeps $TTL, SOA timers, record TTLs."""
    path = get_zone_path(zone_name)
    z = _parse_zone(_read_file(path))
    _require_structured(z, zone_name)
    records = _clean_records(records)

    soa = dict(z["soa"]) if z["soa"] else {
        "primary_ns": f"ns1.{zone_name}.",
        "admin_email": f"admin.{zone_name}",
    }
    soa["serial"] = _next_serial(soa.get("serial"))
    content = build_zone_file(zone_name, records, soa=soa, ttl=z["default_ttl"] or 3600)
    _save_zone(zone_name, path, content)
    return True


def add_record(zone_name, name, rtype, value, ttl=None):
    """Append one record to the zone file, leaving everything else untouched."""
    path = get_zone_path(zone_name)
    text = _read_file(path)
    z = _parse_zone(text)
    _require_structured(z, zone_name)
    rec = _clean_records([{"name": name, "type": rtype, "value": value, "ttl": ttl}])[0]
    if text and not text.endswith("\n"):
        text += "\n"
    text += _record_line(rec, z["default_ttl"] or 3600) + "\n"
    _save_zone(zone_name, path, _bump_serial(text))
    return True


def add_records(zone_name, records):
    """Append several records with one validation, one write and one reload.

    All or nothing: if the resulting zone fails named-checkzone, nothing is saved.
    """
    path = get_zone_path(zone_name)
    text = _read_file(path)
    z = _parse_zone(text)
    _require_structured(z, zone_name)
    clean = _clean_records(records)
    if not clean:
        return 0
    if text and not text.endswith("\n"):
        text += "\n"
    default_ttl = z["default_ttl"] or 3600
    text += "".join(_record_line(r, default_ttl) + "\n" for r in clean)
    _save_zone(zone_name, path, _bump_serial(text))
    return len(clean)


def _same_record(r, expect):
    """Does parsed record r match what the client expects (name/type/value)?"""
    def norm(v):
        return " ".join(str(v or "").split())
    return (norm(r["name"]).lower() == norm(expect.get("name")).lower()
            and norm(r["type"]).upper() == norm(expect.get("type")).upper()
            and norm(r["value"]) == norm(expect.get("value")))


def remove_record(zone_name, record_index, expect=None):
    """Delete one record line in place, leaving everything else untouched.

    expect (optional): {"name", "type", "value"} of the record the caller saw
    at record_index. If the record there is different (the file changed since
    it was loaded), nothing is deleted.
    """
    path = get_zone_path(zone_name)
    text = _read_file(path)
    z = _parse_zone(text)
    _require_structured(z, zone_name)
    records = z["records"]

    if not isinstance(record_index, int) or record_index < 0 or record_index >= len(records):
        raise RuntimeError("Invalid record index (the zone may have changed; reload it and try again)")

    r = records[record_index]
    if expect is not None and not _same_record(r, expect):
        raise RuntimeError("The zone changed since you loaded it, so nothing was deleted. "
                           "Reload the zone and try again.")
    start, end = r["_start"], r["_end"]
    new = text[:start] + text[end:]
    nxt = records[record_index + 1] if record_index + 1 < len(records) else None
    if nxt and nxt["_inherited"] and not r["_inherited"]:
        # The next line borrowed this record's owner name; spell it out.
        pos = nxt["_start"] - (end - start)
        new = new[:pos] + r["name"] + new[pos:]
    _save_zone(zone_name, path, _bump_serial(new))
    return True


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
    """Create A/AAAA records from hosts-file lines ("IP name [name...]").

    Records are grouped per zone and each zone is saved (and BIND reloaded)
    once. A zone whose batch fails validation gets nothing; others still save.
    """
    zones = get_zones()
    zone_names = set(z["name"] for z in zones)
    results = []

    created_hosts = set()
    missing_zones = {}
    duplicate_skips = 0
    bad_lines = 0
    created_count = 0
    pending = {}  # zone -> [(record, result dict)]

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

        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            bad_lines += 1
            results.append({"type": "SKIP", "line": line, "message": f"unrecognized IP: {ip}"})
            continue
        rtype = "AAAA" if addr.version == 6 else "A"
        ip = str(addr)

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

            res = {"type": "ADD", "zone": zone, "host": host, "name": name, "ip": ip,
                   "message": f"{rtype} record {host} -> {ip} (zone {zone}, name {name})"}
            pending.setdefault(zone, []).append(({"name": name, "type": rtype, "value": ip}, res))
            results.append(res)

    for zone, items in pending.items():
        try:
            created_count += add_records(zone, [rec for rec, _ in items])
        except Exception as e:
            for _, res in items:
                res["type"] = "ERROR"
                res["message"] = f"zone {zone} not changed: {e}"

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
    try:
        out, err, rc = _run(_sudo() + ["named-checkconf", NAMED_CONF])
    except RuntimeError as exc:  # named-checkconf missing or timed out
        return {"valid": False, "error": str(exc)}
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
    total = 0
    count = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for member in tf:
            count += 1
            if count > RESTORE_MAX_FILES:
                raise RuntimeError(f"Backup has more than {RESTORE_MAX_FILES} entries, refusing to restore")
            if not member.isfile():
                continue
            total += member.size
            if total > RESTORE_MAX_BYTES:
                raise RuntimeError(f"Backup unpacks to more than {RESTORE_MAX_BYTES // (1024 * 1024)} MB, "
                                   "refusing to restore")
            name = member.name.replace("\\", "/")
            member_data[name] = tf.extractfile(member).read(member.size)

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

    target_map = []
    for name, path in BACKUP_MEMBERS.items():
        arc = _find_member(name)
        if arc is not None:
            target_map.append((path, member_data[arc]))
    zone_map = [(dest, member_data[arc]) for arc, dest in zone_dests.items()]

    # Snapshot everything we are about to overwrite (None = file didn't exist),
    # so any failure below puts the server's files back exactly as they were.
    snapshots = {}
    for path, _ in target_map + zone_map:
        if path not in snapshots:
            snapshots[path] = _read_file(path) if os.path.exists(path) else None

    applied = []
    try:
        for path, payload in target_map + zone_map:
            applied.append(path)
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
    except Exception as exc:
        failed = _rollback(applied, snapshots)
        if failed:
            note = "Rollback FAILED for: " + ", ".join(failed) + ". Check these files by hand."
        else:
            note = "No changes were kept: all files were put back as they were."
        raise RuntimeError(f"{exc}\n{note}") from exc


def _rollback(paths, snapshots):
    """Put files back to their snapshot (or delete ones that didn't exist). Returns failures."""
    failed = []
    for path in dict.fromkeys(reversed(paths)):
        try:
            original = snapshots.get(path)
            if original is None:
                _remove_file(path)
            else:
                _write_file(path, original)
        except Exception:
            failed.append(path)
    return failed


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
