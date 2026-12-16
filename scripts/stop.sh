#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-25
# Purpose: Stop the WeChat bridge and ask the agent it launched to leave.
#
# A restart must keep the agent, because it holds the session the operator is
# talking to. systemd sends the same SIGTERM for `restart` and `stop`, so the
# listener cannot tell them apart from the signal alone. It therefore preserves
# the agent by default and asks it to leave only when this script has written the
# explicit stop marker first.
#
# Asking is not killing. An agent that is mid-task refuses the request and is
# left running, so this script reports that outcome instead of claiming success.
#
# Use `systemctl restart topsailai-weixin` to restart and keep the agent. Use
# this script when the agent itself should go.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_NAME="topsailai-weixin.service"
STATE_DIR="${TOPSAILAI_WEIXIN_STATE_DIR:-${PROJECT_DIR}/.state}"
STOP_MARKER="${STATE_DIR}/stop.requested"

function log() {
    echo "[weixin-stop] $*"
}

function error_quit() {
    echo "[weixin-stop] ERROR: $*" >&2
    exit 1
}

command -v systemctl >/dev/null 2>&1 || error_quit "systemd is not available"

if [ ! -f "/etc/systemd/system/${UNIT_NAME}" ]; then
    error_quit "service not installed yet; run ${PROJECT_DIR}/scripts/install-service.sh first"
fi

# The marker must exist before the unit stops, because the listener reads it
# during its own shutdown. Writing it afterwards would be too late and would
# leave the agent running.
mkdir -p "${STATE_DIR}"
: > "${STOP_MARKER}"
log "wrote stop marker ${STOP_MARKER}"

if systemctl is-active --quiet "${UNIT_NAME}"; then
    log "stopping ${UNIT_NAME}"
    systemctl stop "${UNIT_NAME}" || error_quit "systemctl stop failed"
else
    # No listener is running, so nothing will consume the marker. The next run
    # discards a marker older than itself, so leaving it would silently do
    # nothing. The agent may still be alive, because a restart preserves it.
    log "removing unused stop marker ${STOP_MARKER}"
    rm -f "${STOP_MARKER}"
    log "ERROR: ${UNIT_NAME} is not running, so no listener can release the agent"
    log "the agent may still be running; check with: ${PROJECT_DIR}/scripts/attach.sh"
    exit 1
fi

# The listener consumes the marker while stopping and asks the agent to leave.
# A busy agent refuses that request and is deliberately left running, so the
# target record is the only honest evidence: the listener deletes it once the
# agent is confirmed gone. A surviving record means the agent is still alive and
# the operator must be told instead of being left with a false success.
TARGET_FILE="${TOPSAILAI_WEIXIN_AGENT_TARGET_PATH:-${STATE_DIR}/agent.target.json}"
if [ -f "${TARGET_FILE}" ]; then
    log "the agent is still running; it was mid-task, so it was not signalled"
    log "the next listener start adopts it; check with: ${PROJECT_DIR}/scripts/attach.sh"
    exit 1
fi

log "service stopped and the agent was released"
