<div align="center">

```
 /$$       /$$                 /$$  /$$$$$$                                  /$$                 /$$
| $$      |__/                | $$ /$$__  $$                                | $$                |__/
| $$$$$$$  /$$ /$$$$$$$   /$$$$$$$| $$  \ $$         /$$  /$$  /$$  /$$$$$$ | $$$$$$$  /$$   /$$ /$$
| $$__  $$| $$| $$__  $$ /$$__  $$|  $$$$$$$ /$$$$$$| $$ | $$ | $$ /$$__  $$| $$__  $$| $$  | $$| $$
| $$  \ $$| $$| $$  \ $$| $$  | $$ \____  $$|______/| $$ | $$ | $$| $$$$$$$$| $$  \ $$| $$  | $$| $$
| $$  | $$| $$| $$  | $$| $$  | $$ /$$  \ $$        | $$ | $$ | $$| $$_____/| $$  | $$| $$  | $$| $$
| $$$$$$$/| $$| $$  | $$|  $$$$$$$|  $$$$$$/        |  $$$$$/$$$$/|  $$$$$$$| $$$$$$$/|  $$$$$$/| $$
|_______/ |__/|__/  |__/ \_______/ \______/          \_____/\___/  \_______/|_______/  \______/ |__/
                                                                                                    
                                                                                                    
                                                                                                    
```

### The API backend that powers your BIND9 management dashboard

**A lightweight API service (Flask + the waitress server, nothing else)** that manages BIND9 (`named`) exactly like you do from the shell — zero rebuilding, zero reconfiguration, no database, ~32 MB RAM.

<!-- badges (static, no network lookups) -->
![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white)
![BIND9](https://img.shields.io/badge/BIND9-9.10+-9A3324?logo=processingfoundation&logoColor=white)
![Stack](https://img.shields.io/badge/Flask-Docker-Vanilla%20API-green)
![Docker](https://img.shields.io/badge/Docker-24273D?logo=docker&logoColor=white)
![API](https://img.shields.io/badge/API-only-yellow)
![maintained](https://img.shields.io/badge/maintained-yes-2ea44f)
![PRs](https://img.shields.io/badge/PRs-welcome-2ea44f)

This repo is the **API backend**. The user interface lives in the companion
facade [himalsimkhada/webui](https://github.com/himalsimkhada/webui), which
logs in to this service and proxies its dashboard to the browser. Point the
facade at `bind=http://…:5000` and you get the full BIND9 admin UI.

</div>

---

## Install — one line

Copy-paste this. No cloning: the installer creates a `bind9-webui` folder in
the directory you run it from (`./bind9-webui`), downloads the compose file for
the deployment you pick (saved there as `docker-compose.yml`), then deploys:

```bash
curl -fsSL https://raw.githubusercontent.com/himalsimkhada/bind9-webui/main/install.sh | bash
```

> Not ready yet? `./install.sh --check` does a safe dry run and reports what the
> installer would detect on your machine without changing anything.

---

## Table of Contents

- [Why a BIND9 backend?](#why-a-bind9-backend)
- [Features](#features)
- [Quick start](#quick-start)
- [Requirements](#requirements)
- [Deployment options](#deployment-options)
  - [1. Full Docker stack](#option-1--full-docker-stack)
  - [2. Host BIND + Docker](#option-2--host-bind--docker)
  - [Without Docker](#without-docker)
- [Configuration](#configuration)
- [Security notes](#security-notes)
- [API reference](#api-reference)
- [Development](#development)
- [Project structure](#project-structure)
- [How it works](#how-it-works)
- [License](#license)

---

## Why a BIND9 backend?

BIND9 administration normally means SSH-ing in, remembering `rndc` incantations,
and hand-editing zone files that are easy to get wrong. This project turns those
operations into a **clean HTTP API** — while **touching nothing** about how
BIND runs underneath.

It deals only with the same config files and the same control channel real
admins use (`rndc`, `named-checkconf`, `named-checkzone`). The API serves JSON,
protected by an API token that only the webui portal holds. Your DNS setup
stays yours; the dashboard just makes it pleasant.

---

## Features

| | |
|---|---|
| **Server status** | `/api/status` raw `rndc status` plus `/api/status/structured` (parsed key-values: version, zones, workers, boot time, query logging). |
| **Zone management** | List, create, detail (records + SOA + raw file), edit records, raw zone-file save, delete — full CRUD API. |
| **Add-zone validation** | `/api/zone/preview` builds a zone file client-side (Simple wizard) and `/api/zone` validates raw bodies with `named-checkzone` before writing. |
| **Record operations** | Add single records, delete by index, or bulk-update a zone's records. Adding and deleting edit the file in place, so comments and formatting are kept; every change bumps the SOA serial (`YYYYMMDDnn`). Zones using `$INCLUDE`, `$GENERATE` or more than one `$ORIGIN` are refused by the record editor (`structured_edit: false` in the zone detail) and must be edited in the raw editor. |
| **Host Mapper** | `/api/map-hosts` turns `IP host1 host2 …` lines into A records (AAAA for IPv6) across matching zones, with duplicate / missing-zone reporting. Each zone is saved and reloaded once per batch. |
| **Source control** | Move zones (`/api/zone/<name>/source`) between `named.conf.local` and `named.conf.default-zones`; the API respects the protected flag on built-in system zones. |
| **Config editor** | Read/write `named.conf`, `named.conf.options`, `named.conf.local`, `named.conf.default-zones` with full comment preservation. |
| **Validation** | Every zone change is checked with `named-checkzone` before it is written; config saves are rolled back if they make `named-checkconf` fail. Also available on demand. |
| **Backup & restore** | Gzipped tarball of all config + zones (+ rndc key); validated restore with a hard config gate (any failure puts every file back) and zone issues downgraded to warnings. |
| **DNS lookup (Dig)** | `dig` from the API against the managed BIND. |
| **Log viewer** | BIND log tail with line-count control and text filtering. |
| **rndc controls** | `reload`, `flush`, `stats`, `querylog` toggle. |
| **Probes & metrics** | `/healthz`, `/readyz` for the facade's health checks and `/metrics` (Prometheus text) for the dashboard metrics tiles. |
| **Access protection** | A per-service API token (`API_TOKEN`) that only the webui portal holds and sends as `Authorization: Bearer`. No human login here: people log in to the portal, which sends the acting user in `X-Webui-User` so this service logs who made each change. |
| **Feather-light** | Flask (served by waitress) + stdlib tools. No build step, no Node.js, no database — ~32 MB RAM. |

---

## Quick start

Install in one command — the installer creates `./bind9-webui` in the directory
you run it from and saves the compose file (of the mode you pick) there as
`docker-compose.yml`, no repo clone:

```bash
curl -fsSL https://raw.githubusercontent.com/himalsimkhada/bind9-webui/main/install.sh | bash
```

Headless/scripted runs (no terminal) can skip the prompts with env vars —
`BIND9_MODE` (1 or 2), `TARGET_DIR` (default: `./bind9-webui`), and optionally
`API_TOKEN` (default: generated, and kept on re-runs):

```bash
BIND9_MODE=1 \
  curl -fsSL https://raw.githubusercontent.com/himalsimkhada/bind9-webui/main/install.sh | bash
```

Or clone and run directly:

```bash
git clone https://github.com/himalsimkhada/bind9-webui.git
cd bind9-webui
./install.sh
```

You'll be asked which deployment you want:

```
  1) Full Docker stack   - BIND9 and the API both in containers
  2) Host BIND + Docker  - API container managing BIND on this machine
```

The API ends up on **port 5000**. To get the dashboard, point the
[webui facade](https://github.com/himalsimkhada/webui) at
`bind=http://<this-host>:5000` and open the facade (default `http://localhost:8080`).

> **Dry run first:** `./install.sh --check` reports what the installer detects
> on your machine (distro, BIND config dir, log dir, rndc key, installed
> dependencies) without changing a thing.
>
> **Dashboard included:** the installer detects when the companion webui admin
> facade ([himalsimkhada/webui](https://github.com/himalsimkhada/webui)) is not
> running and offers to install it for you — the portal hosts the dashboard UI,
> while this service stays API-only.

---

## Requirements

- Linux with Docker and the compose plugin (the installer offers to install them)
- **Full Docker stack:** nothing else — BIND runs in its own container
- **Host BIND + Docker:** BIND9 installed on the host
  (`apt install bind9 bind9-dnsutils` / `dnf install bind bind-utils`)
- `sudo` access (for `rndc` and named config files)

Supported distros: Debian/Ubuntu (apt), RHEL/Fedora (dnf), Arch (pacman).

---

## Deployment options

The API runs against **either** a bare-metal BIND or a BIND container,
**without code changes** — it talks to `named` through whichever transport you configure:

- **Local (bare-metal):** plain `rndc` against the local `named` (its default control channel, `127.0.0.1:953`), reading/writing `/etc/bind/`.
- **Remote (container or host over network):** `rndc -s <host> -p <port>` over TCP with a shared `rndc.key` (`RNDC_HOST` / `RNDC_PORT`).

| Option | What runs where | When to pick it |
|---|---|---|
| **1. Full Docker stack** | BIND9 + API, two containers | You want zero DNS tooling on the host |
| **2. Host BIND + Docker** | API in a container, BIND on the host | You keep your existing BIND, backend stays containerized |

### Option 1 — Full Docker stack

Two containers, one command: the official `internetsystemsconsortium/bind9` image and this project's API (port 5000). Both mount the same named volume `bind9-vol` at `/etc/bind` (the whole BIND config in one place); on first install, `install.sh` seeds it from `./docker/bind/` (and creates the shared `/etc/bind/zones` for user zones). The API drives BIND over `rndc -s bind9 -p 953`; logs live in the `bind-logs` named volume at `/var/log/bind`.

> **Ports:** DNS is published on host port **5353** on all interfaces
> (TCP/UDP, mapped to the container's 53), so it never collides with
> systemd-resolved on 53. rndc is published on **127.0.0.1:9353** only.
> To serve DNS on the standard port, set `DNS_PORT=53` in `.env` (or run the
> installer with `DNS_PORT=53`); the installer keeps the value on re-runs, so
> there is no need to edit `docker-compose.yml`.

```bash
docker compose -f docker-compose.yml up -d
```

> **rndc key:** `install.sh` generates a unique `rndc.key` inside `bind9-vol`
> on every install; no key ships in the repo. Older releases committed a
> shared key; re-running `install.sh` detects it and replaces it, and also
> restricts the rndc `controls` allow-list to loopback + private networks.

### Option 2 — Host BIND + Docker
Run only the API image and point it at BIND that already runs on the host (or elsewhere). The compose file mounts the host's `/etc/bind` into the container and manages `named` over the rndc TCP channel:

```bash
./install.sh     # choose 2) Host BIND + Docker
```

The installer detects your OS and BIND config dir (`/etc/bind` on Debian/Ubuntu, `/etc/named` on RHEL/Arch), verifies BIND, adds a **restricted** rndc `controls` block, adds a file logging channel, writes `.env`, then `docker compose up -d`. Manually:

```bash
cp .env.example .env
# edit .env: set API_TOKEN (openssl rand -hex 32; paste the same value into the
# portal's Services page); RNDC_HOST defaults to host.docker.internal
chmod 600 .env
docker compose up -d
```

The compose file adds `extra_hosts: host.docker.internal → host-gateway`, so the container finds the Docker host automatically. If your Docker doesn't support `host-gateway`, set `RNDC_HOST` in `.env` to the host's LAN IP or the compose gateway.

> **TCP 953 is required** — a container can't reach the host's local rndc UNIX
> socket. If your `named.conf` doesn't expose it, add a **restricted** block
> (never `allow { any; }`):
> ```
> controls { inet 0.0.0.0 port 953 allow { 127.0.0.1; ::1; 172.16.0.0/12; } keys { "rndc-key"; }; };
> ```
> then `sudo systemctl restart named`. Also make sure the mounted `/etc/bind`
> contains the matching `rndc.key`. The `172.16.0.0/12` covers Docker's default
> bridge/compose subnetworks — tighten it if you prefer.

For the **Logs** tab to have content, have the host BIND write a file so the mounted `/var/log/bind` has a log to tail (`named.conf.options`):

```
logging {
    channel bind_webui_file { file "/var/log/bind/named.log" versions 3 size 5m; severity info; };
    category default { bind_webui_file; };
    category queries { bind_webui_file; };
};
```

### Without Docker

The installer only sets up the two Docker modes. To run the API straight on a
BIND host, use a venv and the bundled unit file (replace `__DIR__` with the
checkout path; it reads `/etc/bind9-webui.env`):

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
printf 'API_TOKEN=%s\n' "$(openssl rand -hex 32)" | sudo tee /etc/bind9-webui.env   # paste this token into the portal
sudo chmod 600 /etc/bind9-webui.env
sed "s|__DIR__|$PWD|g" bind9-webui.service | sudo tee /etc/systemd/system/bind9-webui.service
sudo systemctl daemon-reload && sudo systemctl enable --now bind9-webui
```

---

## Configuration

All container settings live in `.env` (see `.env.example`); bare-metal uses environment variables or the systemd `EnvironmentFile`:

| Variable | Default | Purpose |
|----------|---------|---------|
| `BIND_CONF_DIR` | `/etc/bind` | Directory with `named.conf*.local/.default-zones/options` |
| `ZONE_DIR` | `$BIND_CONF_DIR` | Where zone data files (`db.<zone>`) are written |
| `ZONE_OWNER` | *(empty)* | `user:group` to chown new zone files to (e.g. `bind:bind` in Docker) |
| `RNDC_HOST` | *(empty → local socket)* | Hostname/IP of a remote `named` over TCP (e.g. `bind9`) |
| `RNDC_PORT` | `953` | rndc TCP port when `RNDC_HOST` is set |
| `RNDC_KEY` | `$BIND_CONF_DIR/rndc.key` | rndc key file path |
| `LOG_FILE` | *(auto)* | Path to a BIND log file to tail (containers) instead of `journalctl` |
| `API_TOKEN` | *(empty = API refuses requests)* | Bearer token the webui portal sends; at least 32 characters. Paste the same value into the portal's Services page. |
| `ALLOW_NO_AUTH` | `false` | Set to `true` to run without a token on purpose (trusted networks only) |
| `MAX_UPLOAD_MB` | `32` | Largest request body accepted (restore uploads); bigger ones get a 413 |
| `BIND9_WEBUI_PORT` | `5000` | API listen port (inside the container; compose publishes it as `WEBUI_PORT`) |
| `LISTEN_HOST` | `0.0.0.0` | Address the server listens on (`127.0.0.1` = this machine only) |
| `THREADS` | `8` | Worker threads of the waitress server (one process; requests run in parallel) |
| `RESTORE_MAX_MB` / `RESTORE_MAX_FILES` | `200` / `5000` | Limits on what a restore may unpack (gzip-bomb guard) |
| `SERVICE_NAME` | `bind9-webui` | Label on exported metrics |

> **Access protection:** every request except `/`, `/healthz` and `/readyz`
> must carry `Authorization: Bearer <API_TOKEN>`. The installer generates the
> token (and keeps it on re-runs) and prints it; paste it into this service's
> entry on the webui portal's Services page. If `API_TOKEN` is empty or shorter
> than 32 characters, every API call returns 503 until you fix it (or set
> `ALLOW_NO_AUTH=true`, with no token, to run without authentication on purpose).

---

## Security notes

- **Firewall the API port.** Port 5000 is published on every interface by
  default. Allow only the machine running the webui facade. Anyone who gets in
  controls your DNS.
- Authentication is a per-service bearer token (`API_TOKEN`, 32+ characters, compared in constant time). Only the webui portal holds it; there is no password login, no session and no user database here. A leaked token unlocks only this service: rotate it by changing `API_TOKEN` and the portal's entry.
- The token travels in a header over plain HTTP. When the portal is on another machine, put TLS in front of port 5000 or keep the traffic on a private network.
- rndc control channel is locked to loopback + private Docker subnets when the installer configures TCP.
- The Docker BIND config answers its own zones for anyone but only recurses for loopback and private networks (`allow-recursion` / `allow-query-cache`), so it is not an open resolver. `install.sh` adds this to existing installs. If clients reach the server from other ranges (e.g. a VPN on `100.64.0.0/10`), add them to both lists in `named.conf.options`.
- Restore writes go through the same validation gates BIND itself uses (`named-checkconf` / `named-checkzone`).
- `/healthz` and `/readyz` are open (probes); `/metrics` and every `/api/*` endpoint require auth.
- No command runs through a shell; zone file paths are confined to the BIND directories (`BIND_CONF_DIR`, `ZONE_DIR`, `/var/cache/bind`, `/var/lib/bind`, `/var/named`), and zone names, restore archive names and `dig` arguments are validated.
- Served by **waitress** (a production WSGI server), not Flask's development server. Changes run one at a time (a second save waits for the first, up to 60 s) so two edits to the same zone can't overwrite each other; reads run in parallel.
- No build step, no runtime downloads, no telemetry, no analytics.

---

## API reference

Every endpoint except `/`, `/healthz` and `/readyz` requires `Authorization: Bearer <API_TOKEN>`:

```bash
curl -H "Authorization: Bearer $API_TOKEN" http://127.0.0.1:5000/api/v1/zones
```

The API is versioned: the endpoints below are served under `/api/v1/...`
(for example `/api/v1/zones`). The unversioned `/api/...` paths are an alias
of v1, kept for existing scripts. `GET /api/v1/info` reports the service's
version, API version and capabilities.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/info` | Service type, version, API version and capabilities (the portal checks it; also verifies the token) |
| GET | `/api/status` | BIND9 server status (raw) |
| GET | `/api/status/structured` | Server status (parsed key-value) |
| GET | `/api/zones` | List all zones |
| GET | `/api/zone/<name>` | Zone detail + records + path + source |
| POST | `/api/zone` | Create zone (simple records or raw validated body) |
| POST | `/api/zone/preview` | Build a zone file for the wizard preview |
| DELETE | `/api/zone/<name>` | Delete zone |
| PUT | `/api/zone/<name>/file` | Update raw zone file |
| PUT | `/api/zone/<name>/records` | Bulk-update records |
| POST | `/api/zone/<name>/record` | Add record |
| DELETE | `/api/zone/<name>/record/<idx>` | Remove record |
| POST | `/api/zone/<name>/source` | Move zone between config files |
| POST | `/api/map-hosts` | Bulk-create A/AAAA records from `IP host...` lines |
| GET | `/api/config/files` | List editable config files |
| GET | `/api/config/file/<name>` | Read config file |
| PUT | `/api/config/file/<name>` | Update config file |
| GET | `/api/config/check` | Run `named-checkconf` |
| GET | `/api/zone/<name>/check` | Run `named-checkzone` |
| GET | `/api/logs` | Query named logs |
| GET | `/api/backup` | Download config+zone tarball (gzip) |
| POST | `/api/restore` | Upload + validated restore |
| POST | `/api/dig` | Look up a name (`q`, `type`, `server`) |
| POST | `/api/control/reload` | rndc reload |
| POST | `/api/control/flush` | rndc flush |
| POST | `/api/control/stats` | rndc stats |
| POST | `/api/control/querylog` | Toggle query logging |
| GET | `/healthz` `/readyz` | Probes (open) |
| GET | `/metrics` | Prometheus metrics (auth-gated) |

---

## Development

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt   # app dependencies + pytest + ruff

pytest                      # full suite, no BIND required (rndc binary faked)
ruff check .                # lint (CI fails on findings)
shellcheck -S warning install.sh tests/integration/*.sh
tests/integration/run.sh  # install the full stack with install.sh, test against live BIND
                          # (needs Docker; refuses to run where a real install exists)
```

The suite covers token auth, backup/restore, dig, the add-zone wizard
(preview + raw validation), config file CRUD, and the metrics/health probes.

**CI** (GitHub Actions, every push and PR) runs ruff and shellcheck, the test
suite on Python 3.10, 3.12 and 3.13, and the integration test.

**Dependencies** are pinned in `requirements.txt`, generated from
`requirements.in` (`uv pip compile --python-version 3.10 requirements.in -o requirements.txt`).
Dependabot opens weekly update PRs for Python packages, GitHub Actions and the
Docker base image.

### Releasing

1. Set `VERSION` in `app.py` (e.g. `2.1.0`) and commit.
2. Tag and push: `git tag -a v2.1.0 -m v2.1.0 && git push origin v2.1.0`.

The *Release* workflow checks that the tag matches `VERSION`, runs CI, builds
the image for `linux/amd64` and `linux/arm64`, pushes it to
`ghcr.io/himalsimkhada/bind9-webui` as `2.1.0`, `2.1`, `2` and `latest`, and
creates the GitHub release with generated notes. A tag like `v2.1.0-rc.1`
publishes only that tag and marks the release as a pre-release.
---

## Project structure

```
bind9-webui/
├── app.py                  # Flask API — routes + auth + probes (no HTML)
├── bind_manager.py         # rndc commands + zone/config file parsing
├── metrics.py              # /healthz, /readyz, /metrics (Prometheus text)
├── tests/                  # pytest suite
├── requirements.txt        # flask
├── Dockerfile              # Container image (API only)
├── docker-compose.yml      # API container managing host/remote BIND over TCP rndc
├── docker-compose-w-bind9.yml  # Full stack: BIND9 container + API
├── docker/bind/            # Starter BIND config seeded into bind9-vol (rndc.key is generated at install)
├── install.sh              # one-shot installer (fetch-based, --check safe)
└── bind9-webui.service     # Systemd unit for running without Docker
```

## How it works

The API talks to BIND through the exact same tools an admin does:

- **`rndc`** — server control (status, reload, flush, stats, querylog); the local default channel on bare metal, `-s <host> -p <port>` toward a container/remote BIND
- **Config files** — reads/writes `named.conf.local`, zone files under `/etc/bind` (or `/etc/named`)
- **`named-checkconf` / `named-checkzone`** — validation before writes land
- **`journalctl` / log file** — log viewing (containers tail `LOG_FILE`)

Transport is chosen from the environment: with `RNDC_HOST` unset it talks to the
local `named`; set (as in the containers) it uses that host over TCP. No database. No magic.
The **[webui facade](https://github.com/himalsimkhada/webui)** holds this API's
token (sent as `Authorization: Bearer`), proxies every dashboard call, and
renders the BIND9 management UI in the browser.

---

<div align="center">

**Poke around, file an issue, open a PR — feedback welcome.**

</div>

## License

MIT