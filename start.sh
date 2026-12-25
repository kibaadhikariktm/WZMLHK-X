#!/bin/bash

set -e
# Fatal native Python errors are sent to the platform log stream.
export PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1
python update.py
exec python -m bot
