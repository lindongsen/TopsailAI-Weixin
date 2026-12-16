#!/bin/bash
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-24
# Purpose: Run the weixin bridge test suite with uv.
#
# Test artifacts are written under .tmp so the source tree stays clean.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

command -v uv >/dev/null 2>&1 || { echo "[weixin-test] ERROR: uv is not installed" >&2; exit 1; }

mkdir -p "${PROJECT_DIR}/.tmp"
export PYTHONDONTWRITEBYTECODE=1

cd "${PROJECT_DIR}"
# The BDD suite binds a real Unix socket per scenario, so the temporary root must
# stay short: a path under .tmp plus a scenario name plus bridge.sock exceeds the
# 108-byte AF_UNIX limit. pytest's default /tmp root is therefore kept.
exec uv run --quiet python -m pytest tests/unit tests/integration tests/bdd \
    -q --color=no -p no:cacheprovider "$@"
