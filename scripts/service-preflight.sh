#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-26
# Purpose: Validate every external path required by the systemd service.

set -euo pipefail

EXE_FILE=$(readlink -f "$0")
EXE_FOLDER=$(dirname "${EXE_FILE}")
cd "${EXE_FOLDER}" || exit 1

function usage() {
    cat <<'EOF'
Validate the WeChat service runtime before systemd starts the listener.

Usage:
  service-preflight.sh <project-dir> <topsailai-bin-dir> <uv-binary>
  service-preflight.sh -h|--help

Example:
  service-preflight.sh /opt/<project> /opt/<topsailai-bin-dir> /usr/local/bin/uv

Exit status:
  0  Every required executable, directory, and project file exists.
  1  A required argument or runtime resource is missing.
EOF
}

function error_quit() {
    echo "[weixin-preflight] ERROR: $*" >&2
    exit 1
}

function require_file() {
    local path="$1"
    [ -f "${path}" ] || error_quit "required file is missing: ${path}"
}

function require_directory() {
    local path="$1"
    [ -d "${path}" ] || error_quit "required directory is missing: ${path}"
}

function require_executable() {
    local path="$1"
    [ -x "${path}" ] || error_quit "required executable is missing or not executable: ${path}"
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    usage
    exit 0
fi

[ "$#" -eq 3 ] || {
    usage >&2
    exit 1
}

PROJECT_DIR=$(readlink -f "$1")
TOPSAILAI_BIN_DIR=$(readlink -f "$2")
UV_BIN=$(readlink -f "$3")

require_directory "${PROJECT_DIR}"
WORKSPACE_DIR="${TOPSAILAI_WEIXIN_WORKSPACE:-${PROJECT_DIR}/workspace}"
require_directory "${WORKSPACE_DIR}"
require_directory "${PROJECT_DIR}/plugin_weixin"
require_executable "${UV_BIN}"
require_executable "${TOPSAILAI_BIN_DIR}/topsailai"
require_executable "${TOPSAILAI_BIN_DIR}/topsailai_agent_chats"
require_executable "${TOPSAILAI_BIN_DIR}/topsailai_launch_agent"
require_executable "${TOPSAILAI_BIN_DIR}/topsailai_count_tokens"
require_file "${PROJECT_DIR}/config/weixin.env"
require_file "${PROJECT_DIR}/hooks/weixin_notice.py"
require_file "${PROJECT_DIR}/hooks/weixin_reply.py"
require_file "${PROJECT_DIR}/listener/weixin_listener.py"
require_file "${PROJECT_DIR}/plugin_weixin/weixin_tool.py"
require_file "${PROJECT_DIR}/plugin_weixin/weixin_bridge.py"
require_file "${PROJECT_DIR}/plugin_weixin/weixin_chat.py"

printf '%s\n' "[weixin-preflight] runtime resources are complete"
