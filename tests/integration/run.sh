#!/usr/bin/env bash
#
# Integration test: install the full Docker stack (BIND9 + this API) with the
# real install.sh, headless, using an image built from this checkout, then
# drive the API the way the webui portal does: rndc against the BIND
# container, zone and record changes, and DNS answers from the live server.
# Needs Docker (with compose), curl, openssl and python3.
#
# It uses the same names as a real install (containers bind9 / bind9-webui,
# volumes bind9-vol / bind-logs, ports 5000 and 5353), so it refuses to run
# where those exist unless CI=true. Run it on a throwaway machine or in CI:
#
#   tests/integration/run.sh
#   IMAGE=my/tag SKIP_BUILD=1 tests/integration/run.sh

set -euo pipefail
cd "$(dirname "$0")/../.."
SRC="$PWD"

IMAGE="${IMAGE:-bind9-webui:ci}"
BASE="http://127.0.0.1:5000"
API="$BASE/api/v1"
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' app.py)"
ZONE="ci-test.example"

pass() { printf '  ok   %s\n' "$*"; }
# On GitHub Actions, also report a failure as an error annotation: those are
# readable on the run page (and through the API) without downloading logs.
annotate() {
  [ "${GITHUB_ACTIONS:-}" = "true" ] || return 0
  python3 -c 'import sys; t, m = sys.argv[1], sys.argv[2][-3500:]
enc = lambda s: s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
print("::error title=%s::%s" % (enc(t).replace(":", "%3A").replace(",", "%2C"), enc(m)))' "$1" "$2"
}
fail() { printf '  FAIL %s\n' "$*" >&2; annotate "integration test failed" "$*"; exit 1; }
# A command that fails outside fail() (set -e) is reported with its line.
trap 'annotate "integration test failed" "line $LINENO: $BASH_COMMAND"' ERR

if [ "${CI:-}" != "true" ]; then
  if docker volume inspect bind9-vol >/dev/null 2>&1 || docker inspect bind9 >/dev/null 2>&1; then
    fail "a bind9-webui install exists here (bind9-vol / bind9); this test would replace it. Set CI=true to run anyway."
  fi
fi

WORK="$(mktemp -d)"
cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "--- container logs" >&2
    docker logs bind9-webui >&2 2>&1 || true
    docker logs bind9 >&2 2>&1 || true
    annotate "bind9-webui container log" "$(docker logs --tail 40 bind9-webui 2>&1 || echo 'no container')"
    annotate "bind9 container log" "$(docker logs --tail 40 bind9 2>&1 || echo 'no container') (end of log)"
    annotate "named.log and named-checkconf" "$(docker run --rm --entrypoint sh -v bind-logs:/var/log/bind \
      -v bind9-vol:/etc/bind internetsystemsconsortium/bind9:9.18 -c \
      'tail -n 25 /var/log/bind/named.log 2>&1; echo "--- named-checkconf:"; named-checkconf -z /etc/bind/named.conf 2>&1 | tail -n 15' 2>&1)"
    annotate "named -g (foreground, errors to stderr)" "$(docker inspect -f 'cmd={{json .Config.Cmd}} entrypoint={{json .Config.Entrypoint}} user={{.Config.User}}' bind9 2>&1)
$(docker run --rm --entrypoint sh -v bind-logs:/var/log/bind -v bind9-vol:/etc/bind \
      internetsystemsconsortium/bind9:9.18 -c \
      'id bind; ls -ld /etc/bind /etc/bind/zones /var/log/bind /var/cache/bind /run/named 2>&1; ls -l /etc/bind | head -n 20; timeout 8 named -g -u bind -c /etc/bind/named.conf 2>&1 | tail -n 30' 2>&1)"
    annotate "bind9 start command" "$(docker inspect -f 'cmd={{json .Config.Cmd}} entrypoint={{json .Config.Entrypoint}} user={{.Config.User}} image={{.Config.Image}}' bind9 2>&1; docker image inspect -f 'image cmd={{json .Config.Cmd}} entrypoint={{json .Config.Entrypoint}}' internetsystemsconsortium/bind9:9.18 2>&1)"
    annotate "bind9 container started attached" "$(docker inspect -f 'ports={{json .HostConfig.PortBindings}} mounts={{range .Mounts}}{{.Name}}:{{.Destination}}:{{.RW}} {{end}} net={{json .HostConfig.NetworkMode}} caps={{json .HostConfig.CapAdd}}' bind9 2>&1)
$(docker update --restart=no bind9 >/dev/null 2>&1; docker stop -t 2 bind9 >/dev/null 2>&1; timeout 15 docker start -a bind9 2>&1 | tail -n 25; echo "exit=$?")"
    annotate "default.log errors (before the manual run)" "$(docker run --rm --entrypoint sh -v bind-logs:/var/log/bind internetsystemsconsortium/bind9:9.18 -c 'grep -inE "error|fail|couldn|unable|denied|refused|exiting|in use|loading config" /var/log/bind/default.log | tail -n 30' 2>&1)"
    annotate "bind9 image run as compose runs it" "$(timeout 15 docker run --rm -v bind9-vol:/etc/bind -v bind-logs:/var/log/bind internetsystemsconsortium/bind9:9.18 2>&1 | tail -n 25; echo "exit=$?"; docker run --rm --entrypoint sh -v bind-logs:/var/log/bind internetsystemsconsortium/bind9:9.18 -c 'ls -l /var/log/bind; tail -n 15 /var/log/bind/named.log' 2>&1)"
    annotate "containers" "$(docker ps -a --format '{{.Names}} {{.Status}} {{.Networks}}' 2>&1; docker inspect -f '{{.Name}} restarts={{.RestartCount}} exit={{.State.ExitCode}} err={{.State.Error}} oom={{.State.OOMKilled}}' bind9 2>&1)"
  fi
  (cd "$WORK" && docker compose down >/dev/null 2>&1) || true
  docker rm -f bind9 bind9-webui >/dev/null 2>&1 || true
  docker volume rm bind9-vol bind-logs >/dev/null 2>&1 || true
  rm -rf "$WORK"
  exit "$rc"
}
trap cleanup EXIT

# call METHOD PATH [JSON] -> sets CODE and BODY
call() {
  local method="$1" url="$2" body="${3:-}" out
  out="$(mktemp)"
  if [ -n "$body" ]; then
    CODE="$(curl -s -o "$out" -w '%{http_code}' -X "$method" -H "Authorization: Bearer $TOKEN" \
      -H 'Content-Type: application/json' --data "$body" "$url")"
  else
    CODE="$(curl -s -o "$out" -w '%{http_code}' -X "$method" -H "Authorization: Bearer $TOKEN" "$url")"
  fi
  BODY="$(cat "$out")"
  rm -f "$out"
}

# field EXPR: evaluate a Python expression on the JSON body as `d`
field() { python3 -c "import json,sys; d=json.loads(sys.argv[1]); print($1)" "$BODY"; }

expect_code() { [ "$CODE" = "$1" ] || fail "$2: expected HTTP $1, got $CODE: $BODY"; pass "$2"; }

# dig through the API, from the API container to the BIND container
dig_answer() {
  call POST "$API/dig" "{\"q\": \"$1\", \"type\": \"${2:-A}\", \"server\": \"bind9\"}"
  [ "$CODE" = "200" ] || fail "dig $1: HTTP $CODE: $BODY"
  field 'd["data"]["output"]'
}

if [ -z "${SKIP_BUILD:-}" ]; then
  echo "==> Building $IMAGE"
  docker build -q -t "$IMAGE" . >/dev/null
fi

echo "==> Installing the full stack with install.sh (headless)"
# The installer writes docker-compose.yml and .env next to itself: run it
# from a copy so the checkout stays untouched.
cp -a "$SRC/." "$WORK/"
rm -f "$WORK/.env"
(
  cd "$WORK"
  # BIND9_WEBUI_IMAGE makes compose use the image built above; the
  # installer's `docker compose pull` cannot find it in a registry and
  # carries on with the local one.
  export BIND9_MODE=1 BIND9_YES=n BIND9_WEBUI_IMAGE="$IMAGE"
  ./install.sh > "$WORK/install.log" 2>&1
) || { cat "$WORK/install.log" >&2; fail "install.sh failed: $(tail -n 30 "$WORK/install.log")"; }
cat "$WORK/install.log"
TOKEN="$(sed -n 's/^API_TOKEN=//p' "$WORK/.env" | tail -n1)"
[ "${#TOKEN}" -ge 32 ] || fail "install.sh did not write an API token to .env"
pass "install.sh wrote a ${#TOKEN}-character API token"

for _ in $(seq 1 60); do
  curl -fs "$BASE/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fs "$BASE/healthz" >/dev/null || fail "API did not come up"
pass "healthz answers"

echo "==> Auth and identity"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "$API/info")"
expect_code 401 "no token is refused"
call GET "$API/info"
expect_code 200 "info with the token"
[ "$(field 'd["data"]["type"]')" = "bind" ] || fail "info type: $BODY"
[ "$(field 'd["data"]["version"]')" = "$VERSION" ] || fail "info version is not $VERSION: $BODY"
pass "info reports bind $VERSION, API v1"
call GET "$BASE/api/zones"
expect_code 200 "unversioned /api alias still works"

echo "==> rndc against the BIND container"
ok=""
for _ in $(seq 1 30); do
  call GET "$API/status"
  if [ "$CODE" = "200" ]; then ok=1; break; fi
  sleep 1
done
[ -n "$ok" ] || fail "rndc status never succeeded: HTTP $CODE: $BODY"
pass "rndc status works over the control channel"

echo "==> Zones and records on the live server"
call POST "$API/zone" "{\"name\": \"$ZONE\", \"records\": [
  {\"name\": \"@\", \"type\": \"NS\", \"value\": \"ns1.$ZONE.\"},
  {\"name\": \"ns1\", \"type\": \"A\", \"value\": \"192.0.2.53\"},
  {\"name\": \"www\", \"type\": \"A\", \"value\": \"192.0.2.10\"}]}"
expect_code 200 "create zone $ZONE"
call GET "$API/zones"
[ "$(field "any(z['name'] == '$ZONE' for z in d['data'])")" = "True" ] || fail "zone not listed: $BODY"
pass "zone is listed"

answer=""
for _ in $(seq 1 10); do
  answer="$(dig_answer "www.$ZONE")"
  echo "$answer" | grep -q "192.0.2.10" && break
  sleep 1
done
echo "$answer" | grep -q "192.0.2.10" || fail "BIND does not answer www.$ZONE: $answer"
pass "BIND answers www.$ZONE -> 192.0.2.10"

call POST "$API/zone/$ZONE/record" '{"name": "api", "type": "A", "value": "192.0.2.20"}'
expect_code 200 "add a record"
answer=""
for _ in $(seq 1 10); do
  answer="$(dig_answer "api.$ZONE")"
  echo "$answer" | grep -q "192.0.2.20" && break
  sleep 1
done
echo "$answer" | grep -q "192.0.2.20" || fail "new record not served: $answer"
pass "BIND serves the new record after the reload"

if command -v dig >/dev/null 2>&1; then
  dig +short @127.0.0.1 -p "${DNS_PORT:-5353}" "www.$ZONE" A | grep -q "192.0.2.10" \
    || fail "published DNS port does not answer"
  pass "published DNS port answers from the host"
fi

call DELETE "$API/zone/$ZONE"
expect_code 200 "delete the zone"

echo "All bind9-webui integration checks passed."
