#!/bin/bash

set -e
# Fatal native Python errors are sent to the platform log stream.
export PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1
# A built Heroku release already contains its dependencies and source.
# Explicit opt-in retains the original MongoDB/config.py updater policy.
if [[ -z "${DYNO:-}" || "${WZ_RUNTIME_UPDATES:-0}" == "1" ]]; then
    python update.py
else
    echo "Using deployed release (runtime updates disabled)"
    : > log.txt
fi
exec python -m bot
