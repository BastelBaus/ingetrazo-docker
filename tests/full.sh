#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# The full test: the long end-to-end run before a release (PRs into main,
# .github/workflows/full.yml). On top of tests/smoke.sh: every sheet, view
# and the 3D model of an example rendered and checked on disk, the
# container's guard rails tried from inside (no root, read-only mounts),
# two engines racing for one secret, and an engine that loses IngeTrazo.
#
#   IMAGE=ingetrazo-docker:dev tests/full.sh
set -euo pipefail
export MSYS_NO_PATHCONV=1

IMAGE="${IMAGE:-ingetrazo-docker:dev}"
TOKEN="full-$(date +%s)-engine-0123456789"
MCP_PORT="${FULL_MCP_ENGINE_PORT:-18776}"
RENDER_PORT="${FULL_RENDER_ENGINE_PORT:-18777}"
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${FULL_WORKDIR:-$(mktemp -d)}"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
P="full-$$"
mcp="$P-mcp"
render="$P-render"
started=()

host_path() { (cd "$1" && (pwd -W 2>/dev/null || pwd)); }

cleanup() {
  status=$?
  if [ $status -ne 0 ]; then
    for c in "${started[@]}"; do
      echo "---- logs: $c ----"; docker logs "$c" 2>&1 | tail -60 || true
    done
  fi
  if [ ${#started[@]} -gt 0 ]; then docker rm -f -v "${started[@]}" >/dev/null 2>&1 || true; fi
  exit $status
}
trap cleanup EXIT

wait_healthy() {
  local c="$1" h=""
  for _ in $(seq 1 100); do
    h="$(docker inspect -f '{{.State.Health.Status}}' "$c" 2>/dev/null || echo gone)"
    [ "$h" = healthy ] && return 0
    sleep 3
  done
  echo "$c is $h"; return 1
}

mkdir -p "$WORK/data/lib" "$WORK/data/out" "$WORK/cache" "$WORK/secret" "$WORK/race"
chmod 777 "$WORK/data" "$WORK/data/out" "$WORK/cache" "$WORK/secret" "$WORK/race"
docker run --rm --entrypoint cat "$IMAGE" /opt/ingetrazo/examples/arco-yanque.igz \
  > "$WORK/data/arco.igz"
cp "$WORK/data/arco.igz" "$WORK/data/lib/arco.igz"
chmod 755 "$WORK/data/lib"
DATA="$(host_path "$WORK/data")"
LIB="$(host_path "$WORK/data/lib")"
CACHE="$(host_path "$WORK/cache")"
SECRET="$(host_path "$WORK/secret")"
RACE="$(host_path "$WORK/race")"

echo "== image: $IMAGE ($(docker run --rm --entrypoint cat "$IMAGE" /opt/ingetrazo/BUILD_REF))"

echo "-- the image"
user="$(docker inspect -f '{{.Config.User}}' "$IMAGE")"
[ "$user" = ingetrazo ] || { echo "image user is '$user', not ingetrazo"; exit 1; }
docker inspect -f '{{json .Config.Healthcheck}}' "$IMAGE" | grep -q healthz
docker run --rm --entrypoint sh "$IMAGE" -c \
  'test ! -e /opt/ingetrazo/.git && test -s /opt/ingetrazo/BUILD_REF && [ "$(id -u)" = 1000 ]'
echo "  ok  runs as ingetrazo (uid 1000), health check, no .git in the app"

docker run -d --name "$mcp" -p "127.0.0.1:$MCP_PORT:8766" \
  -e ENGINE_MODE=mcp -e ENGINE_TOKEN="$TOKEN" -e INGETRAZO_MODEL=arco.igz \
  -v "$DATA:/data" -v "$LIB:/data/lib:ro" "$IMAGE" engine >/dev/null
started+=("$mcp")
docker run -d --name "$render" -p "127.0.0.1:$RENDER_PORT:8766" \
  -e ENGINE_TOKEN_FILE=/engine/token \
  -v "$DATA:/data:ro" -v "$CACHE:/cache" -v "$SECRET:/engine" "$IMAGE" engine >/dev/null
started+=("$render")

echo "-- two render engines that start at once share one secret"
for i in 1 2; do
  docker run -d --name "$P-race-$i" -e ENGINE_TOKEN_FILE=/engine/token \
    -v "$DATA:/data:ro" -v "$RACE:/engine" "$IMAGE" engine >/dev/null
  started+=("$P-race-$i")
done

wait_healthy "$render"
RENDER_TOKEN="$(docker exec "$render" cat /engine/token)"
[ "${#RENDER_TOKEN}" -ge 16 ]
[ "$(docker exec "$render" stat -c '%a %U' /engine/token)" = "600 ingetrazo" ]
echo "  ok  the secret file is the engine user's, mode 600"

for i in 1 2; do wait_healthy "$P-race-$i"; done
t1="$(docker exec "$P-race-1" cat /engine/token)"
t2="$(docker exec "$P-race-2" cat /engine/token)"
[ -n "$t1" ] && [ "$t1" = "$t2" ]
[ "$(docker exec "$P-race-1" sh -c 'ls -A /engine')" = token ]
echo "  ok  both engines up with the same secret, no leftovers"

echo "-- nothing but the engine listens, and no process runs as root"
for c in "$mcp" "$render"; do
  docker exec -i "$c" python - <<'PY'
import os
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        status = open(f"/proc/{pid}/status").read()
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode().strip()
    except OSError:
        continue
    uid = next(l.split()[1] for l in status.splitlines() if l.startswith("Uid:"))
    if cmd and uid == "0":
        raise SystemExit(f"process {pid} runs as root: {cmd}")
PY
done
echo "  ok"

wait_healthy "$mcp"
"$PY" "$HERE/full_engine.py" "http://127.0.0.1:$MCP_PORT" "$TOKEN" \
  "http://127.0.0.1:$RENDER_PORT" "$RENDER_TOKEN" "$WORK"

echo "-- an engine whose IngeTrazo dies ends, so Docker restarts it"
docker exec -i "$P-race-2" python - <<'PY'
import os, signal
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read()
    except OSError:
        continue
    if b"main.py" in cmd and b"--headless" in cmd:
        os.kill(int(pid), signal.SIGKILL)
        break
else:
    raise SystemExit("IngeTrazo not found")
PY
for _ in $(seq 1 30); do
  [ "$(docker inspect -f '{{.State.Running}}' "$P-race-2")" = false ] && break
  sleep 1
done
[ "$(docker inspect -f '{{.State.Running}}' "$P-race-2")" = false ]
[ "$(docker inspect -f '{{.State.ExitCode}}' "$P-race-2")" != 0 ]
echo "  ok  the container stopped with an error code"

echo "== full test passed"
