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
  service-preflight.sh <project-dir> <topsailai-bin-dir> <uv-binary> [env-file]
  service-preflight.sh -h|--help

Example:
  service-preflight.sh /opt/<project> /opt/<topsailai-bin-dir> /usr/local/bin/uv

The optional env-file is sourced first, so the workspace and state paths it
defines are the ones validated. Without it the template defaults apply.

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

[ "$#" -eq 3 ] || [ "$#" -eq 4 ] || {
    usage >&2
    exit 1
}

PROJECT_DIR=$(readlink -f "$1")
TOPSAILAI_BIN_DIR=$(readlink -f "$2")
UV_BIN=$(readlink -f "$3")
ENV_FILE="${4:-}"

require_directory "${PROJECT_DIR}"
# The workspace and state paths now live in the env file, so it must be sourced
# before they are validated. GATEWAY_DIR is derived from the file's own location
# because the file uses it to build its defaults; shellcheck cannot see that the
# sourced file reads it, so the assignment looks unused here.
if [ -n "${ENV_FILE}" ]; then
    require_file "${ENV_FILE}"
    # shellcheck disable=SC2034
    GATEWAY_DIR=$(dirname "$(readlink -f "${ENV_FILE}")")
    set -a
    # shellcheck source=/dev/null
    . "${ENV_FILE}"
    set +a
fi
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
require_file "${PROJECT_DIR}/plugin_weixin/weixin_media_tool.py"

printf '%s\n' "[weixin-preflight] runtime resources are complete"
