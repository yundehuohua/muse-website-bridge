#!/usr/bin/env bash
set -euo pipefail
umask 077
export MUSE_WEB_DATA_DIR="${MUSE_WEB_DATA_DIR:-./data}"
export MUSE_WEB_HOOK_STATE_DIR="${MUSE_WEB_HOOK_STATE_DIR:-$HOME/hooks/state}"
export MUSE_WEB_CLIENT="${MUSE_WEB_CLIENT:-$MUSE_WEB_DATA_DIR/bridge.py}"
# Service recovery is opt-in, so a deliberately stopped daemon stays stopped.
rc=0
if [[ ${MUSE_WEB_KEEP_DAEMON:-0} == 1 ]] && ! systemctl --user is-active --quiet muse-web-daemon.service; then
    if systemctl --user start muse-web-daemon.service; then
        echo KEEPER_RESTARTED
    else
        echo KEEPER_RESTART_FAILED
        rc=1
    fi
fi
bash "$(dirname -- "$0")/web-pending-watchdog.sh" || rc=1
exit "$rc"
