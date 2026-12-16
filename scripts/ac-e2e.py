#!/usr/bin/env python3
# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-27
# Purpose: Manual end-to-end check of the /ac persistent Agent Cluster terminal.
#
# This script drives the real AcTerminal against a real tmux server and a real
# `topsailai2 -i` REPL. It uses a dedicated socket and a dedicated session name
# under the project temporary folder, so it can never reach the production tmux
# server or the production bridge session.
#
# It verifies the lifecycle the unit tests cannot: that a session is created,
# reused, and recreated only after a proven absence, and that the operator's text
# reaches the REPL unchanged so the REPL's own scope and policy decide the result.
#
# Run it from the project folder:
#
#     python3 scripts/ac-e2e.py
#
# Evidence is written to .tmp/ac-e2e/e2e.log, not to the terminal scrollback.

import os
import re
import subprocess
import sys
import time

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_DIR, "listener"))

from ac_terminal import AcError, AcTerminal, resolve_executable  # noqa: E402

WORK_DIR = os.path.join(PROJECT_DIR, ".tmp", "ac-e2e")
SOCKET_PATH = os.path.join(WORK_DIR, "ac.tmux.sock")
STATE_PATH = os.path.join(WORK_DIR, "ac.session.json")
LOG_PATH = os.path.join(WORK_DIR, "e2e.log")
SESSION_NAME = "ac-e2e"

RESULTS = []


def log(text):
    """Append one line to the evidence file and echo it."""
    line = f"[{time.strftime('%H:%M:%S')}] {text}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def check(name, condition, detail=""):
    """Record one assertion result."""
    status = "PASS" if condition else "FAIL"
    RESULTS.append((name, condition))
    log(f"{status} {name}" + (f" :: {detail}" if detail else ""))


def kill_server(tmux_path):
    """Stop only the tmux server that owns this script's dedicated socket."""
    subprocess.run(
        [tmux_path, "-S", SOCKET_PATH, "kill-server"],
        capture_output=True,
        text=True,
        timeout=15,
    )


def first_endpoint_id(output):
    """Return the first endpoint id from an `endpoints` table, or an empty string.

    The table is machine-specific, so the id is read from the output instead of
    being hardcoded. A row looks like `ac.ai-dev  │ ai-dev  │ ...`.
    """
    for line in output.splitlines():
        match = re.match(r"^([A-Za-z0-9][\w.\-]*)\s+│", line)
        if match and match.group(1).lower() not in ("endpoint_id", "no"):
            return match.group(1)
    return ""


def main():
    """Run the lifecycle checks in order."""
    os.makedirs(WORK_DIR, exist_ok=True)
    open(LOG_PATH, "w", encoding="utf-8").close()

    try:
        cli_path = resolve_executable("topsailai2")
        tmux_path = resolve_executable("tmux")
    except AcError as error:
        log(f"FAIL resolve executables :: {error}")
        return 1

    log(f"cli  = {cli_path}")
    log(f"tmux = {tmux_path}")
    log(f"socket = {SOCKET_PATH}")
    log(f"state  = {STATE_PATH}")

    # Start from a known clean socket so the first observation is a real absence.
    kill_server(tmux_path)
    for path in (SOCKET_PATH, STATE_PATH):
        if os.path.exists(path):
            log(f"removing stale artifact {path}")
            os.remove(path)

    terminal = AcTerminal(
        cli_path=cli_path,
        tmux_path=tmux_path,
        socket_path=SOCKET_PATH,
        state_path=STATE_PATH,
        session_name=SESSION_NAME,
        timeout_s=45.0,
        log=None,
    )

    # Check 1: nothing is running yet.
    state = terminal.observe()
    check("observe reports absent before any session exists", state == "absent", state)

    # Check 2: the first command creates the session and returns visible output.
    result = terminal.run("list")
    check("first command succeeds", result.ok, result.error)
    check("first command reports that it created the session", result.created, "")
    check(
        "first command returns visible text",
        bool(result.output.strip()),
        result.output[:200],
    )
    check(
        "first command settles at a ready prompt",
        result.terminal_state == "ready",
        result.terminal_state,
    )

    # Check 3: the session is alive and the next command reuses it.
    check("observe reports alive after creation", terminal.observe() == "alive", "")
    reused = terminal.run("list")
    check("second command succeeds", reused.ok, reused.error)
    check(
        "second command reuses the session instead of creating one",
        not reused.created,
        "",
    )

    # Check 4: `!` text reaches the REPL unchanged, and the REPL's own scope rule
    # answers. In workspace scope the REPL refuses because no scope is selected;
    # that refusal is the REPL's decision and must be surfaced, not swallowed.
    bang_workspace = terminal.run("! echo hello")
    check("bang command in workspace scope is answered", bang_workspace.ok, bang_workspace.error)
    check(
        "bang command in workspace scope surfaces the REPL scope rule",
        "scope" in bang_workspace.output.lower(),
        bang_workspace.output[:300],
    )

    # Check 5: in endpoint scope the same text produces a real command receipt,
    # which proves the text arrived intact and the endpoint policy decided it.
    endpoints = terminal.run("endpoints")
    check("endpoints command succeeds", endpoints.ok, endpoints.error)
    endpoint_id = first_endpoint_id(endpoints.output)
    check("an endpoint id was discovered", bool(endpoint_id), endpoint_id)

    if endpoint_id:
        entered = terminal.run(f"cd {endpoint_id}")
        check("cd into an endpoint succeeds", entered.ok, entered.error)
        bang_endpoint = terminal.run("! echo hello")
        check("bang command in endpoint scope is answered", bang_endpoint.ok, bang_endpoint.error)
        check(
            "bang command in endpoint scope returns a command receipt",
            "commandid" in bang_endpoint.output.lower(),
            bang_endpoint.output[:400],
        )
        check(
            "bang command receipt states a status",
            "status:" in bang_endpoint.output.lower(),
            bang_endpoint.output[:400],
        )

    # Check 6: a proven absence authorises exactly one replacement.
    kill_server(tmux_path)
    time.sleep(0.5)
    check(
        "observe reports absent after the server is stopped",
        terminal.observe() == "absent",
        "",
    )
    recreated = terminal.run("list")
    check("command after loss succeeds", recreated.ok, recreated.error)
    check(
        "command after loss reports that it created a replacement",
        recreated.created,
        "",
    )

    # Check 7: `stop` is surfaced, never silently consumed. With no live session
    # the REPL answers with a usage or scope error; with a live session it asks
    # for confirmation. Either way the bridge must report what the REPL said.
    stop = terminal.run("stop")
    check("stop is answered", stop.ok, stop.error)
    check("stop returns visible text", bool(stop.output.strip()), stop.output[:300])
    if stop.awaiting_confirmation:
        log("stop reached the confirmation prompt; answering n to leave it cleanly")
        answer = terminal.run("n")
        check("confirmation answer is accepted", answer.ok, answer.error)
        check(
            "confirmation answer settles the terminal",
            answer.terminal_state == "ready",
            answer.terminal_state,
        )
    else:
        log("no live session existed, so stop reported the REPL scope rule instead")

    # Cleanup: stop only this script's dedicated tmux server.
    kill_server(tmux_path)
    log("cleaned up the dedicated tmux server")

    failed = [name for name, ok in RESULTS if not ok]
    log(f"summary: {len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    if failed:
        for name in failed:
            log(f"failed check: {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
