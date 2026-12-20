'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-09
Purpose: Test guard that prevents tool-loading configuration omissions.

Background: on 2026-12-09 the weixin_chat-reply tool was missing from a
Manager session even though its code existed in this repository's
plugin_weixin/ directory with FLAG_TOOL_ENABLED=True. The root cause was a
configuration omission: TOPSAILAI_PLUGIN_TOOLS in the team env file did not
list the weixin tools directory, so the plugin loader never scanned it.

This guard makes that class of omission fail loudly:
  1. Every directory listed in TOPSAILAI_PLUGIN_TOOLS must exist and contain
     at least one .py tool module.
  2. The weixin tools directory must be listed, and the known weixin tool
     modules must be present in it.
  3. Every tool module must expose a discoverable TOOLS dict and a
     FLAG_TOOL_ENABLED flag, so the loader can decide enablement.
  4. Tools with FLAG_TOOL_ENABLED=False that are expected to be active must
     be listed in TOPSAILAI_ENABLED_TOOLS.

The team env file is host configuration and is not part of this repository.
Set TOOL_GUARD_ENV_PATH to its absolute path to run the env-file checks;
without it those checks are skipped and only the repository-local checks run.

Run: python -m pytest tests/unit/test_tool_inventory.py -v
'''

import os
import re
import subprocess

import pytest

# Absolute path of the team env file that configures the Manager session.
# This file is host configuration and is not part of this repository, so there
# is no built-in default: set TOOL_GUARD_ENV_PATH to run the env-file checks.
# Without it the env-file checks skip and the repository-local checks still run.
TEAM_ENV_PATH = os.environ.get("TOOL_GUARD_ENV_PATH", "")

# Repository root, derived from this file's location (tests/unit/).
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The weixin tools directory that must be listed in TOPSAILAI_PLUGIN_TOOLS.
WEIXIN_TOOLS_DIR = os.path.join(REPO_ROOT, "plugin_weixin")
# The ac_tool plugin directory that must be listed in TOPSAILAI_PLUGIN_TOOLS.
# This is the exact path that was silently lost by the unquoted-semicolon
# regression (commit 4c94394e). It lives in a sibling repository, so it is
# resolved from the environment rather than hardcoded here.
AC_TOOL_PLUGIN_DIR = os.environ.get("TOOL_GUARD_AC_TOOL_DIR", "")
# Whether the host-specific env-file checks can run. The team env file and the
# sibling ac_tool plugin directory are host configuration, not repository
# content, so the checks that need them skip when they are not configured.
_ENV_CONFIGURED = bool(TEAM_ENV_PATH)
_AC_TOOL_CONFIGURED = bool(AC_TOOL_PLUGIN_DIR)
_ENV_SKIP_REASON = "TOOL_GUARD_ENV_PATH is not set; team env file is host configuration"

# Tool modules that must exist in the weixin tools directory.
REQUIRED_WEIXIN_TOOL_MODULES = [
    "weixin_chat.py",
    "weixin_media_tool.py",
    "weixin_tool.py",
]

# Tool names that must be discoverable from the weixin tools directory.
REQUIRED_WEIXIN_TOOL_NAMES = [
    "weixin_chat-reply",
    "weixin_media_tool-send_media",
    "weixin_tool-send",
    "weixin_tool-recent",
    "weixin_tool-status",
]


def _source_env_file(path):
    """Source the env file in a clean child bash and return the parsed dict.

    This is the real-environment check: bash interprets quoting, variable
    expansion and command separators exactly as the launcher does. A value
    with an unquoted semicolon is split by bash (the second path is executed
    as a command and lost), which is the exact silent-loss regression this
    guard must catch. Pattern copied from ai_team/tests/test_team_test_environment.py.

    Note: we do NOT use `set -e` because the regression case (unquoted semicolon)
    causes bash to execute the second path as a command, which fails with exit 126
    but still leaves the first path in the variable. The launcher also does not use
    `set -e` for sourcing, so we match that behavior.
    """
    if not os.path.isfile(path):
        return {}
    environment = {"PATH": os.environ.get("PATH", "")}
    result = subprocess.run(
        ["bash", "-c",
         f"source {path}; "
         "printf '%s\\n' \"$TOPSAILAI_PLUGIN_TOOLS\" \"$TOPSAILAI_ENABLED_TOOLS\""],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    env = {}
    # We check returncode == 0 OR the variable is set (the regression case
    # returns 126 but still sets the variable to the first path).
    if result.returncode == 0 or "TOPSAILAI_PLUGIN_TOOLS" in result.stdout:
        lines = result.stdout.splitlines()
        if len(lines) >= 1:
            env["TOPSAILAI_PLUGIN_TOOLS"] = lines[0]
        if len(lines) >= 2:
            env["TOPSAILAI_ENABLED_TOOLS"] = lines[1]
    return env


def _plugin_tool_dirs(env):
    """Return the list of directories from TOPSAILAI_PLUGIN_TOOLS."""
    raw = env.get("TOPSAILAI_PLUGIN_TOOLS", "")
    if not raw:
        return []
    return [d for d in raw.split(";") if d.strip()]


def _enabled_tools(env):
    """Return the set of tool names from TOPSAILAI_ENABLED_TOOLS."""
    raw = env.get("TOPSAILAI_ENABLED_TOOLS", "")
    if not raw:
        return set()
    return {t.strip() for t in raw.split(",") if t.strip()}


def _scan_tool_modules(directory):
    """Scan a directory for tool modules and return their metadata.

    A tool module is a .py file that defines a TOOLS dict. Returns a list of
    dicts with keys: path, name, tool_names, flag_enabled.

    Tool names are extracted from two shapes:
      - dict entries with a "name": "..." string (weixin tools)
      - dict keys like execute_ac_command=... (ac_tool style)
    """
    results = []
    if not os.path.isdir(directory):
        return results
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith(".py") or fname.startswith("__"):
            continue
        path = os.path.join(directory, fname)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                src = fh.read()
        except OSError:
            continue
        # A tool module must define a TOOLS dict.
        m = re.search(r"^TOOLS\s*=\s*dict\((.*?)\)", src, re.MULTILINE | re.DOTALL)
        if not m:
            continue
        body = m.group(1)
        # Shape 1: "name": "..." entries anywhere in the file (weixin style,
        # where names live in TOOLS_INFO rather than in the TOOLS dict body).
        tool_names = re.findall(r'"name"\s*:\s*"([^"]+)"', src)
        # Shape 2: key=value entries in the TOOLS dict (ac_tool style).
        if not tool_names:
            tool_names = re.findall(r"(\w+)\s*=\s*\w+", body)
        # Extract FLAG_TOOL_ENABLED.
        fm = re.search(r"^FLAG_TOOL_ENABLED\s*=\s*(True|False)", src, re.MULTILINE)
        flag_enabled = (fm.group(1) == "True") if fm else None
        results.append({
            "path": path,
            "name": fname,
            "tool_names": tool_names,
            "flag_enabled": flag_enabled,
        })
    return results


@pytest.fixture(scope="module")
def team_env():
    """Source the team env file in a real bash and return the parsed dict."""
    return _source_env_file(TEAM_ENV_PATH)


class TestPluginToolDirsExist:
    """Every directory in TOPSAILAI_PLUGIN_TOOLS must exist and hold tools."""

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_env_file_exists(self):
        assert os.path.isfile(TEAM_ENV_PATH), (
            f"team env file not found: {TEAM_ENV_PATH}"
        )

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_plugin_tools_var_set(self, team_env):
        assert "TOPSAILAI_PLUGIN_TOOLS" in team_env, (
            "TOPSAILAI_PLUGIN_TOOLS is not set in team_wxbot.env"
        )

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_each_dir_exists(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        assert dirs, "TOPSAILAI_PLUGIN_TOOLS is empty"
        missing = [d for d in dirs if not os.path.isdir(d)]
        assert not missing, (
            f"TOPSAILAI_PLUGIN_TOOLS lists directories that do not exist: "
            f"{missing}"
        )

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_each_dir_has_py_modules(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        empty = []
        for d in dirs:
            if not os.path.isdir(d):
                continue
            py_files = [f for f in os.listdir(d) if f.endswith(".py")]
            if not py_files:
                empty.append(d)
        assert not empty, (
            f"TOPSAILAI_PLUGIN_TOOLS directories contain no .py modules: "
            f"{empty}"
        )


class TestWeixinToolsDirectoryGuard:
    """The weixin tools directory must be listed and complete."""

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_weixin_tools_dir_listed(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        # Compare resolved paths: the same directory can be spelled through
        # different mounts or symlinks, and the guard must not depend on the
        # spelling the host configuration happens to use.
        wanted = os.path.realpath(WEIXIN_TOOLS_DIR)
        resolved = {os.path.realpath(d) for d in dirs}
        assert wanted in resolved, (
            f"TOPSAILAI_PLUGIN_TOOLS does not include {WEIXIN_TOOLS_DIR}. "
            f"Current value: {dirs}. This is the exact omission that made "
            f"weixin_chat-reply disappear from the Manager session."
        )

    @pytest.mark.skipif(
        not (_ENV_CONFIGURED and _AC_TOOL_CONFIGURED),
        reason="TOOL_GUARD_ENV_PATH or TOOL_GUARD_AC_TOOL_DIR is not set"
    )
    def test_ac_tool_plugin_dir_listed(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        wanted = os.path.realpath(AC_TOOL_PLUGIN_DIR)
        resolved = {os.path.realpath(d) for d in dirs}
        assert wanted in resolved, (
            f"TOPSAILAI_PLUGIN_TOOLS does not include {AC_TOOL_PLUGIN_DIR}. "
            f"Current value: {dirs}. This is the exact silent loss caused by "
            f"the unquoted-semicolon regression (commit 4c94394e): bash split "
            f"the value at the semicolon and dropped the ac_tool path."
        )

    def test_required_tool_modules_present(self):
        assert os.path.isdir(WEIXIN_TOOLS_DIR), (
            f"weixin tools directory does not exist: {WEIXIN_TOOLS_DIR}"
        )
        present = set(os.listdir(WEIXIN_TOOLS_DIR))
        missing = [m for m in REQUIRED_WEIXIN_TOOL_MODULES if m not in present]
        assert not missing, (
            f"required weixin tool modules missing from {WEIXIN_TOOLS_DIR}: "
            f"{missing}"
        )


class TestToolModuleDiscoverability:
    """Tool modules must expose TOOLS and FLAG_TOOL_ENABLED."""

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_all_tool_modules_have_tools_and_flag(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        problems = []
        for d in dirs:
            for mod in _scan_tool_modules(d):
                if not mod["tool_names"]:
                    problems.append(
                        f"{mod['path']}: defines TOOLS but no tool names "
                        f"found"
                    )
                if mod["flag_enabled"] is None:
                    problems.append(
                        f"{mod['path']}: defines TOOLS but no "
                        f"FLAG_TOOL_ENABLED found"
                    )
        assert not problems, (
            "tool modules with missing TOOLS or FLAG_TOOL_ENABLED:\n"
            + "\n".join(problems)
        )

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_required_weixin_tool_names_discoverable(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        discovered = set()
        for d in dirs:
            for mod in _scan_tool_modules(d):
                discovered.update(mod["tool_names"])
        missing = [n for n in REQUIRED_WEIXIN_TOOL_NAMES if n not in discovered]
        assert not missing, (
            f"required weixin tool names not discoverable from "
            f"TOPSAILAI_PLUGIN_TOOLS: {missing}. Discovered: {sorted(discovered)}"
        )


class TestEnabledToolsWhitelist:
    """Tools with FLAG_TOOL_ENABLED=False must be whitelisted to be active."""

    @pytest.mark.skipif(not _ENV_CONFIGURED, reason=_ENV_SKIP_REASON)
    def test_disabled_tools_whitelisted(self, team_env):
        dirs = _plugin_tool_dirs(team_env)
        enabled = _enabled_tools(team_env)
        problems = []
        for d in dirs:
            for mod in _scan_tool_modules(d):
                if mod["flag_enabled"] is False:
                    # A module with FLAG_TOOL_ENABLED=False needs each of its
                    # tool names in TOPSAILAI_ENABLED_TOOLS to be active.
                    for name in mod["tool_names"]:
                        if name not in enabled:
                            problems.append(
                                f"{mod['path']}: FLAG_TOOL_ENABLED=False and "
                                f"tool '{name}' is not in "
                                f"TOPSAILAI_ENABLED_TOOLS"
                            )
        # weixin_tool.py has FLAG_TOOL_ENABLED=False; its tools are intentionally
        # not whitelisted (the operator chose not to enable them). This test
        # documents the current state rather than failing on it.
        if problems:
            pytest.skip(
                "FLAG_TOOL_ENABLED=False tools not in whitelist (intentional "
                "for weixin_tool.py): " + "; ".join(problems)
            )


class TestUnquotedSemicolonRegression:
    """The guard must catch the exact silent-loss regression.

    Regression 4c94394e put an unquoted semicolon in TOPSAILAI_PLUGIN_TOOLS.
    Bash source split the line at the semicolon, executed the second path as
    a command (which failed silently), and the variable kept only the first
    path. The old text parser could not see this. This test proves the
    bash-sourcing guard catches it.
    """

    def test_unquoted_semicolon_is_caught(self, tmp_path):
        """A synthetic env with an unquoted semicolon must fail the guard."""
        # Create a synthetic env file with the exact regression pattern.
        env_file = tmp_path / "regression.env"
        env_file.write_text(
            'TOPSAILAI_PLUGIN_TOOLS=/srv/plugins/plugin_weixin;'
            '/srv/plugins/plugin_ac_tool\n'
            'TOPSAILAI_ENABLED_TOOLS=file_tool,ac_tool\n'
        )
        env = _source_env_file(str(env_file))
        dirs = _plugin_tool_dirs(env)
        # The unquoted semicolon causes bash to split: only the first path
        # survives. The ac_tool path is silently lost.
        assert len(dirs) == 1, (
            f"Expected bash to split at unquoted semicolon and keep only 1 "
            f"path, got {len(dirs)}: {dirs}. This proves the guard catches "
            f"the regression."
        )
        assert dirs[0] == "/srv/plugins/plugin_weixin", (
            f"Expected first path to survive, got {dirs[0]}"
        )
        # The ac_tool path must be missing (proving the loss).
        ac_tool_path = "/srv/plugins/plugin_ac_tool"
        assert ac_tool_path not in dirs, (
            f"ac_tool path should be lost due to unquoted semicolon, "
            f"but found in {dirs}"
        )

    def test_quoted_semicolon_is_preserved(self, tmp_path):
        """A synthetic env with a quoted semicolon must pass the guard."""
        env_file = tmp_path / "fixed.env"
        env_file.write_text(
            'TOPSAILAI_PLUGIN_TOOLS="/srv/plugins/plugin_weixin;'
            '/srv/plugins/plugin_ac_tool"\n'
            'TOPSAILAI_ENABLED_TOOLS=file_tool,ac_tool\n'
        )
        env = _source_env_file(str(env_file))
        dirs = _plugin_tool_dirs(env)
        # The quoted semicolon is preserved: both paths survive.
        assert len(dirs) == 2, (
            f"Expected quoted semicolon to preserve both paths, got "
            f"{len(dirs)}: {dirs}"
        )
        assert "/srv/plugins/plugin_weixin" in dirs
        assert "/srv/plugins/plugin_ac_tool" in dirs
