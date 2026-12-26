#!/usr/bin/env bash
# Install or update the phone system next to Retro SD-WAN (Debian 13):
#   sudo ./install.sh [asterisk-22.x-debian13.tar.gz] [voice.tar.gz]
# Without a tarball only the setup files are renewed. The voice (voice.sh) speaks
# typed greetings and is optional. Everything set up in the app stays: it lives in
# data/pbx.json and etc/asterisk/app, greetings and messages under var.
set -euo pipefail
for t in "$@"; do set -- "${@:2}" "$(realpath -e "$t")"; done
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "needs sudo" >&2; exit 1; }
id retro-sdwan >/dev/null || { echo "install Retro SD-WAN first" >&2; exit 1; }
H=/opt/asterisk E=$H/etc/asterisk
export DEBIAN_FRONTEND=noninteractive
for t in "$@"; do
  case $(basename "$t") in voice*) rm -rf $H/tts; tar -C $H --no-same-owner -xzf "$t"; chown -R root:root $H/tts; continue;; esac
  libs=(libedit2 libjansson4 libxml2 libsqlite3-0 libuuid1 libssl3t64 libsrtp2-1 libspandsp2t64)
  dpkg -s "${libs[@]}" >/dev/null 2>&1 || { apt-get update -qq; apt-get install -y -qq --no-install-recommends "${libs[@]}" >/dev/null; }
  systemctl stop asterisk 2>/dev/null || true
  tar -C /opt --no-same-owner -xzf "$t"
done
id asterisk >/dev/null 2>&1 || useradd --system --home-dir $H --no-create-home --shell /usr/sbin/nologin asterisk
usermod -aG asterisk retro-sdwan            # to use the console socket
install -d -o root -g asterisk -m 750 $E
install -o root -g asterisk -m 640 etc/*.conf $E/
install -d -o retro-sdwan -g asterisk -m 2750 $E/app
for f in pjsip extensions voicemail; do
  [ -e $E/app/$f.conf ] || install -o retro-sdwan -g asterisk -m 640 /dev/null $E/app/$f.conf
done
chown -R root:root $H/lib $H/sbin; chown -R asterisk:asterisk $H/var
# greetings and messages: shared with the app, nobody else
install -d -o asterisk -g asterisk -m 2770 $H/var/greetings $H/var/spool/asterisk/voicemail
install -m 644 asterisk.service /etc/systemd/system/asterisk.service
cat > /usr/local/sbin/asterisk-cli <<'C'
#!/bin/sh
# the phone system's console: sudo asterisk-cli "pjsip show endpoints"
export LD_LIBRARY_PATH=/opt/asterisk/lib
A="/opt/asterisk/sbin/asterisk -C /opt/asterisk/etc/asterisk/asterisk.conf"
[ $# -gt 0 ] && exec $A -rx "$*"
exec $A -r
C
chmod 755 /usr/local/sbin/asterisk-cli
systemctl daemon-reload
systemctl enable -q asterisk; systemctl restart asterisk
systemctl try-restart retro-sdwan           # picks up its new group
sleep 3; systemctl is-active asterisk
