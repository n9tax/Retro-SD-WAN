#!/usr/bin/env bash
# Build dist/retro-sdwan-offline-<date>.tar.gz: everything an OFFLINE Linux
# x86_64 server needs to run Retro SD-WAN — the app, its own Python runtime
# (a relocatable build from python-build-standalone) and the Python packages
# — so the server needs no internet, no pip, and not even a system Python.
# On the server:  tar xzf retro-sdwan-offline-*.tar.gz && cd retro-sdwan && ./install.sh
#
# Run on a machine WITH internet:
#   ./make-offline-bundle.sh                 download the runtime + packages
#   ./make-offline-bundle.sh --with-config   also pack config.json and the
#                                            stored map (contains passwords!
#                                            and it replaces the server's own)
# Already have the runtime tarball (e.g. downloaded on another machine)?
#   PYTHON_TARBALL=/path/cpython-3.12.*-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz ./make-offline-bundle.sh
# Packages already in ./wheels (from make-wheels.sh) are used before the
# network is tried.
set -euo pipefail
cd "$(dirname "$0")"

PYSERIES=3.12
WITH_CONFIG=0
[ "${1:-}" = "--with-config" ] && WITH_CONFIG=1

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
stage="$work/retro-sdwan"
mkdir -p "$stage/runtime" "$stage/wheels" dist

# 1. the Python runtime (kept as its tarball; install.sh unpacks it)
if [ -z "${PYTHON_TARBALL:-}" ]; then
  echo "finding the latest python-build-standalone $PYSERIES runtime…"
  url=$(curl -fsSL https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest |
        grep -oE "https://[^\"]*cpython-${PYSERIES//./\\.}\.[0-9]+(\+|%2B)[0-9]+-x86_64-unknown-linux-gnu-install_only_stripped\.tar\.gz" |
        head -n1)
  [ -n "$url" ] || { echo "couldn't find a runtime download; set PYTHON_TARBALL" >&2; exit 1; }
  PYTHON_TARBALL="$work/$(basename "$url" | sed 's/%2B/+/')"
  curl -fL --progress-bar -o "$PYTHON_TARBALL" "$url"
fi
cp "$PYTHON_TARBALL" "$stage/runtime/"
tar -xzf "$PYTHON_TARBALL" -C "$work"          # -> $work/python, to fetch wheels with
py="$work/python/bin/python3"

# 2. packages built for exactly that runtime
if ! "$py" -m pip download -q --no-index --find-links wheels -d "$stage/wheels" \
       -r requirements.txt 2>/dev/null; then
  echo "downloading packages…"
  "$py" -m pip download -q -d "$stage/wheels" -r requirements.txt
fi

# 3. the app (config.json, data/ and caches stay behind unless asked)
cp -r app.py requirements.txt run.sh install.sh config.example.json README.md \
      deploy router static "$stage/"
# media/: the scripts and pictures, but not the audio (large, some of it
# copyrighted) — copy those .au files over yourself
mkdir "$stage/media"
tar -c --exclude='*.au' --exclude='.upload.tmp' -C media . | tar -x -C "$stage/media"
find "$stage/router" -name __pycache__ -prune -exec rm -rf {} +
if [ "$WITH_CONFIG" = 1 ]; then
  [ -f config.json ] && cp config.json "$stage/"
  if [ -f data/netmap.json ]; then mkdir -p "$stage/data" && cp data/netmap.json "$stage/data/"; fi
  echo "note: the bundle contains config.json — device passwords included"
fi
chmod +x "$stage/install.sh" "$stage/run.sh"

out="dist/retro-sdwan-offline-$(date +%Y%m%d).tar.gz"
# owner 0 in the archive: whoever extracts it owns the files (not uid 1000)
tar --owner=0 --group=0 --numeric-owner -czf "$out" -C "$work" retro-sdwan
echo
echo "built $out ($(du -h "$out" | cut -f1)). On the server:"
echo "  tar xzf $(basename "$out") && cd retro-sdwan && ./install.sh"
