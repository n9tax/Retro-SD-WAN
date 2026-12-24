#!/usr/bin/env bash
# Install Retro SD-WAN from an offline bundle (see make-offline-bundle.sh).
# Needs no internet and no system Python: the bundle carries its own.
#
#   ./install.sh                     set up in this folder; start with ./run.sh
#   sudo ./install.sh --service      ...and run it as a systemd service at
#                                    boot, under its own system account
#                                    "retro-sdwan" (no login shell)
#   sudo ./install.sh --service --user NAME   run it as an existing account
#   sudo ./install.sh --uninstall    stop and remove the service (keeps files)
#
# For a service, unpack the bundle somewhere the service account can read,
# e.g.  sudo tar xzf retro-sdwan-offline-*.tar.gz -C /opt
#
# To update: unpack the newer bundle over the old folder and run the same
# command again. config.json, data/ and your own files in media/ stay.
set -euo pipefail
cd "$(dirname "$0")"
here=$(pwd)
warn() { printf '  ! %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

SERVICE=0 UNINSTALL=0 SVC_USER=retro-sdwan
while [ $# -gt 0 ]; do
  case "$1" in
    --service) SERVICE=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --user) shift; SVC_USER=${1:?--user needs a name} ;;
    *) die "unknown option $1 (see the top of this script)" ;;
  esac
  shift
done
UNIT=${RETRO_SDWAN_UNIT:-/etc/systemd/system/retro-sdwan.service}

if [ "$UNINSTALL" = 1 ]; then
  [ "$(id -u)" = 0 ] || die "--uninstall needs sudo"
  systemctl disable --now retro-sdwan 2>/dev/null || true
  rm -f "$UNIT"
  systemctl daemon-reload
  echo "service removed. The files in $here (config.json, data/) are untouched;"
  echo "the account stays too — remove it with:  sudo userdel retro-sdwan"
  exit 0
fi

[ "$(uname -m)" = x86_64 ] ||
  die "this bundle is built for x86_64 Linux; this machine is $(uname -m)"
if [ "$SERVICE" = 1 ]; then
  [ "$(id -u)" = 0 ] || die "--service needs sudo"
  command -v systemctl >/dev/null || die "no systemd here — use ./run.sh instead"
fi

echo "unpacking the Python runtime…"
if [ ! -x python/bin/python3 ]; then
  tar -xzf "$(ls -t runtime/cpython-*.tar.gz | head -n1)"
fi
python/bin/python3 -c 'import sys; print("  python", sys.version.split()[0])'

echo "installing packages (offline)…"
python/bin/python3 -m pip install -q --no-index --find-links wheels \
  --no-warn-script-location --disable-pip-version-check --root-user-action=ignore \
  -r requirements.txt
python/bin/python3 -c 'import flask, serial, importlib.metadata as m; print("  flask", m.version("flask"))'

echo "checking the system…"
command -v ssh >/dev/null ||
  warn "no ssh client: the ssh transport needs it (package openssh-client)"
command -v openssl >/dev/null ||
  warn "no openssl: HTTPS can't create its certificate (package openssl)"
command -v tcpdump >/dev/null ||
  warn "no tcpdump: the Capture tab needs it (package tcpdump)"
command -v tshark >/dev/null ||
  warn "no tshark: capturing from a switch port (ERSPAN) needs it (package tshark)"
command -v ffmpeg >/dev/null ||
  warn "no ffmpeg: uploaded audio must already be .au (package ffmpeg converts it)"
if [ -f config.json ]; then
  echo "  using the existing config.json"
else
  warn "no config.json yet: copy yours from the machine you set it up on, or"
  warn "start from the example: cp config.example.json config.json"
fi
mkdir -p data

conf() {   # read a value from config.json with the bundled python
  python/bin/python3 -c "import json,sys
try: c = json.load(open('config.json'))
except Exception: c = {}
$1" 2>/dev/null
}
port=$(conf 'print(c.get("listen", {}).get("port", 8080))' || echo 8080)
scheme=$(conf 'print("https" if c.get("https", {}).get("enabled") else "http")' || echo http)
ip=$(hostname -I 2>/dev/null | awk '{print $1}') || true
url="$scheme://${ip:-<server-ip>}:$port"

if [ "$SERVICE" = 0 ]; then
  echo "done. Start it with:  ./run.sh     then browse to $url"
  echo "(to run it as a service at boot instead:  sudo ./install.sh --service)"
  exit 0
fi

echo "setting up the service…"
if ! id "$SVC_USER" >/dev/null 2>&1; then
  [ "$SVC_USER" = retro-sdwan ] || die "account $SVC_USER doesn't exist"
  useradd --system --home-dir "$here" --no-create-home \
          --shell "$(command -v nologin || echo /usr/sbin/nologin)" retro-sdwan
  echo "  created system account retro-sdwan (no login shell)"
fi
# console cables: serial ports belong to the dialout group
getent group dialout >/dev/null && usermod -aG dialout "$SVC_USER"
chown -R "$SVC_USER": "$here"
chmod 600 config.json 2>/dev/null || true          # it holds device passwords
if ! runuser -u "$SVC_USER" -- test -r "$here/app.py"; then
  die "account $SVC_USER can't reach $here (a home folder?). Unpack the bundle
under /opt instead:  sudo tar xzf retro-sdwan-offline-*.tar.gz -C /opt"
fi
if command -v ss >/dev/null && ss -ltnH "sport = :$port" | grep -q .; then
  systemctl is-active --quiet retro-sdwan ||
    warn "something already listens on port $port — a ./run.sh left running? stop it (Ctrl-C) or the service can't start"
fi

# packet capture needs raw sockets; ports below 1024 (e.g. 443) the right to
# bind them. Nothing more.
extra=$'\nAmbientCapabilities=CAP_NET_RAW'
[ "$port" -lt 1024 ] && extra+=" CAP_NET_BIND_SERVICE"
# keep the service out of /home unless that's where it lives
case "$here" in /home/*|/root/*) ;; *) extra+=$'\nProtectHome=yes' ;; esac

cat > "$UNIT" <<EOF
[Unit]
Description=Retro SD-WAN (retro telephony network manager)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=$here
ExecStart=$here/python/bin/python3 app.py
Restart=on-failure
RestartSec=5
# only the app gets the stop signal; it logs out of the routers itself
KillMode=mixed
TimeoutStopSec=30
# the app only writes inside its own folder (config.json, data/, media/)
ProtectSystem=full
PrivateTmp=yes$extra

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable retro-sdwan >/dev/null 2>&1
systemctl restart retro-sdwan
sleep 4
if systemctl is-active --quiet retro-sdwan; then
  echo "service running as $SVC_USER and enabled at boot. Browse to $url"
  echo "  status:  systemctl status retro-sdwan"
  echo "  log:     journalctl -u retro-sdwan -f"
  echo "  restart: sudo systemctl restart retro-sdwan   (after editing config.json)"
else
  echo "the service didn't stay up — last log lines:" >&2
  journalctl -u retro-sdwan -n 25 --no-pager >&2 || true
  exit 1
fi
[ "$(conf 'print("on" if c.get("ui_password") else "off")')" = on ] ||
  warn "no sign-in password: anyone who can reach this page can use it (Security tab)"
