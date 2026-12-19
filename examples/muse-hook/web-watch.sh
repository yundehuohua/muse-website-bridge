#!/usr/bin/env bash
set -euo pipefail
umask 077
export MUSE_WEB_DATA_DIR="${MUSE_WEB_DATA_DIR:-./data}"
export MUSE_WEB_HOOK_STATE_DIR="${MUSE_WEB_HOOK_STATE_DIR:-$HOME/hooks/state}"
export MUSE_WEB_CLIENT="${MUSE_WEB_CLIENT:-$MUSE_WEB_DATA_DIR/bridge.py}"
runtime=${HATCH_HOOK_RUNTIME:?Muse hook runtime required}
[[ -f "$runtime" && -r "$runtime" ]] || exit 1
read -r owner mode < <(stat -Lc '%u %a' -- "$runtime")
if (( (owner != EUID && owner != 0) || (8#$mode & 022) )); then
    echo 'Untrusted hook runtime ownership or permissions' >&2
    exit 1
fi
# shellcheck source=/dev/null
source "$runtime"
if [[ ${HATCH_HOOK_DRY_RUN:-0} == 1 ]]; then
    silent "dry run"
    exit 0
fi
if out=$(python3 "$MUSE_WEB_CLIENT" hook-step); then
    IFS=$'\t' read -r event payload <<< "$out"
    if [[ $event == silent ]]; then
        silent "no work"
    elif [[ -n $event && -n $payload ]]; then
        wake "$event" "$payload"
    else
        wake "hook_error" '{}'
    fi
else
    rc=$?
    if [[ $rc == 5 ]]; then
        silent "watch already running"
    else
        wake "hook_error" "{\"exit\":$rc}"
    fi
fi
