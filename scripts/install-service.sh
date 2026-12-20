#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-24
# Purpose: Install and start the WeChat listener as a systemd service.
#
# The listener is the resident process. It owns one agent session whose id is
# always bot-weixin, starts the agent when it is not running, and delivers each
# WeChat message into that session.
#
# Run this once. After that the service starts at boot and is restarted
# automatically if it crashes.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_NAME="topsailai-weixin.service"
UNIT_SOURCE="${PROJECT_DIR}/deploy/${UNIT_NAME}"
UNIT_TARGET="/etc/systemd/system/${UNIT_NAME}"

function log() {
    echo "[weixin-install] $*"
}

function error_quit() {
    echo "[weixin-install] ERROR: $*" >&2
    exit 1
}

# --- Preconditions ----------------------------------------------------------

command -v systemctl >/dev/null 2>&1 || error_quit "systemd is not available"
command -v uv >/dev/null 2>&1 || error_quit "uv is not installed"
command -v topsailai >/dev/null 2>&1 || error_quit "the topsailai CLI is not on PATH"
[ -f "${UNIT_SOURCE}" ] || error_quit "unit template missing: ${UNIT_SOURCE}"

if [ "$(id -u)" -ne 0 ]; then
    error_quit "run as root so the unit can be installed in /etc/systemd/system"
fi

UV_BIN="$(command -v uv)"
# systemd gives a service a minimal PATH, so the CLI directory must be written
# into the unit explicitly. Resolving it here keeps the unit portable instead of
# hardcoding one machine's install location.
#
# The symlink must be resolved first: the CLI finds its driver executables
# (topsailai_agent_chats, topsailai_launch_agent, topsailai_count_tokens) on
# PATH, and those live beside the real binary, not beside a symlink placed in
# /usr/local/bin. Recording the symlink's directory made every agent launch fail
# with spawn_failed on the standby host.
TOPSAILAI_BIN_DIR="$(dirname "$(readlink -f "$(command -v topsailai)")")"
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_HOME="$(getent passwd "${RUN_USER}" | cut -d: -f6)"
[ -n "${RUN_HOME}" ] || error_quit "cannot resolve the home directory of ${RUN_USER}"

# --- Gateway directory ------------------------------------------------------
#
# Real configuration and credentials live outside the project tree, so a public
# checkout never carries a live token. TOPSAILAI_HOME resolves in three tiers:
# an explicit value, then $HOME/.topsailai, then /topsailai. The realpath is
# used because systemd resolves real inodes, and /root/.topsailai is a symlink
# on this host.
TOPSAILAI_HOME="${TOPSAILAI_HOME:-${RUN_HOME}/.topsailai}"
[ -d "${TOPSAILAI_HOME}" ] || TOPSAILAI_HOME="/topsailai"
GATEWAY_DIR="$(readlink -f "${TOPSAILAI_HOME}")/gateway/topsailai-weixin"
ENV_FILE="${GATEWAY_DIR}/weixin.env"
# The workspace the gateway link points at. The env file defaults its own
# workspace to that link, so the link target must come from the operator or the
# project default, never from the env file, or the link would point at itself.
WORKSPACE_DIR="${TOPSAILAI_WEIXIN_WORKSPACE:-${PROJECT_DIR}/workspace}"
STATE_DIR="${GATEWAY_DIR}/workspace/.state"

log "gateway directory: ${GATEWAY_DIR}"
mkdir -p "${GATEWAY_DIR}"
chmod 0700 "${GATEWAY_DIR}"

# Seed the real config from the in-project template when it is absent, so a new
# machine gets a working default. The template carries no real values; the
# operator fills them in here, outside the repository.
if [ ! -f "${ENV_FILE}" ]; then
    log "seeding ${ENV_FILE} from the template"
    cp "${PROJECT_DIR}/config/weixin.env" "${ENV_FILE}"
fi
chmod 0600 "${ENV_FILE}"

# The gateway entry is a convenience link so everything the service owns is
# discoverable in one place. The real workspace stays where it is; turning it
# into a symlink would mean moving live agent data for no gain.
mkdir -p "${WORKSPACE_DIR}"
if [ ! -e "${GATEWAY_DIR}/workspace" ]; then
    log "linking ${GATEWAY_DIR}/workspace -> ${WORKSPACE_DIR}"
    ln -s "${WORKSPACE_DIR}" "${GATEWAY_DIR}/workspace"
fi
mkdir -p "${STATE_DIR}"

# Validate every path that the rendered unit will publish. This is intentionally
# independent of login-shell files such as /etc/profile and /etc/profile.d: the
# service must be fully described by its installed unit and project payload.
# The env file is passed so the workspace and state paths it defines are the
# ones validated, exactly as ExecStartPre receives it.
"${PROJECT_DIR}/scripts/service-preflight.sh" \
    "${PROJECT_DIR}" "${TOPSAILAI_BIN_DIR}" "${UV_BIN}" "${ENV_FILE}" \
    || error_quit "service runtime preflight failed"

# --- Login check ------------------------------------------------------------

if [ ! -f "${GATEWAY_DIR}/credentials.json" ]; then
    error_quit "not logged in yet; run ${PROJECT_DIR}/scripts/login.sh first"
fi

# --- Dependencies -----------------------------------------------------------

log "syncing dependencies with uv"
(cd "${PROJECT_DIR}" && uv sync --quiet) || error_quit "uv sync failed"

# --- Unit -------------------------------------------------------------------

log "installing ${UNIT_TARGET}"
sed \
    -e "s|__PROJECT_DIR__|${PROJECT_DIR}|g" \
    -e "s|__GATEWAY_DIR__|${GATEWAY_DIR}|g" \
    -e "s|__USER__|${RUN_USER}|g" \
    -e "s|__HOME__|${RUN_HOME}|g" \
    -e "s|__UV__|${UV_BIN}|g" \
    -e "s|__TOPSAILAI_BIN_DIR__|${TOPSAILAI_BIN_DIR}|g" \
    "${UNIT_SOURCE}" > "${UNIT_TARGET}"
chmod 0644 "${UNIT_TARGET}"

# Record whether the service was already running before the unit is replaced.
# A restart is only correct for a host that was already serving. On the standby
# host the bridge must stay stopped: starting it there would make both hosts
# poll the same bot, which is the double-consumer state the failover design
# exists to prevent. Installing a package must never change which host owns the
# bot.
WAS_ACTIVE=0
if systemctl is-active --quiet "${UNIT_NAME}"; then
    WAS_ACTIVE=1
fi

systemctl daemon-reload || error_quit "systemctl daemon-reload failed"

# Boot-time ownership belongs to the failover component when it is installed.
# Enabling the bridge unconditionally would make both hosts poll the same bot
# after a reboot, which is exactly the double-consumer state the failover
# design exists to prevent. The failover installer disables this unit for the
# same reason; this check keeps the rule true when the bridge is reinstalled.
FAILOVER_UNIT=""
for candidate in weixin-failover-primary.service weixin-failover-secondary.service; do
    if [ -f "/etc/systemd/system/${candidate}" ]; then
        FAILOVER_UNIT="${candidate}"
        break
    fi
done

if [ -n "${FAILOVER_UNIT}" ]; then
    log "disabling ${UNIT_NAME}: boot-time ownership belongs to ${FAILOVER_UNIT}"
    systemctl disable "${UNIT_NAME}" || error_quit "systemctl disable failed"
else
    systemctl enable "${UNIT_NAME}" || error_quit "systemctl enable failed"
fi

if [ "${WAS_ACTIVE}" -eq 1 ]; then
    log "restarting ${UNIT_NAME}: it was already running on this host"
    systemctl restart "${UNIT_NAME}" || error_quit "systemctl restart failed"
else
    log "leaving ${UNIT_NAME} stopped: it was not running on this host"
    log "start it with: systemctl start ${UNIT_NAME}"
    exit 0
fi

# --- Readiness --------------------------------------------------------------

SOCKET="${TOPSAILAI_WEIXIN_BRIDGE_SOCKET:-${STATE_DIR}/bridge.sock}"
for _ in $(seq 1 100); do
    if [ -S "${SOCKET}" ]; then
        log "service ready on ${SOCKET}"
        log "follow the log with: journalctl -u ${UNIT_NAME} -f"
        exit 0
    fi
    if ! systemctl is-active --quiet "${UNIT_NAME}"; then
        systemctl status "${UNIT_NAME}" --no-pager || true
        error_quit "service exited during startup; see journalctl -u ${UNIT_NAME}"
    fi
    sleep 0.2
done

error_quit "bridge socket ${SOCKET} did not appear; see journalctl -u ${UNIT_NAME}"
