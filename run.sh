#!/usr/bin/env bash
# Start the Retro SD-WAN web GUI.
cd "$(dirname "$0")"

# Offline bundle (make-offline-bundle.sh): its own Python runtime in python/,
# packages already installed into it by install.sh.
if [ -x python/bin/python3 ]; then
  exec python/bin/python3 app.py
fi

if [ ! -d .venv ]; then
  if ls wheels/*.whl >/dev/null 2>&1; then
    # Offline install from the wheels/ cache (see make-wheels.sh).
    # --without-pip works even when python3-venv/ensurepip is missing;
    # pip is then bootstrapped by running its own wheel.
    python3 -m venv --without-pip .venv
    pipwhl=$(ls wheels/pip-*.whl | head -n1)
    .venv/bin/python "$pipwhl/pip" install --no-index --find-links wheels "$pipwhl"
    .venv/bin/pip install --no-index --find-links wheels -r requirements.txt
  else
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
  fi
fi
exec .venv/bin/python app.py
