#!/bin/bash

set -e
# Fatal native Python errors are sent to the platform log stream.
export PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1
# A built Heroku release already contains its dependencies and source.
# The Telegram /restart command passes a one-shot argument. It is not an
# environment variable, so it cannot carry over into a later Heroku boot.
# Legacy WZ_RUNTIME_UPDATES is deliberately ignored on Heroku: only /restart updates.
if [[ "${1:-}" == "--manual-restart" ]]; then
    echo "Manual bot restart: running configured repository/package updater"
    python update.py
elif [[ -z "${DYNO:-}" ]]; then
    python update.py
else
    echo "Using deployed release (runtime updates disabled)"
    : > log.txt
fi
exec python -m bot
