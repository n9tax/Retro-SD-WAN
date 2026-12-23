#!/usr/bin/env bash
# Build wheels/ — an offline package cache so run.sh can install with no
# internet. Run this on a machine WITH internet (this one, before the show),
# then carry wheels/ to the new machine along with the other hand-copy
# files (config.json, data/directory.json, media/). run.sh uses wheels/
# automatically whenever the directory exists — including bootstrapping
# pip itself, so the target doesn't even need python3-venv/ensurepip.
#
#   ./make-wheels.sh             wheels for THIS machine's python/arch
#   ./make-wheels.sh pi [3.11]   ALSO add wheels for a 64-bit Raspberry Pi
#                                (aarch64; second arg = the Pi's Python,
#                                Bookworm ships 3.11)
#
# (32-bit Pi OS isn't covered; use the 64-bit one, or install there once
# online.)
set -e
cd "$(dirname "$0")"
mkdir -p wheels

# Use the project venv's pip if the system python has none.
PY=python3
if ! python3 -m pip --version >/dev/null 2>&1; then
  PY=.venv/bin/python
fi

"$PY" -m pip download -d wheels pip -r requirements.txt

if [ "$1" = "pi" ]; then
  ver="${2:-3.11}"
  "$PY" -m pip download -d wheels pip -r requirements.txt \
    --only-binary=:all: --implementation cp --python-version "$ver" \
    --platform manylinux_2_17_aarch64 --platform manylinux2014_aarch64
fi

echo
echo "wheelhouse ready ($(du -sh wheels | cut -f1)):"
ls -1 wheels | sed 's/^/  /'
