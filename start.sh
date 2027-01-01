#!/bin/bash

set -e
export PYTHONFAULTHANDLER=1 PYTHONUNBUFFERED=1
unset WZ_RESTART_UPDATE

# Heroku requires an early port bind even if preparing dependencies takes longer.
# Return 503 until the real service is ready; never expose credentials or engines.
maintenance_pid=
stop_maintenance() {
    if [[ -n "$maintenance_pid" ]]; then
        kill "$maintenance_pid" 2>/dev/null || true
        wait "$maintenance_pid" 2>/dev/null || true
        maintenance_pid=
    fi
}
trap stop_maintenance EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
if [[ -n "${DYNO:-}" && -n "${PORT:-}" && "${1:-}" != "--manual-restart" ]]; then
    python startup_update_port.py &
    maintenance_pid=$!
fi

# Finish rollback before importing any potentially half-updated source.
if [[ -f .runtime-update/pending.json ]]; then
    python .runtime-update/recover.py --recover
fi

select_python() {
    local name
    if [[ -f .runtime-update/active-env ]]; then
        IFS= read -r name < .runtime-update/active-env
        if [[ ! "$name" =~ ^env-[a-zA-Z0-9_-]+$ ]] || [[ ! -x ".runtime-update/$name/bin/python" ]]; then
            echo "Invalid runtime Python environment; refusing mixed startup" >&2
            exit 1
        fi
        export VIRTUAL_ENV="$PWD/.runtime-update/$name"
        export PATH="$VIRTUAL_ENV/bin:$PATH"
    fi
}

select_python
run_updater() {
    local code=0
    rm -f .runtime-update/result.json
    python update.py || code=$?
    case "$code" in
        0) export WZ_RESTART_UPDATE=completed ;;
        10) export WZ_RESTART_UPDATE=failed
            echo "Update failed; restarting the previous release" ;;
        11) export WZ_RESTART_UPDATE=disabled ;;
        *) exit "$code" ;;
    esac
    select_python
}

# Every full restart checks the saved AUTO_UPDATE policy before doing any work.
if [[ "${1:-}" == "--manual-restart" ]]; then
    echo "Manual bot restart: checking configured update policy"
else
    echo "Startup: checking configured update policy"
fi
run_updater
stop_maintenance
trap - EXIT TERM INT
exec python -m bot
