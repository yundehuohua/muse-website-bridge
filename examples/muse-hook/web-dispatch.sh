#!/usr/bin/env bash
set -euo pipefail
umask 077
export MUSE_WEB_DATA_DIR="${MUSE_WEB_DATA_DIR:-./data}"
export MUSE_WEB_HOOK_STATE_DIR="${MUSE_WEB_HOOK_STATE_DIR:-$HOME/hooks/state}"
export MUSE_WEB_CLIENT="${MUSE_WEB_CLIENT:-$MUSE_WEB_DATA_DIR/bridge.py}"
here=$(cd -- "$(dirname -- "$0")" && pwd)
rc=0
bash "$here/web-keeper.sh" || rc=1
if result=$(python3 "$MUSE_WEB_CLIENT" watchdog); then
    [[ $result != WATCHDOG_RECOVERED ]] || echo "$result"
elif [[ $result != WATCHDOG_STALE ]]; then
    echo "$result"
    rc=1
fi
python3 "$MUSE_WEB_CLIENT" maintenance || rc=1
exit "$rc"
