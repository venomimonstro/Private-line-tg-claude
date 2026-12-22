#!/usr/bin/env bash
# Convert a dedicated VPN node to the simplest Private Line runtime:
# standalone Xray + static user list + atomic restart/rollback.
set -Eeuo pipefail
umask 077
[[ "$(id -u)" -eq 0 ]] || { echo "FAIL: run as root" >&2; exit 2; }

ROOT=/opt/private-line-node
DATA=/var/lib/private-line-node
XRAY="$ROOT/xray"
MANAGER="$ROOT/manage.py"
PORT=443
CUTOVER=0
SUCCESS=0
MARZBAN_WAS_RUNNING=0
DIRECT_AGENT_WAS_RUNNING=0
LEGACY_STATE=""
BINARY_CHANGED=0

rollback() {
  rc=$?
  if [[ "$SUCCESS" -ne 1 && ( "$CUTOVER" -eq 1 || -n "$LEGACY_STATE" ) ]]; then
    echo "ROLLBACK: standalone Xray failed; restoring previous node state/runtime" >&2
    systemctl disable --now private-line-xray.service >/dev/null 2>&1 || true
    if [[ -n "$LEGACY_STATE" && -s "$LEGACY_STATE" ]]; then
      install -m 600 "$LEGACY_STATE" "$DATA/state.json"
    fi
    if [[ "$MARZBAN_WAS_RUNNING" -eq 1 && -f /opt/marzban/docker-compose.yml ]]; then
      (cd /opt/marzban && docker compose up -d) >/dev/null 2>&1 || true
    fi
    if [[ "$DIRECT_AGENT_WAS_RUNNING" -eq 1 || ( -n "$LEGACY_STATE" && -f /etc/systemd/system/private-line-node.service ) ]]; then
      systemctl enable --now private-line-node.service >/dev/null 2>&1 || true
    fi
  fi
  exit "$rc"
}
trap rollback EXIT

HOST="${VPN_PUBLIC_HOST:-$(hostname -I | awk '{print $1}')}"
SNI="${REALITY_TARGET_HOST:-dl.google.com}"
TARGET="${SNI}:443"

# Discover and validate the SSH port before any service or firewall change.
# When invoked by SSH, SSH_CONNECTION records the exact port in use.
SSH_PORTS=()
if [[ -n "${SSH_PORT:-}" ]]; then
  SSH_PORTS=("$SSH_PORT")
elif [[ -n "${SSH_CONNECTION:-}" ]]; then
  SSH_PORT="$(awk '{print $4}' <<<"$SSH_CONNECTION")"
  SSH_PORTS=("$SSH_PORT")
else
  mapfile -t SSH_PORTS < <(sshd -T 2>/dev/null | awk '$1 == "port" { print $2 }' | sort -un)
fi
[[ "${#SSH_PORTS[@]}" -gt 0 ]] || {
  echo "FAIL: cannot determine the SSH port; refusing to enable UFW" >&2
  exit 2
}
for ssh_port in "${SSH_PORTS[@]}"; do
  [[ "$ssh_port" =~ ^[0-9]{1,5}$ ]] &&
    (( 10#$ssh_port >= 1 && 10#$ssh_port <= 65535 )) || {
      echo "FAIL: invalid SSH port discovered; refusing to enable UFW" >&2
      exit 2
    }
done

mkdir -p "$ROOT" "$DATA"
chmod 700 "$ROOT" "$DATA"

# Xray prints several version lines. A `version | head -1` check under
# pipefail incorrectly reports a valid executable as broken on SIGPIPE.
valid_xray() {
  local output
  output="$("$1" version 2>&1)" || return 1
  [[ "$output" == "Xray "* ]]
}

# Prefer the currently installed executable. Do not replace it with a stale
# Marzban copy, and validate candidates before touching the live service.
if [[ -x "$XRAY" ]] && valid_xray "$XRAY"; then
  :
elif [[ -x /var/lib/marzban/xray-core/26.6.27/xray ]] && valid_xray /var/lib/marzban/xray-core/26.6.27/xray; then
  install -m 755 /var/lib/marzban/xray-core/26.6.27/xray "$XRAY"
  BINARY_CHANGED=1
elif command -v xray >/dev/null 2>&1 && valid_xray "$(command -v xray)"; then
  install -m 755 "$(command -v xray)" "$XRAY"
  BINARY_CHANGED=1
else
  echo "FAIL: no executable Xray candidate passes the version check; existing service untouched" >&2
  exit 2
fi

# Preserve the old agent's state and identity. Validate the executable first;
# a failed preflight must not move a working service's state out of its path.
if [[ -s "$DATA/state.json" ]] && ! python3 - "$DATA/state.json" <<'PY' >/dev/null 2>&1
import json, sys
s=json.load(open(sys.argv[1]))
required={"host","port","sni","target","private_key","public_key","short_id","users"}
raise SystemExit(0 if required.issubset(s) and isinstance(s.get("users"),dict) else 1)
PY
then
  LEGACY_STATE="$DATA/state.legacy.$(date -u +%Y%m%dT%H%M%SZ).json"
  mv "$DATA/state.json" "$LEGACY_STATE"
  rm -f "$DATA/xray.json"
fi
if [[ ! -s "$DATA/state.json" && -z "$LEGACY_STATE" ]]; then
  LEGACY_STATE="$(find "$DATA" -maxdepth 1 -type f -name 'state.legacy.*.json' | sort -r | sed -n '1p')"
fi

# Preserve existing REALITY identity when migrating from Marzban.
python3 - "$DATA/state.json" /var/lib/marzban/xray_config.json "$XRAY" "$HOST" "$PORT" "$SNI" "$TARGET" <<'PY'
import json, os, re, subprocess, sys
from pathlib import Path
state_path=Path(sys.argv[1]); old_path=Path(sys.argv[2]); xray=sys.argv[3]
host=sys.argv[4]; port=int(sys.argv[5]); sni=sys.argv[6]; target=sys.argv[7]
if state_path.exists():
    raise SystemExit(0)
private=public=sid=""
legacy=sorted(state_path.parent.glob('state.legacy.*.json'),reverse=True)
sources=legacy[:1]+([old_path] if old_path.exists() else [])
for source in sources:
    try:
        data=json.loads(source.read_text())
        cfg=data.get('config',data)
        for inbound in cfg.get("inbounds",[]):
            ss=inbound.get("streamSettings",{})
            if inbound.get("protocol")=="vless" and ss.get("security")=="reality":
                r=ss.get("realitySettings",{})
                private=str(r.get("privateKey") or "")
                public=str(r.get("publicKey") or "")
                ids=r.get("shortIds") or []
                sid=str(ids[0]) if ids else ""
                names=r.get("serverNames") or []
                if names: sni=str(names[0])
                target=str(r.get("target") or r.get("dest") or target)
                break
        if re.fullmatch(r"[A-Za-z0-9_-]{43,44}",private):
            break
    except Exception:
        pass
if not re.fullmatch(r"[A-Za-z0-9_-]{43,44}",private):
    raise SystemExit("FAIL: previous REALITY private key unavailable; refusing to rotate paid keys")
if private and not re.fullmatch(r"[A-Za-z0-9_-]{43,44}",public):
    p=subprocess.run([xray,"x25519","-i",private],text=True,capture_output=True,check=True)
    for line in p.stdout.splitlines():
        k,_,v=line.partition(":"); key=re.sub(r"\s+","",k).lower()
        if key in ("publickey","password","password(publickey)"): public=v.strip()
if not re.fullmatch(r"[A-Za-z0-9_-]{43,44}",private) or not re.fullmatch(r"[A-Za-z0-9_-]{43,44}",public):
    raise SystemExit("FAIL: REALITY keypair invalid")
if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,8}",sid):
    sid=os.urandom(8).hex()
state={"host":host,"port":port,"sni":sni,"target":target,"private_key":private,
       "public_key":public,"short_id":sid,"users":{}}
state_path.write_text(json.dumps(state,indent=2)+"\n")
os.chmod(state_path,0o600)
PY

UNIT_FILE=/etc/systemd/system/private-line-xray.service
OLD_UNIT="$(cat "$UNIT_FILE" 2>/dev/null || true)"
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Private Line standalone Xray
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
ExecStart=$XRAY run -config $DATA/xray.json
Restart=on-failure
RestartSec=2
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
EOF
UNIT_CHANGED=0
[[ "$(cat "$UNIT_FILE")" == "$OLD_UNIT" ]] || UNIT_CHANGED=1

# Cut over only after all files/config inputs above are prepared. If the new
# runtime fails, the EXIT trap brings the previous Marzban container back.
if systemctl is-active --quiet private-line-node.service; then
  DIRECT_AGENT_WAS_RUNNING=1
fi
CUTOVER=1
systemctl disable --now private-line-node.service >/dev/null 2>&1 || true
if [[ -f /opt/marzban/docker-compose.yml ]]; then
  if (cd /opt/marzban && docker compose ps --status running -q marzban 2>/dev/null | grep -q .); then
    MARZBAN_WAS_RUNNING=1
  fi
  (cd /opt/marzban && docker compose down --remove-orphans) >/dev/null 2>&1 || true
fi
systemctl disable --now marzban-proxy.service >/dev/null 2>&1 || true

# Manager file is installed by the rollout before this script runs.
[[ -s "$MANAGER" ]] || { echo "FAIL: $MANAGER missing" >&2; exit 2; }
chmod 700 "$MANAGER"

systemctl daemon-reload
systemctl enable private-line-xray.service >/dev/null

# First installation needs one rendered config. Repeated updates must NEVER
# clear the durable user list; migration/sync runs explicitly from control-plane.
if [[ ! -s "$DATA/xray.json" ]]; then
  "$MANAGER" sync e30= >/dev/null
fi

if command -v ufw >/dev/null 2>&1; then
  for ssh_port in "${SSH_PORTS[@]}"; do
    ufw allow "${ssh_port}/tcp" comment "Private Line SSH" >/dev/null 2>&1 || {
      echo "FAIL: could not allow SSH on port ${ssh_port}; refusing cutover" >&2
      exit 2
    }
  done
  ufw allow "${PORT}/tcp" comment "Private Line VLESS Reality" >/dev/null 2>&1 || {
    echo "FAIL: could not allow VPN port ${PORT}" >&2
    exit 2
  }
  ufw delete allow 2096/tcp >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || {
    echo "FAIL: could not enable UFW after allowing SSH and VPN ports" >&2
    exit 2
  }
fi

if [[ "$BINARY_CHANGED" -eq 1 || "$UNIT_CHANGED" -eq 1 ]]; then
  systemctl restart private-line-xray.service
else
  # start is idempotent: repeated deploys keep established VPN sessions.
  systemctl start private-line-xray.service
fi
sleep 1
systemctl is-active --quiet private-line-xray.service || { journalctl -u private-line-xray -n 40 --no-pager >&2; exit 2; }
"$MANAGER" status
SUCCESS=1
trap - EXIT
echo "DIRECT XRAY NODE INSTALL PASS"
