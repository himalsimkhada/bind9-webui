"""Tests for bind_manager parsing / pure logic (no live named required)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bind_manager as bm  # noqa: E402

SAMPLE_ZONE = """$TTL 3600
$ORIGIN example.com.
@ IN SOA ns1.example.com. admin.example.com (
    2024010101  ; serial
    3600        ; refresh
    900         ; retry
    604800      ; expire
    86400       ; minimum
)
@ IN NS ns1.example.com.
@ IN NS ns2.example.com.
@ IN A 10.0.0.1
www IN A 10.0.0.2
www IN A 10.0.0.3
mail IN MX 10 mail.example.com.
"""


def test_parse_zone_records():
    records, soa = bm.parse_zone_records(SAMPLE_ZONE)
    assert soa is not None
    assert soa["primary_ns"] == "ns1.example.com."
    types = [(r["name"], r["type"]) for r in records]
    assert ("@", "NS") in types
    assert ("@", "A") in types
    assert ("www", "A") in types
    # both A records for www survive (multi-valued names)
    a_records = [r for r in records if r["name"] == "www" and r["type"] == "A"]
    assert len(a_records) == 2
    assert a_records[0]["value"] == "10.0.0.2"
    assert a_records[1]["value"] == "10.0.0.3"


def test_parse_zone_records_default_ttl():
    minimal = "@ IN A 1.2.3.4\nhost IN NS ns.x.\n"
    records, _ = bm.parse_zone_records(minimal)
    assert all(r["ttl"] == 3600 for r in records)


def test_build_zone_file_contains_entries():
    records = [
        {"name": "@", "type": "A", "value": "10.0.0.1"},
        {"name": "www", "type": "A", "value": "10.0.0.2"},
    ]
    text = bm.build_zone_file("example.com", records,
                              soa={"primary_ns": "ns1.example.com.",
                                   "admin_email": "admin.example.com"})
    assert "$TTL 3600" in text
    assert "@ IN SOA ns1.example.com. admin.example.com" in text
    assert "@\tIN\tA\t10.0.0.1" in text
    assert "www\tIN\tA\t10.0.0.2" in text


@pytest.mark.parametrize("host,zones,expected", [
    ("www.example.com", {"example.com"}, ("example.com", "www")),
    ("example.com", {"example.com"}, ("example.com", "@")),
    ("api.www.example.com", {"www.example.com", "example.com"}, ("www.example.com", "api")),
    ("other.net", {"example.com"}, (None, None)),
    ("EXAMPLE.COM.", {"example.com"}, ("example.com", "@")),
    ("sub.example.com", {"example.com", "sub.example.com"}, ("sub.example.com", "@")),
])
def test_find_zone_for_host(host, zones, expected):
    assert bm._find_zone_for_host(host, zones) == expected


def _capture_add_records(monkeypatch):
    added, calls = [], []

    def fake(zone, records):
        calls.append(zone)
        added.extend((zone, r["name"], r["type"], r["value"]) for r in records)
        return len(records)
    monkeypatch.setattr(bm, "add_records", fake)
    return added, calls


def test_map_hosts(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [
        {"name": "example.com"},
        {"name": "himal.com"},
    ])
    added, calls = _capture_add_records(monkeypatch)

    res = bm.map_hosts("10.1.1.1 www.example.com api.example.com\n"
                       "10.1.1.2 foo.unknown.net\n"
                       "# comment\n"
                       "10.2.2.2 example.com\n")
    s = res["summary"]
    assert s["created"] == 3          # www + api in example.com, @ in example.com
    assert s["duplicates_skipped"] == 0
    assert s["bad_lines"] == 0
    assert s["missing_zones"] == 1    # foo.unknown.net
    assert "foo.unknown.net" in s["missing_zone_names"]
    assert ("example.com", "www", "A", "10.1.1.1") in added
    assert ("example.com", "@", "A", "10.2.2.2") in added
    assert calls == ["example.com"]   # one save (and reload) per zone


def test_map_hosts_duplicate_skip(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "example.com"}])
    added, _ = _capture_add_records(monkeypatch)
    res = bm.map_hosts("10.1.1.1 www.example.com\n10.1.1.1 www.example.com\n")
    assert res["summary"]["created"] == 1
    assert res["summary"]["duplicates_skipped"] == 1


def test_map_hosts_ipv6_gets_aaaa_and_bad_ips_skip(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "example.com"}])
    added, _ = _capture_add_records(monkeypatch)
    res = bm.map_hosts("2001:DB8::1 v6.example.com\n"
                       "999.1.1.1 bad.example.com\n"
                       "::: worse.example.com\n")
    assert added == [("example.com", "v6", "AAAA", "2001:db8::1")]
    assert res["summary"]["bad_lines"] == 2


def test_map_hosts_failed_zone_reports_errors_others_save(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "a.com"}, {"name": "b.com"}])

    def fake(zone, records):
        if zone == "a.com":
            raise RuntimeError("Zone file invalid")
        return len(records)
    monkeypatch.setattr(bm, "add_records", fake)
    res = bm.map_hosts("10.0.0.1 x.a.com y.b.com\n")
    by_host = {r["host"]: r for r in res["results"]}
    assert by_host["x.a.com"]["type"] == "ERROR"
    assert by_host["y.b.com"]["type"] == "ADD"
    assert res["summary"]["created"] == 1


def test_add_records_saves_once(monkeypatch, tmp_path):
    zone = tmp_path / "db.example.com"
    zone.write_text("$TTL 3600\n"
                    "@ IN SOA ns1.example.com. admin.example.com. ( 2024010101 3600 600 86400 3600 )\n"
                    "@ IN NS ns1.example.com.\n")
    monkeypatch.setattr(bm, "get_zone_path", lambda z: str(zone))
    saves = []
    monkeypatch.setattr(bm, "_save_zone", lambda z, p, c: saves.append(c))
    n = bm.add_records("example.com", [{"name": "a", "type": "A", "value": "10.0.0.1"},
                                       {"name": "b", "type": "AAAA", "value": "2001:db8::2"}])
    assert n == 2 and len(saves) == 1
    assert "10.0.0.1" in saves[0] and "2001:db8::2" in saves[0]


# ── Backup / Restore ────────────────────────────────────────────────────

def _make_tarball(members):
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, payload in members.items():
            info = tarfile.TarInfo(name=name)
            data = payload.encode()
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_backup_contains_config_and_zones(monkeypatch, tmp_path):
    conf = tmp_path / "named.conf"
    conf.write_text("options { };\n")
    zone_file = tmp_path / "db.example.com"
    zone_file.write_text("$TTL 3600\n")
    monkeypatch.setattr(bm, "BACKUP_MEMBERS", {"named.conf": str(conf)})
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "example.com", "file": str(zone_file)}])
    monkeypatch.setattr(bm, "_resolve_zone_path", lambda f: f)
    monkeypatch.setenv("RNDC_KEY", str(tmp_path / "rndc.key"))
    (tmp_path / "rndc.key").write_text("key fake\n")

    data = bm.backup_data()
    assert data[:2] == b"\x1f\x8b"  # gzip magic
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        names = {m.name for m in tf.getmembers()}
    assert "bind-config/named.conf" in names
    assert "zones/db.example.com" in names
    assert "keys/rndc.key" in names


def test_restore_applies_config_files(monkeypatch, tmp_path):
    conf = tmp_path / "named.conf"
    conf.write_text("options { };\n")
    zone_file = tmp_path / "db.example.com"
    zone_file.write_text("$TTL 3600\n")
    monkeypatch.setattr(bm, "BACKUP_MEMBERS", {"named.conf": str(conf)})
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "example.com", "file": str(zone_file)}])
    monkeypatch.setattr(bm, "_resolve_zone_path", lambda f: f)
    monkeypatch.setenv("RNDC_KEY", str(tmp_path / "rndc.key"))
    (tmp_path / "rndc.key").write_text("key fake\n")
    written = {}
    monkeypatch.setattr(bm, "_write_file", lambda path, content: written.__setitem__(str(path), content))
    monkeypatch.setattr(bm, "_chown_zone", lambda path: None)
    monkeypatch.setattr(bm, "check_config", lambda: {"valid": True, "error": ""})
    monkeypatch.setattr(bm, "rndc", lambda cmd: "ok")
    monkeypatch.setattr(bm, "_run", lambda *a, **k: ("", "", 0))

    data = bm.backup_data()
    written.clear()
    res = bm.restore_backup(data)
    assert res["config_files"] == 1
    assert res["zone_files"] == 1
    assert str(conf) in written
    assert str(zone_file) in written


def test_restore_rolls_back_on_bad_config(monkeypatch, tmp_path):
    conf = tmp_path / "named.conf"
    conf.write_text("GARBAGE THAT WILL BE REPLACED\n")
    monkeypatch.setattr(bm, "BACKUP_MEMBERS", {"named.conf": str(conf)})
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    written = {}
    monkeypatch.setattr(bm, "_write_file", lambda path, content: written.__setitem__(str(path), content))
    monkeypatch.setattr(bm, "_chown_zone", lambda path: None)
    monkeypatch.setattr(bm, "check_config", lambda: {"valid": False, "error": "syntax error"})
    monkeypatch.setattr(bm, "_run", lambda *a, **k: ("", "", 0))

    bad = _make_tarball({"bind-config/named.conf": "new-content"})
    with pytest.raises(RuntimeError, match="named-checkconf"):
        bm.restore_backup(bad)


def test_restore_refuses_oversized_unpack(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    monkeypatch.setattr(bm, "RESTORE_MAX_BYTES", 100)
    big = _make_tarball({"bind-config/named.conf": "x" * 200})
    with pytest.raises(RuntimeError, match="unpacks to more than"):
        bm.restore_backup(big)


def test_restore_refuses_too_many_entries(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    monkeypatch.setattr(bm, "RESTORE_MAX_FILES", 2)
    many = _make_tarball({f"f{i}": "x" for i in range(5)})
    with pytest.raises(RuntimeError, match="more than 2 entries"):
        bm.restore_backup(many)


def test_restore_rejects_tarball_without_named_conf(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    bad = _make_tarball({"random.txt": "hi"})
    with pytest.raises(RuntimeError, match="does not contain a named.conf"):
        bm.restore_backup(bad)


def test_dig_no_server_omits_at_flag(monkeypatch):
    captured = {}
    monkeypatch.setattr(bm, "_run", lambda cmd, check=False: captured.__setitem__("cmd", cmd) or ("answer", "", 0))
    monkeypatch.setattr(bm, "_sudo", lambda: [])
    out = bm.dig("example.com", "MX")
    assert "@" not in captured["cmd"]
    assert "example.com" in captured["cmd"]
    assert out["server"] == ""
    assert out["output"] == "answer"


def test_dig_with_server_uses_at_flag(monkeypatch):
    captured = {}
    monkeypatch.setattr(bm, "_run", lambda cmd, check=False: captured.__setitem__("cmd", cmd) or ("answer", "", 0))
    monkeypatch.setattr(bm, "_sudo", lambda: [])
    bm.dig("example.com", "A", "8.8.8.8")
    assert captured["cmd"][:4] == ["dig", "@8.8.8.8", "example.com", "A"]

# ── Hardening: no shell, path and argument validation ──────────────────────

def test_run_refuses_shell_strings():
    with pytest.raises(TypeError):
        bm._run("rndc status; id")


@pytest.mark.parametrize("query,rtype", [
    ("-f/etc/bind/rndc.key", "A"),
    ("example.com", "-f"),
    ("example.com; id", "A"),
    ("", "A"),
])
def test_dig_rejects_option_and_shell_injection(monkeypatch, query, rtype):
    monkeypatch.setattr(bm, "_run", lambda *a, **k: pytest.fail("dig must not run"))
    with pytest.raises(RuntimeError):
        bm.dig(query, rtype)


def test_dig_rejects_bad_server(monkeypatch):
    monkeypatch.setattr(bm, "_run", lambda *a, **k: pytest.fail("dig must not run"))
    with pytest.raises(RuntimeError, match="nameserver"):
        bm.dig("example.com", "A", "-x")


@pytest.fixture()
def bind_dirs(monkeypatch, tmp_path):
    conf = tmp_path / "bind"
    zones = conf / "zones"
    zones.mkdir(parents=True)
    monkeypatch.setattr(bm, "BIND_CONF_DIR", str(conf))
    monkeypatch.setattr(bm, "ZONE_DIR", str(zones))
    monkeypatch.setattr(bm, "ZONE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(bm, "_allowed_roots",
                        lambda: [os.path.realpath(str(conf)), os.path.realpath(str(tmp_path / "cache"))])
    return conf


def test_safe_path_rejects_paths_outside_bind_dirs(bind_dirs, tmp_path):
    assert bm._safe_path(str(bind_dirs / "zones" / "db.x")).endswith("db.x")
    for bad in (str(tmp_path / "elsewhere"), str(bind_dirs / ".." / "escape"),
                str(bind_dirs) + "foo/db.x"):
        with pytest.raises(RuntimeError, match="outside the BIND directories"):
            bm._safe_path(bad)


def test_zone_file_outside_bind_dirs_is_refused(bind_dirs, tmp_path, monkeypatch):
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret")
    monkeypatch.setattr(bm, "get_zones", lambda: [{"name": "evil.com", "file": str(outside)}])
    with pytest.raises(RuntimeError, match="outside the BIND directories"):
        bm.get_zone_file("evil.com")
    with pytest.raises(RuntimeError, match="outside the BIND directories"):
        bm.write_zone_file("evil.com", "x")


def test_remove_zone_leaves_files_outside_bind_dirs(bind_dirs, tmp_path, monkeypatch):
    outside = tmp_path / "keep.txt"
    outside.write_text("keep me")
    monkeypatch.setattr(bm, "get_zones", lambda: [
        {"name": "evil.com", "file": str(outside), "protected": False, "source": "local"}])
    monkeypatch.setattr(bm, "_write_file", lambda p, c: None)
    monkeypatch.setattr(bm, "rndc", lambda *a: "ok")
    monkeypatch.setattr(bm, "_run", lambda *a, **k: pytest.fail("no command should run"))
    bm.remove_zone("evil.com")
    assert outside.exists()


def test_restore_rejects_unsafe_zone_member_names(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    monkeypatch.setattr(bm, "_write_file", lambda *a: pytest.fail("nothing may be written"))
    bad = _make_tarball({"bind-config/named.conf": "options {};",
                         "zones/x;id>pwned": "$TTL 1"})
    with pytest.raises(RuntimeError, match="unsafe zone file name"):
        bm.restore_backup(bad)


@pytest.mark.parametrize("name", ["-t", "a b.com", "x;id.com", "a..com", "", "a/b.com"])
def test_invalid_zone_names(name):
    assert not bm.valid_zone_name(name)


@pytest.mark.parametrize("name", ["example.com", "example.com.", "_msdcs.example.com",
                                  "0.in-addr.arpa", ".", "localhost"])
def test_valid_zone_names(name):
    assert bm.valid_zone_name(name)


def test_add_zone_rejects_bad_name_and_type(monkeypatch):
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    monkeypatch.setattr(bm, "_write_file", lambda *a: pytest.fail("nothing may be written"))
    with pytest.raises(RuntimeError, match="Invalid zone name"):
        bm.add_zone('x"; }; include "/etc/shadow')
    with pytest.raises(RuntimeError, match="Invalid zone type"):
        bm.add_zone("ok.com", zone_type="master; also-notify")


# ── Lossless zone parsing / editing (issue 4) ──────────────────────────────

TRICKY_ZONE = """$TTL 1h
$ORIGIN example.com.
; primary zone for example.com
example.com. 7200 IN SOA ns1.example.com. host\\.master.example.com. (
        2026010105 ; serial
        3600 900 604800 300 )
@       IN NS ns1           ; nameserver
        IN NS ns2
ns1     A 10.0.0.1
ns2     300 IN A 10.0.0.2
www     IN 600 A 10.0.0.3
txt     IN TXT "v=spf1 -all; with semicolon" "second part"
mail    IN MX ( 10
                mail.example.com. )
"""


def test_parser_keeps_every_record():
    records, soa = bm.parse_zone_records(TRICKY_ZONE)
    got = [(r["name"], r["type"], r["value"], r["ttl"]) for r in records]
    assert got == [
        ("@", "NS", "ns1", 3600),
        ("@", "NS", "ns2", 3600),          # inherited owner
        ("ns1", "A", "10.0.0.1", 3600),    # no class
        ("ns2", "A", "10.0.0.2", 300),
        ("www", "A", "10.0.0.3", 600),     # class before TTL
        ("txt", "TXT", '"v=spf1 -all; with semicolon" "second part"', 3600),
        ("mail", "MX", "10 mail.example.com.", 3600),  # multi-line
    ]
    assert soa["serial"] == 2026010105
    assert soa["primary_ns"] == "ns1.example.com."
    assert soa["rname"] == "host\\.master.example.com."
    assert soa["ttl"] == 7200
    assert soa["minimum"] == "300"


@pytest.mark.parametrize("current", [None, 1, 2000010100])
def test_next_serial_moves_to_today(current):
    import time
    today = int(time.strftime("%Y%m%d")) * 100
    assert bm._next_serial(current) == today


def test_next_serial_increments_when_already_ahead():
    import time
    today = int(time.strftime("%Y%m%d")) * 100
    assert bm._next_serial(today + 5) == today + 6


@pytest.fixture()
def zone_env(monkeypatch, tmp_path):
    path = tmp_path / "db.example.com"
    path.write_text(TRICKY_ZONE)
    monkeypatch.setattr(bm, "get_zone_path", lambda name: str(path))
    monkeypatch.setattr(bm, "validate_zone_body", lambda name, body: {"valid": True, "output": "", "error": ""})
    monkeypatch.setattr(bm, "_write_file", lambda p, c: open(p, "w", newline="").write(c))
    monkeypatch.setattr(bm, "_chown_zone", lambda p: None)
    env = _ZoneEnv(path)
    monkeypatch.setattr(bm, "rndc", lambda *a: env.reloads.append(a) or "ok")
    return env


class _ZoneEnv:
    def __init__(self, path):
        self.path, self.reloads = path, []

    def read_text(self):
        return self.path.read_text()

    def write_text(self, text):
        self.path.write_text(text)


def _serial(text):
    return bm.parse_zone_records(text)[1]["serial"]


def test_add_record_appends_and_keeps_everything(zone_env):
    bm.add_record("example.com", "api", "A", "10.0.0.9", ttl=120)
    text = zone_env.read_text()
    assert "; primary zone for example.com" in text   # comments kept
    assert "; nameserver" in text
    assert text.rstrip().endswith("api\t120\tIN\tA\t10.0.0.9")
    records, _ = bm.parse_zone_records(text)
    assert len(records) == 8
    assert _serial(text) > 2026010105
    assert zone_env.reloads


def test_add_record_omits_ttl_equal_to_default(zone_env):
    bm.add_record("example.com", "api", "A", "10.0.0.9", ttl=3600)
    assert zone_env.read_text().rstrip().endswith("api\tIN\tA\t10.0.0.9")


def test_remove_record_keeps_inherited_owner(zone_env):
    bm.remove_record("example.com", 0)  # "@ IN NS ns1"; next line inherits "@"
    records, _ = bm.parse_zone_records(zone_env.read_text())
    assert [(r["name"], r["value"]) for r in records[:2]] == [("@", "ns2"), ("ns1", "10.0.0.1")]
    assert len(records) == 6
    assert "; primary zone for example.com" in zone_env.read_text()


def test_update_records_keeps_ttls_and_soa_timers(zone_env):
    records, _ = bm.parse_zone_records(zone_env.read_text())
    bm.update_zone_records("example.com", records)
    text = zone_env.read_text()
    new_records, soa = bm.parse_zone_records(text)
    assert [(r["name"], r["type"], r["value"], r["ttl"]) for r in new_records] == \
           [(r["name"], r["type"], r["value"], r["ttl"]) for r in records]
    assert "$TTL 3600" in text
    assert soa["minimum"] == "300" and soa["ttl"] == 7200
    assert soa["rname"] == "host\\.master.example.com."
    assert soa["serial"] > 2026010105


def test_invalid_zone_is_not_written(zone_env, monkeypatch):
    monkeypatch.setattr(bm, "validate_zone_body",
                        lambda name, body: {"valid": False, "output": "", "error": "bad record"})
    before = zone_env.read_text()
    with pytest.raises(RuntimeError, match="nothing was saved"):
        bm.add_record("example.com", "x", "A", "not-an-ip")
    assert zone_env.read_text() == before
    assert not zone_env.reloads


@pytest.mark.parametrize("extra", ["$INCLUDE other.zone\n", "$ORIGIN sub.example.com.\nfoo IN A 1.1.1.1\n",
                                   "$GENERATE 1-5 host$ A 10.0.0.$\n"])
def test_structured_edit_refuses_unsupported_files(zone_env, extra):
    zone_env.write_text(TRICKY_ZONE + extra)
    before = zone_env.read_text()
    with pytest.raises(RuntimeError, match="raw zone file editor"):
        bm.add_record("example.com", "x", "A", "1.2.3.4")
    assert zone_env.read_text() == before
    assert bm.zone_edit_status(before, "example.com")["structured_edit"] is False


def test_records_with_newlines_are_rejected(zone_env):
    with pytest.raises(RuntimeError, match="single non-empty line"):
        bm.add_record("example.com", "x", "TXT", '"a"\nevil IN A 6.6.6.6')


def test_raw_save_bumps_unchanged_serial(zone_env):
    bm.write_zone_file("example.com", TRICKY_ZONE.replace("10.0.0.3", "10.0.0.33"))
    text = zone_env.read_text()
    assert "10.0.0.33" in text and _serial(text) > 2026010105


def test_raw_save_keeps_a_raised_serial(zone_env):
    bm.write_zone_file("example.com", TRICKY_ZONE.replace("2026010105", "4000000000"))
    assert _serial(zone_env.read_text()) == 4000000000


# ── Brace-aware named.conf handling (issue 5) ──────────────────────────────

NESTED_CONF = """// zone "fake.com" { type master; };   <- a comment, not a zone
zone "a.com" {
    type master;
    allow-transfer { 10.0.0.1; 10.0.0.2; };   # nested braces
    /* also { braces } in a comment */
    file "/etc/bind/zones/db.a.com";
};

zone "b.com" IN {
    type master;
    file "/etc/bind/zones/db.b.com";
};
"""


def test_find_zone_blocks_handles_nesting_and_comments():
    blocks = bm._find_zone_blocks(NESTED_CONF)
    assert [b[0] for b in blocks] == ["a.com", "b.com"]


def test_remove_zone_block_leaves_valid_config():
    new, removed = bm._remove_zone_blocks(NESTED_CONF, "a.com")
    assert removed is not None and "allow-transfer" in removed
    assert "allow-transfer" not in new and "db.a.com" not in new
    assert 'zone "b.com" IN {' in new
    assert new.count("{") == new.count("}")
    assert [b[0] for b in bm._find_zone_blocks(new)] == ["b.com"]


def test_get_zones_reads_file_after_nested_block(monkeypatch, tmp_path):
    local = tmp_path / "named.conf.local"
    local.write_text(NESTED_CONF)
    monkeypatch.setattr(bm, "NAMED_CONF_LOCAL", str(local))
    monkeypatch.setattr(bm, "NAMED_CONF_DEFAULT_ZONES", str(tmp_path / "missing"))
    zones = {z["name"]: z for z in bm.get_zones()}
    assert set(zones) == {"a.com", "b.com"}
    assert zones["a.com"]["file"] == "/etc/bind/zones/db.a.com"
    assert zones["a.com"]["type"] == "master"


# ── Config writes are validated (issue 7) ──────────────────────────────────

def _conf_env(monkeypatch, tmp_path, results):
    conf = tmp_path / "named.conf.local"
    conf.write_text("old\n")
    monkeypatch.setattr(bm, "_write_file", lambda p, c: open(p, "w").write(c))
    seq = iter(results)
    monkeypatch.setattr(bm, "check_config", lambda: next(seq))
    return conf


def test_conf_write_reverted_when_it_breaks_config(monkeypatch, tmp_path):
    conf = _conf_env(monkeypatch, tmp_path, [{"valid": True, "error": ""},
                                             {"valid": False, "error": "syntax error"}])
    with pytest.raises(RuntimeError, match="syntax error"):
        bm.write_conf_file(str(conf), "broken {\n")
    assert conf.read_text() == "old\n"


def test_conf_write_kept_when_config_was_already_failing(monkeypatch, tmp_path):
    conf = _conf_env(monkeypatch, tmp_path, [{"valid": False, "error": "env"},
                                             {"valid": False, "error": "env"}])
    res = bm.write_conf_file(str(conf), "new\n")
    assert conf.read_text() == "new\n"
    assert res["valid"] is False


# ── Restore rollback (issue 6) ─────────────────────────────────────────────

def test_restore_failure_puts_original_files_back(monkeypatch, tmp_path):
    conf = tmp_path / "named.conf"
    conf.write_text("ORIGINAL\n")
    monkeypatch.setattr(bm, "BACKUP_MEMBERS", {"named.conf": str(conf)})
    monkeypatch.setattr(bm, "get_zones", lambda: [])
    monkeypatch.setattr(bm, "_write_file", lambda p, c: open(p, "w").write(c))
    monkeypatch.setattr(bm, "_chown_zone", lambda p: None)
    monkeypatch.setattr(bm, "check_config", lambda: {"valid": False, "error": "syntax error"})

    with pytest.raises(RuntimeError, match="all files were put back"):
        bm.restore_backup(_make_tarball({"bind-config/named.conf": "BROKEN"}))
    assert conf.read_text() == "ORIGINAL\n"


# ── Safe record delete (expect check) ───────────────────────────────────────

def test_remove_record_with_matching_expect_deletes(zone_env):
    bm.remove_record("example.com", 2, expect={"name": "ns1", "type": "a", "value": "10.0.0.1"})
    records, _ = bm.parse_zone_records(zone_env.read_text())
    assert ("ns1", "A") not in [(r["name"], r["type"]) for r in records]


def test_remove_record_refuses_when_zone_changed(zone_env):
    before = zone_env.read_text()
    with pytest.raises(RuntimeError, match="changed since you loaded it"):
        bm.remove_record("example.com", 2, expect={"name": "www", "type": "A", "value": "10.0.0.3"})
    assert zone_env.read_text() == before
    assert not zone_env.reloads
