#!/usr/bin/env bash
set -euo pipefail
umask 077
export MUSE_WEB_DATA_DIR="${MUSE_WEB_DATA_DIR:-./data}"
export MUSE_WEB_HOOK_STATE_DIR="${MUSE_WEB_HOOK_STATE_DIR:-$HOME/hooks/state}"
export MUSE_WEB_CLIENT="${MUSE_WEB_CLIENT:-$MUSE_WEB_DATA_DIR/bridge.py}"
# Independent of hook scheduling. Emit no message content.
exec python3 "$MUSE_WEB_CLIENT" pending-watchdog
