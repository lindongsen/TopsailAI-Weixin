#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-24
# Purpose: Start the resident WeChat bridge service and show its state.
#
# The listener is a systemd service, not a foreground process. It owns the bot
# token, the getupdates cursor, and the lifecycle of exactly one agent session
# whose id is always bot-weixin.
#
# This script used to start the listener and the agent as one unit and stop the
# listener when the agent exited. That is the opposite of what is needed: the
# listener must outlive the agent and be the thing that restarts it. Running the
# old version while the service was active would have started a second listener
# competing for the same cursor, so it now only delegates to systemd.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_NAME="topsailai-weixin.service"

function log() {
    echo "[weixin-start] $*"
}

function error_quit() {
    echo "[weixin-start] ERROR: $*" >&2
    exit 1
}

command -v systemctl >/dev/null 2>&1 || error_quit "systemd is not available"

if [ ! -f "/etc/systemd/system/${UNIT_NAME}" ]; then
    error_quit "service not installed yet; run ${PROJECT_DIR}/scripts/install-service.sh first"
fi

if systemctl is-active --quiet "${UNIT_NAME}"; then
    log "service already running"
else
    log "starting ${UNIT_NAME}"
    systemctl start "${UNIT_NAME}" || error_quit "systemctl start failed"
fi

# The agent is started by the listener on the first inbound message, so there is
# nothing else to launch here. Report the current state instead.
exec "${PROJECT_DIR}/scripts/attach.sh"
