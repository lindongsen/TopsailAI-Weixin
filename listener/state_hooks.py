'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-24
Purpose: Run the operator's reaction scripts for one Agent Cluster state transition.

The watcher decides *when* a session changes state; a reaction script decides
*what* happens. The binding is a directory name, so adding a reaction is a new
file in a transition directory rather than an edit here. The layout mirrors the
Agent Cluster watch trigger:

    <root>/<previous>_to_<state>/<script>

A file whose name starts with `.` or `_` is skipped, so an operator can disable
one script without deleting it. An executable file runs directly, so the script
may be written in any language; a `.py` file without the executable bit runs
through this interpreter instead of being skipped, because a missing mode bit is
a packaging mistake rather than an intent.

Every script runs in its own process group with a bounded timeout, so a script
that spawns a helper cannot outlive the bound and one failing script cannot stop
the next one. The child environment is a whitelist: the listener's environment
carries the bot token path and other operator values a reaction has no business
reading.
'''

import os
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

TRANSITION_SEPARATOR = "_to_"
DEFAULT_TIMEOUT_S = 10.0
MIN_TIMEOUT_S = 1.0
MAX_TIMEOUT_S = 300.0
# One dispatch draws from one budget, so a directory of slow scripts cannot
# stall the watcher's poll loop for minutes. A script that spends the budget
# leaves nothing for the next one, which is the intended trade: a bounded total
# matters more than every script getting a turn.
DEFAULT_BUDGET_S = 30.0
# One transition directory is operator data, so the bound is a guard against a
# runaway directory rather than a limit on a normal deployment.
MAX_SCRIPTS_PER_TRANSITION = 8
# A script's output is a diagnostic, not a channel: it is capped so one noisy
# script cannot fill the listener log.
MAX_OUTPUT_CHARS = 2000

# The child environment is a whitelist, not a copy. The process basics keep a
# script runnable, and the listener configuration below is what a reaction needs
# to reach the bridge socket or the state directory. The bot token path is
# deliberately absent: a reaction has no reason to read the credential.
PASSTHROUGH_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TOPSAILAI_WEIXIN_STATE_DIR",
    "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
    "TOPSAILAI_WEIXIN_WORKSPACE",
    "TOPSAILAI_WEIXIN_ALLOWED_USERS",
    "TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT",
    "TOPSAILAI_WEIXIN_LOG_PATH",
    "TOPSAILAI_WEIXIN_AGENT_TARGET_PATH",
)

# The transition payload, one environment variable per field. The names carry
# the project prefix so a script can tell them from its own configuration.
PAYLOAD_ENV = {
    "previous_state": "TOPSAILAI_WEIXIN_HOOK_PREVIOUS_STATE",
    "state": "TOPSAILAI_WEIXIN_HOOK_STATE",
    "session_id": "TOPSAILAI_WEIXIN_HOOK_SESSION_ID",
    "session_name": "TOPSAILAI_WEIXIN_HOOK_SESSION_NAME",
    "endpoint": "TOPSAILAI_WEIXIN_HOOK_ENDPOINT",
    "workspace": "TOPSAILAI_WEIXIN_HOOK_WORKSPACE",
    "observed_at_ms": "TOPSAILAI_WEIXIN_HOOK_OBSERVED_AT_MS",
    "report": "TOPSAILAI_WEIXIN_HOOK_REPORT",
}

LogWrite = Callable[[str], None]


def clamp_timeout(value: float) -> float:
    """Return one script timeout inside the documented bounds.

    Args:
        value (float): The configured timeout in seconds.

    Returns:
        float: The timeout, clamped to the supported range.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if number != number or number <= 0:
        return DEFAULT_TIMEOUT_S
    return min(max(number, MIN_TIMEOUT_S), MAX_TIMEOUT_S)


def hook_files(root: str, transition: str) -> list[str]:
    """Return the scripts bound to one transition, in name order.

    Args:
        root (str): The reaction root directory.
        transition (str): The transition name, for example
            `running_to_waiting_input`.

    Returns:
        list[str]: Absolute script paths. An empty list means no reaction is
            bound to this transition, which is a normal configuration.
    """
    if not root or not transition:
        return []
    directory = os.path.join(root, transition)
    if not os.path.isdir(directory):
        return []
    selected = []
    for name in sorted(os.listdir(directory)):
        if name.startswith(".") or name.startswith("_"):
            continue
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        selected.append(path)
        if len(selected) >= MAX_SCRIPTS_PER_TRANSITION:
            break
    return selected


def hook_argv(path: str) -> list[str]:
    """Return the argv array that runs one script.

    Args:
        path (str): Absolute path of the script.

    Returns:
        list[str]: The argv array, or an empty list when the file cannot be run.
    """
    if os.access(path, os.X_OK):
        return [path]
    if path.endswith(".py"):
        return [sys.executable, path]
    return []


def build_env(payload: dict[str, Any], base: dict[str, str]) -> dict[str, str]:
    """Build the child environment for one script.

    Args:
        payload (dict[str, Any]): The transition payload.
        base (dict[str, str]): The listener's own environment.

    Returns:
        dict[str, str]: The whitelisted environment plus the payload variables.
    """
    env = {name: base[name] for name in PASSTHROUGH_ENV if base.get(name)}
    for field, name in PAYLOAD_ENV.items():
        value = payload.get(field, "")
        env[name] = "" if value is None else str(value)
    return env


def terminate_group(child: subprocess.Popen) -> None:
    """Kill one script and every process it started, then reap it.

    The script runs in its own session, so the group id equals its pid. Killing
    the group is what stops a script that spawned a helper, because killing only
    the direct child would leave that helper running past the bound.

    Args:
        child (subprocess.Popen): The running script process.
    """
    try:
        os.killpg(os.getpgid(child.pid), signal.SIGKILL)
    except OSError:
        pass
    try:
        child.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def run_hook(
    path: str,
    env: dict[str, str],
    timeout_s: float,
    log: LogWrite,
) -> bool:
    """Run one script under the timeout and log the outcome.

    Args:
        path (str): Absolute path of the script.
        env (dict[str, str]): The child environment.
        timeout_s (float): Seconds the script may run.
        log (LogWrite): Callable that records one diagnostic line.

    Returns:
        bool: True only when the script exited with status zero.
    """
    argv = hook_argv(path)
    if not argv:
        log(
            "state hook {} is not executable and is not a .py file; skipped".format(
                path
            )
        )
        return False
    # Output goes to an anonymous temporary file rather than a pipe, so a script
    # that writes without limit cannot fill memory; only the first
    # MAX_OUTPUT_CHARS bytes are read back.
    with tempfile.TemporaryFile() as output:
        try:
            child = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=os.path.dirname(path) or None,
                start_new_session=True,
            )
        except OSError as error:
            log(
                "state hook {} could not start: {}: {}".format(
                    path, type(error).__name__, error
                )
            )
            return False
        try:
            code = child.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            terminate_group(child)
            log(
                "state hook {} timed out after {}s; process group killed".format(
                    path, timeout_s
                )
            )
            return False
        output.seek(0)
        text = output.read(MAX_OUTPUT_CHARS).decode("utf-8", "replace").strip()
    if code != 0:
        log(
            "state hook {} exited {}: {}".format(
                path, code, text.replace("\n", " | ") or "no output"
            )
        )
        return False
    log(
        "state hook {} ok{}".format(
            path, ": " + text.replace("\n", " | ") if text else ""
        )
    )
    return True


class StateHookRunner:
    """Run the reaction scripts bound to one state transition.

    The runner owns no process and no socket. It reads one directory per
    transition and runs each script in its own process group, so one failing
    script never stops the next one and never changes the watcher's report
    outcome.
    """

    def __init__(
        self,
        root: str = "",
        timeout_s: float = DEFAULT_TIMEOUT_S,
        budget_s: float = DEFAULT_BUDGET_S,
        enabled: bool = True,
        log: LogWrite | None = None,
    ) -> None:
        """Store the reaction root, the timeout and the switch.

        Args:
            root (str): The reaction root directory. Empty disables discovery.
            timeout_s (float): Seconds one script may run.
            budget_s (float): Seconds one dispatch may spend across all scripts.
            enabled (bool): False skips every script without touching the disk.
            log (LogWrite | None): Callable that records one diagnostic line.
        """
        self._root = (root or "").strip()
        self._timeout_s = clamp_timeout(timeout_s)
        self._budget_s = clamp_timeout(budget_s)
        self._enabled = bool(enabled)
        self._log = log or (lambda _message: None)
        self._scripts = 0
        self._failures = 0

    @property
    def enabled(self) -> bool:
        """Return whether the runner is switched on.

        Returns:
            bool: The configured switch.
        """
        return self._enabled

    @property
    def root(self) -> str:
        """Return the reaction root directory.

        Returns:
            str: The root, or an empty string when none is configured.
        """
        return self._root

    @property
    def timeout_s(self) -> float:
        """Return the resolved per-script timeout.

        Returns:
            float: The timeout in seconds.
        """
        return self._timeout_s

    @property
    def stats(self) -> dict[str, int]:
        """Return the counters a status reply reports.

        Returns:
            dict[str, int]: Scripts attempted and scripts that failed.
        """
        return {"scripts": self._scripts, "failures": self._failures}

    def run(self, transition: str, payload: dict[str, Any]) -> int:
        """Run every script bound to one transition.

        Args:
            transition (str): The transition name, for example
                `running_to_waiting_input`.
            payload (dict[str, Any]): The transition payload.

        Returns:
            int: The number of scripts that exited zero.
        """
        if not self._enabled or not self._root:
            return 0
        files = hook_files(self._root, transition)
        if not files:
            return 0
        env = build_env(payload, os.environ)
        deadline = time.monotonic() + self._budget_s
        ran = 0
        for path in files:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._failures += 1
                self._log(
                    "state hook {} skipped: the {}s dispatch budget is spent".format(
                        path, self._budget_s
                    )
                )
                continue
            self._scripts += 1
            if run_hook(path, env, min(self._timeout_s, remaining), self._log):
                ran += 1
            else:
                self._failures += 1
        self._log(
            "state hooks for {}: {} of {} scripts ran".format(
                transition, ran, len(files)
            )
        )
        return ran
