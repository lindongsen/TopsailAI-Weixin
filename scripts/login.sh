#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-24
# Purpose: Log the WeChat bot in by QR scan, once.
#
# The token cannot be refreshed programmatically, so a session expiry means
# running this script again. Pass --force to ignore a stored token.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

function error_quit() {
    echo "[weixin-login] ERROR: $*" >&2
    exit 1
}

command -v uv >/dev/null 2>&1 || error_quit "uv is not installed"

set -a
# shellcheck source=/dev/null
. "${PROJECT_DIR}/config/weixin.env"
set +a

echo "[weixin-login] syncing dependencies with uv"
(cd "${PROJECT_DIR}" && uv sync --quiet) || error_quit "uv sync failed"

echo "[weixin-login] requesting a QR code; scan it with the WeChat account that should own the bot"
echo "[weixin-login] the QR is drawn below; if your terminal cannot show it, open the URL that follows"
cd "${PROJECT_DIR}"
exec uv run --quiet python listener/weixin_listener.py --login-only "$@"
