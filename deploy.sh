#!/usr/bin/env bash
# Build the offline bundle and install (or update) it on a server over ssh.
#
#   ./deploy.sh user@server             the server's config.json, data/ and
#                                       media/ uploads are left alone
#   ./deploy.sh user@server --media     also copy this machine's media/*.au
#
# The account needs sudo on the server. The app lands in /opt/retro-sdwan and
# runs as the service "retro-sdwan". Set BUNDLE=path to skip the build.
set -euo pipefail
cd "$(dirname "$0")"
host=${1:?usage: ./deploy.sh user@server [--media]}
if [ -z "${BUNDLE:-}" ]; then
  ./make-offline-bundle.sh
  BUNDLE=$(ls -t dist/retro-sdwan-offline-*.tar.gz | head -n1)
fi
tmp=$(ssh "$host" mktemp -d)
trap 'ssh "$host" rm -rf "$tmp"' EXIT
scp -q "$BUNDLE" "$host:$tmp/bundle.tar.gz"
if [ "${2:-}" = --media ]; then
  (cd media && find . -name '*.au' -print0 | tar -c --null -T - ) | ssh "$host" "cat > $tmp/media.tar"
fi
ssh -t "$host" "set -e
  sudo tar -xzf $tmp/bundle.tar.gz -C /opt
  if [ -f $tmp/media.tar ]; then sudo tar -xf $tmp/media.tar --no-same-owner -C /opt/retro-sdwan/media; fi
  sudo /opt/retro-sdwan/install.sh --service"
