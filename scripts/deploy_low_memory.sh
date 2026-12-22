#!/usr/bin/env bash
# Low-memory recovery/deploy for the Private Line control plane.
# Safe order: DB -> ADMIN -> migrations -> BOT -> NGINX.
# Existing healthy DB is never recreated/restarted.
set -Eeuo pipefail
cd "$(dirname "$0")/.."

# docker-compose uses a long bind mount with create_host_path=false for the
# HTTPS relay. Create its private runtime directory before validating or
# starting services on a fresh install and on older checkouts.
mkdir -p data/vpn_relay
chmod 700 data/vpn_relay

# Never let Docker recreate containers from a damaged/partial checkout.
bash scripts/validate_install_layout.sh

fail() {
  echo "FAIL: $*" >&2
  echo "--- admin/nginx/db status ---" >&2
  docker compose ps -a db admin bot nginx >&2 || true
  echo "--- recent admin/nginx errors ---" >&2
  docker compose logs --tail=12 admin nginx 2>&1 |     sed -E       -e 's/[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}/[UUID]/g'       -e 's/(password|token|secret|privateKey)[=:][^[:space:]]+/\1=[REDACTED]/Ig'       -e 's@vless://[^[:space:]<]+@[VLESS_REDACTED]@g' >&2 || true
  exit 2
}

wait_http() {
  local url="$1"
  local tries="${2:-45}"
  for _ in $(seq 1 "$tries"); do
    if curl -q -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

start_existing_or_create() {
  local svc="$1"
  local cid
  cid="$(docker compose ps -a -q "$svc" 2>/dev/null || true)"
  if [[ -n "$cid" ]]; then
    if [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || true)" != "true" ]]; then
      docker start "$cid" >/dev/null
    fi
  else
    docker compose up -d --no-deps "$svc"
  fi
}

[[ -f docker-compose.yml ]] || fail "docker-compose.yml missing"
[[ -f .env ]] || fail ".env missing"

for key in BOT_TOKEN ADMIN_CHAT_ID ENCRYPTION_KEY SECRET_KEY; do
  grep -qE "^${key}=.+" .env || fail "${key} is missing in .env"
done

echo "[1/8] Static checks..."
python3 - <<'PY'
import ast
from pathlib import Path
for root in ("app","admin","bot","scheduler","health_monitor"):
    base = Path(root)
    if not base.exists():
        continue
    for p in base.rglob("*.py"):
        ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
for p in Path("chrome_client/native").rglob("*.py"):
    ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
import json
json.loads(Path("chrome_client/extension/manifest.json").read_text(encoding="utf-8"))
print("PASS: Python syntax and Chrome extension manifest")
PY
docker compose config -q

echo "[2/8] Free RAM, disk and optional monitoring..."
docker stop private-line-grafana-1 private-line-prometheus-1 private-line-alertmanager-1 private-line-node-exporter-1 >/dev/null 2>&1 || true
rm -rf windows_native/out-client windows_native/out-installer windows_native/PrivateLine.Client/bin windows_native/PrivateLine.Client/obj windows_native/PrivateLine.Installer/bin windows_native/PrivateLine.Installer/obj windows_native/PrivateLine.Installer/Payload/PrivateLine.exe windows_native/PrivateLine.Installer/Payload/xray.exe
# Keep dependency layers on routine updates. Reclaim build cache only when
# disk pressure would prevent the deployment; never prune data volumes.
if (( $(df -Pm . | awk 'NR==2 {print $4}') < 1200 )); then
  docker builder prune -af >/dev/null 2>&1 || true
  docker image prune -af >/dev/null 2>&1 || true
fi
# Reclaim only bounded, regenerable host caches. Never prune Docker volumes,
# delete PostgreSQL data, or truncate live Docker container logs.
if command -v journalctl >/dev/null 2>&1; then
  journalctl --vacuum-size=80M >/dev/null 2>&1 || true
fi
if command -v apt-get >/dev/null 2>&1; then
  apt-get clean >/dev/null 2>&1 || true
fi
# Previous failed Windows builds can leave large NuGet and SDK intermediate
# files. The published installer in data/windows_dist is deliberately kept.
rm -rf windows_native/PrivateLine.Client/.vs \
       windows_native/PrivateLine.Installer/.vs \
       windows_native/obj windows_native/bin >/dev/null 2>&1 || true
AVAILABLE_KB="$(awk '/MemAvailable/ {print $2}' /proc/meminfo)"
(( AVAILABLE_KB >= 140000 )) || fail "less than ~137 MiB available RAM"
FREE_MB="$(df -Pm . | awk 'NR==2 {print $4}')"
echo "Free disk before build: ${FREE_MB} MiB"
# Building the .NET SDK image on a 416 MiB disk would jeopardize
# PostgreSQL and VPN services. Fail safely before touching running apps.
if (( FREE_MB < 1200 )); then
  echo "Disk capacity diagnostics (no volumes or running containers removed):" >&2
  df -h . /var/lib/docker 2>/dev/null >&2 || true
  docker system df 2>/dev/null >&2 || true
  fail "only ${FREE_MB} MiB free; need 1200 MiB for safe app rebuild. Expand the VPS disk or clear known disposable data; production data/volumes untouched"
fi

echo "[3/8] Database..."
start_existing_or_create db
for _ in $(seq 1 45); do
  if docker compose exec -T db pg_isready -U privateline -d privateline >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
docker compose exec -T db pg_isready -U privateline -d privateline >/dev/null 2>&1   || fail "PostgreSQL is not ready"

echo "[4/8] TLS identity + native Windows installer + immutable application runtime..."
bash scripts/ensure_control_plane_tls.sh || fail "control-plane HTTPS identity setup failed"

WINDOWS_SOURCE_HASH="$(
    find windows_native -type f \
      ! -path '*/bin/*' ! -path '*/obj/*' \
      ! -path '*/out-client/*' ! -path '*/out-installer/*' \
      ! -path '*/Payload/*.exe' -print0 2>/dev/null \
    | sort -z | xargs -0 sha256sum 2>/dev/null | sha256sum | awk '{print $1}'
)"
WINDOWS_HASH_FILE="data/windows_dist/.source.sha256"
WINDOWS_EXE="data/windows_dist/PrivateLineSetup.exe"
WINDOWS_BUILD_NEEDED=true
if [[ -s "$WINDOWS_EXE" && -s "$WINDOWS_HASH_FILE" ]] \
   && [[ "$(cat "$WINDOWS_HASH_FILE")" == "$WINDOWS_SOURCE_HASH" ]] \
   && [[ "$(head -c2 "$WINDOWS_EXE")" == "MZ" ]]; then
  WINDOWS_BUILD_NEEDED=false
fi

# Windows is intentionally NOT part of the normal production control-plane deploy.
# Building a self-contained .NET/WinForms EXE requires gigabytes of temporary
# SDK/NuGet space and previously exhausted the VPS disk, making admin unhealthy.
# Normal update.sh preserves the last good EXE and continues.
if [[ "${PRIVATE_LINE_BUILD_WINDOWS:-0}" == "1" ]]; then
  if [[ "$WINDOWS_BUILD_NEEDED" == true ]]; then
    FREE_MB="$(df -Pm . | awk 'NR==2 {print $4}')"
    if (( FREE_MB < 2200 )); then
      fail "Windows build requested but only ${FREE_MB} MiB free; need at least 2200 MiB for the isolated SDK build"
    fi
    echo "Windows build explicitly requested; building once..."
    WINDOWS_SDK_IMAGE="mcr.microsoft.com/dotnet/sdk:8.0"
    docker pull "$WINDOWS_SDK_IMAGE" >/dev/null \
      || fail "could not pull .NET SDK image for Windows installer build"
    rm -rf \
      windows_native/out-client \
      windows_native/out-installer \
      windows_native/PrivateLine.Client/bin \
      windows_native/PrivateLine.Client/obj \
      windows_native/PrivateLine.Installer/bin \
      windows_native/PrivateLine.Installer/obj \
      windows_native/PrivateLine.Installer/Payload/PrivateLine.exe \
      windows_native/PrivateLine.Installer/Payload/xray.exe
    mkdir -p data/windows_dist
    docker run --rm --user 0:0 --cpus=1.0 --memory=1024m --pids-limit=256 \
      -e DOTNET_CLI_TELEMETRY_OPTOUT=1 \
      -e DOTNET_NOLOGO=1 \
      -v "$PWD:/src" -w /src "$WINDOWS_SDK_IMAGE" \
      bash windows_native/build.sh \
      || fail "native Windows installer build failed"
    [[ -s "$WINDOWS_EXE" ]] || fail "PrivateLineSetup.exe was not produced"
    [[ "$(head -c2 "$WINDOWS_EXE")" == "MZ" ]] \
      || fail "PrivateLineSetup.exe is not a PE executable"
    printf '%s\n' "$WINDOWS_SOURCE_HASH" > "$WINDOWS_HASH_FILE"
    rm -rf \
      windows_native/out-client \
      windows_native/out-installer \
      windows_native/PrivateLine.Client/bin \
      windows_native/PrivateLine.Client/obj \
      windows_native/PrivateLine.Installer/bin \
      windows_native/PrivateLine.Installer/obj \
      windows_native/PrivateLine.Installer/Payload/PrivateLine.exe \
      windows_native/PrivateLine.Installer/Payload/xray.exe
    docker image rm "$WINDOWS_SDK_IMAGE" >/dev/null 2>&1 || true
    docker builder prune -af >/dev/null 2>&1 || true
    echo "PASS: native Windows installer built explicitly and build cache released"
  else
    echo "PASS: published Windows installer already matches current sources"
  fi
else
  if [[ "$WINDOWS_BUILD_NEEDED" == true ]]; then
    echo "SKIP: Windows installer is stale/missing; production deploy will not compile it."
    echo "      VPN/admin/bot update continues safely. Build Windows separately only with PRIVATE_LINE_BUILD_WINDOWS=1 on a host with >=3500 MiB free."
  else
    echo "PASS: existing Windows installer retained; no Windows build requested"
  fi
fi
# Application source is baked into private-line-app:runtime; it is no longer
# bind-mounted. A force-recreate without a build would silently keep old code.
SOURCE_REVISION="$(git rev-parse HEAD)" || fail "cannot determine source revision"
docker compose build --build-arg "PRIVATE_LINE_REVISION=$SOURCE_REVISION" admin \
  || fail "application runtime image build failed"
IMAGE_REVISION="$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' private-line-app:runtime)"
[[ "$IMAGE_REVISION" == "$SOURCE_REVISION" ]] || fail "built image revision does not match source"

echo "[5/8] Database migrations with the newly built application image..."
# Expand/nullable migrations are applied before the new admin process starts.
# The previous admin can continue serving while these additive columns appear.
docker compose run --rm --no-deps admin python -m alembic upgrade head \
  || fail "database migration failed; existing admin left untouched"

echo "[6/8] Admin..."
# Recreate only after schema is compatible with the new application model.
docker compose up -d --no-deps --force-recreate admin
wait_http http://127.0.0.1:8000/_health 45 || fail "FastAPI admin did not become healthy"
docker compose exec -T admin python - <<'PY'
import io
import json
import zipfile
from app.chrome_bundle import build_chrome_bundle, build_chrome_extension_zip
extension = build_chrome_extension_zip()
with zipfile.ZipFile(io.BytesIO(extension)) as only_extension:
    assert only_extension.testzip() is None
    assert "manifest.json" in only_extension.namelist()
    assert "extension/manifest.json" not in only_extension.namelist()
bundle = build_chrome_bundle()
with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
    assert archive.testzip() is None
    assert "native/bridge.py" in archive.namelist()
    assert "SETUP-WINDOWS.cmd" in archive.namelist()
    assert json.loads(archive.read("extension/manifest.json"))["manifest_version"] == 3
print("PASS: Chrome client ZIP is packaged and available inside admin/bot image")
from pathlib import Path
native = Path("/app/data/windows_dist/PrivateLineSetup.exe")
if native.is_file():
    with native.open("rb") as fh:
        assert fh.read(2) == b"MZ"
    print("PASS: existing optional Windows installer")
else:
    print("VLESS mode: use an external client; Windows installer is optional")
PY

echo "[7/8] Bot..."
AVAILABLE_KB="$(awk '/MemAvailable/ {print $2}' /proc/meminfo)"
(( AVAILABLE_KB >= 100000 )) || fail "RAM too low before bot recreation"

docker compose run --rm --no-deps bot python - <<'PY' || fail "bot import preflight failed; existing bot left untouched"
import bot.main
from bot.handlers import access, geo_switch, help, mykey, my_payments, payment, plans, referral, refund, rules, start, support, tickets
from bot.handlers import onboarding, payment_status, portal_link, qr_key, referral_withdraw, speed_test, stars_payment
print("PASS: bot imports")
PY

docker compose up -d --no-deps --force-recreate bot
sleep 12
BOT_CID="$(docker compose ps -q bot)"
[[ -n "$BOT_CID" ]] || fail "bot container missing"
BOT_RUNNING="$(docker inspect -f '{{.State.Running}}' "$BOT_CID" 2>/dev/null || true)"
BOT_RESTARTS="$(docker inspect -f '{{.RestartCount}}' "$BOT_CID" 2>/dev/null || echo 999)"
BOT_STARTED_AT="$(docker inspect -f '{{.State.StartedAt}}' "$BOT_CID" 2>/dev/null || true)"
[[ "$BOT_RUNNING" == "true" ]] || fail "bot is not running"
[[ "$BOT_RESTARTS" == "0" ]] || fail "bot entered restart loop ($BOT_RESTARTS restarts)"
[[ -n "$BOT_STARTED_AT" ]] || fail "bot start timestamp unavailable"

# Readiness must not depend on one log phrase: logging can be buffered or the
# marker can fall outside a narrow --since window. Verify the actual process
# and Telegram control-plane connectivity instead.
BOT_CMD="$(docker inspect -f '{{.Path}} {{join .Args " "}}' "$BOT_CID" 2>/dev/null || true)"
[[ "$BOT_CMD" == *"python"* && "$BOT_CMD" == *"bot.main"* ]] \
  || fail "bot container is running but expected python -m bot.main process is absent"

docker compose exec -T bot python - <<'PY' \
  || fail "bot cannot authenticate to Telegram API"
import asyncio
from aiogram import Bot
from app.config import settings

async def check():
    bot = Bot(settings.BOT_TOKEN)
    try:
        me = await bot.get_me()
        assert me.id and me.is_bot
    finally:
        await bot.session.close()

asyncio.run(check())
print("PASS: Telegram API authentication")
PY

BOT_ERRORS="$(docker compose logs --since=60s bot 2>&1 | grep -Ei \
  'Traceback|Unauthorized|TelegramUnauthorizedError|Conflict: terminated by other getUpdates request|Token is invalid' || true)"
[[ -z "$BOT_ERRORS" ]] || {
  printf '%s\n' "$BOT_ERRORS" >&2
  fail "fatal Telegram bot error observed after recreation"
}
echo "PASS: Telegram bot process stable and authenticated, restart_count=$BOT_RESTARTS"

echo "[8/8] Nginx and public admin..."
start_existing_or_create nginx
# Reconcile bind mounts as well as port mappings: an existing container does
# not acquire the ACME webroot mount merely because Compose was updated.
docker compose up -d --no-deps nginx || fail "nginx configuration convergence failed"
HOST_NGINX_HASH="$(sha256sum nginx/nginx.conf | awk '{print $1}')"
LIVE_NGINX_HASH="$(docker compose exec -T nginx sha256sum /etc/nginx/nginx.conf 2>/dev/null | awk '{print $1}' || true)"
if [[ "$LIVE_NGINX_HASH" != "$HOST_NGINX_HASH" ]]; then
  # Git replaces the host file's inode. Docker keeps the old bind-mounted inode
  # even after nginx reload, so the running config can lack newly added routes.
  echo "Recreating Nginx to mount current nginx.conf..."
  docker compose up -d --no-deps --force-recreate nginx \
    || fail "could not mount current Nginx configuration"
fi
docker compose exec -T nginx nginx -t >/dev/null 2>&1 || fail "nginx config is invalid"
if [[ -z "$(docker compose port nginx 443 2>/dev/null || true)" ]]; then
  # Docker cannot add a published port to an existing container. The old
  # container has kept serving only :80/:29148 across application updates.
  # Never stop it if another host service owns :443.
  if ! command -v ss >/dev/null 2>&1; then
    echo "WARN: cannot verify who owns HTTPS/443 (ss unavailable); leaving Nginx intact." >&2
  elif [[ -n "$(ss -H -ltn '( sport = :443 )' 2>/dev/null)" ]]; then
    echo "WARN: HTTPS/443 belongs to another host service; leaving the running Nginx container intact." >&2
  else
    echo "Recreating Nginx once to publish HTTPS/443 from current Compose config..."
    docker compose up -d --no-deps --force-recreate nginx \
      || fail "could not publish HTTPS/443; admin remains reachable at localhost:8000"
  fi
fi
docker compose exec -T nginx nginx -s reload >/dev/null 2>&1 || {
  docker compose restart nginx >/dev/null
}
wait_http http://127.0.0.1:29148/admin/login 20 || fail "admin proxy on :29148 is not healthy"
if [[ -n "$(docker compose port nginx 443 2>/dev/null || true)" ]]; then
  PUBLIC_URL="$(sed -n 's/^CONTROL_PLANE_PUBLIC_URL=//p' .env | tail -1)"
  PUBLIC_HOST="$(PUBLIC_URL="$PUBLIC_URL" python3 -c 'from urllib.parse import urlsplit; import os; print(urlsplit(os.environ["PUBLIC_URL"]).hostname or "")')"
  if [[ -n "$PUBLIC_HOST" ]] && curl -q --noproxy '*' -fsS --max-time 8 \
      --resolve "$PUBLIC_HOST:443:127.0.0.1" "$PUBLIC_URL/admin/login" >/dev/null 2>&1; then
    echo "PASS: HTTPS/443 admin route has a trusted public certificate"
  else
    echo "WARN: public HTTPS/443 does not pass browser-grade TLS verification." >&2
    echo "      For an IP-only control plane run: bash scripts/admin_public_tls.sh install" >&2
  fi
fi

docker compose ps db admin bot nginx
echo "RECOVERY PASS: DB + admin + bot + nginx are healthy."

