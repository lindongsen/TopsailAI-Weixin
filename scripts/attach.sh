#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-24
# Purpose: Show the state of the resident WeChat bridge and the agent it talks to.
#
# The listener runs under systemd. It does not own the agent: the public
# `topsailai` CLI generates the session id and owns the agent lifecycle. The
# listener only remembers the most recent session in agent.target.json, so this
# script reads that record and asks the CLI whether the session is still alive.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_NAME="topsailai-weixin.service"
STATE_DIR="${TOPSAILAI_WEIXIN_STATE_DIR:-${PROJECT_DIR}/.state}"
TARGET_FILE="${TOPSAILAI_WEIXIN_AGENT_TARGET_PATH:-${STATE_DIR}/agent.target.json}"
CLI="${TOPSAILAI_WEIXIN_CLI:-topsailai}"

echo "service:   $(systemctl is-active "${UNIT_NAME}" 2>/dev/null || echo inactive)"
echo "state dir: ${STATE_DIR}"
echo "target:    ${TARGET_FILE}"

if [ ! -f "${TARGET_FILE}" ]; then
    echo "session:   none recorded (the listener records one on the first message)"
else
    SESSION_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("session_id",""))' "${TARGET_FILE}" 2>/dev/null || true)"
    AGENT_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("pid",""))' "${TARGET_FILE}" 2>/dev/null || true)"

    if [ -z "${SESSION_ID}" ] || [ -z "${AGENT_PID}" ]; then
        echo "session:   record is unreadable; the listener replaces it on the next message"
    else
        echo "session:   ${SESSION_ID}"
        echo "agent pid: ${AGENT_PID}"

        # The CLI is the only authority on liveness. A pid that still exists is
        # not proof: the process may have exited and the pid been reused.
        if "${CLI}" runtime info -s "${SESSION_ID}" -p "${AGENT_PID}" --json 2>/dev/null \
            | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("runtime",{}).get("state")=="ok" else 1)' 2>/dev/null; then
            echo "agent:     alive and reachable"
        else
            echo "agent:     not reachable (the listener launches a new session on the next message)"
        fi
    fi
fi

echo
echo "recent listener log:"
tail -n 20 "${STATE_DIR}/listener.log" 2>/dev/null || echo "  (no log yet)"

echo
echo "follow with: journalctl -u ${UNIT_NAME} -f"
