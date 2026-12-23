'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-24
Purpose: Unit tests for the reaction scripts bound to a state transition.

The runner is the generic half of the state-change mechanism: a script under
`<root>/<previous>_to_<state>/` is a reaction, and adding one is a new file
rather than a code change. The tests pin the rules that keep that safe: a
disabled runner touches nothing, a failing script never stops the next one, a
script that spawns a helper cannot outlive its timeout, and the child
environment carries the payload but not the listener's credentials.
'''

import os
import sys
import time

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "listener"))
)

from state_hooks import (  # noqa: E402
    MAX_SCRIPTS_PER_TRANSITION,
    StateHookRunner,
    build_env,
    clamp_timeout,
    hook_argv,
    hook_files,
    run_hook,
)


def write_script(directory, name, body, executable=True):
    """Write one reaction script and return its absolute path."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    mode = 0o755 if executable else 0o644
    os.chmod(path, mode)
    return path


def test_clamp_timeout_bounds_the_value():
    assert clamp_timeout(0) == 10.0
    assert clamp_timeout(-5) == 10.0
    assert clamp_timeout("not-a-number") == 10.0
    assert clamp_timeout(0.1) == 1.0
    assert clamp_timeout(9999) == 300.0
    assert clamp_timeout(5) == 5.0


def test_hook_files_skips_dot_and_underscore_names(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    write_script(str(directory), "b.sh", "#!/bin/sh\nexit 0\n")
    write_script(str(directory), "a.sh", "#!/bin/sh\nexit 0\n")
    write_script(str(directory), ".disabled.sh", "#!/bin/sh\nexit 0\n")
    write_script(str(directory), "_draft.sh", "#!/bin/sh\nexit 0\n")
    os.makedirs(str(directory / "nested"), exist_ok=True)

    selected = hook_files(str(tmp_path), "running_to_waiting_input")
    assert [os.path.basename(path) for path in selected] == ["a.sh", "b.sh"]


def test_hook_files_is_bounded(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    for index in range(MAX_SCRIPTS_PER_TRANSITION + 3):
        write_script(str(directory), f"{index:02d}.sh", "#!/bin/sh\nexit 0\n")

    selected = hook_files(str(tmp_path), "running_to_waiting_input")
    assert len(selected) == MAX_SCRIPTS_PER_TRANSITION


def test_hook_files_returns_empty_for_an_unknown_transition(tmp_path):
    assert hook_files(str(tmp_path), "running_to_waiting_input") == []
    assert hook_files("", "running_to_waiting_input") == []
    assert hook_files(str(tmp_path), "") == []


def test_hook_argv_runs_an_executable_directly(tmp_path):
    path = write_script(str(tmp_path), "a.sh", "#!/bin/sh\nexit 0\n")
    assert hook_argv(path) == [path]


def test_hook_argv_falls_back_to_the_interpreter_for_a_python_file(tmp_path):
    path = write_script(str(tmp_path), "a.py", "print('hi')\n", executable=False)
    assert hook_argv(path) == [sys.executable, path]


def test_hook_argv_refuses_a_non_executable_non_python_file(tmp_path):
    path = write_script(str(tmp_path), "a.txt", "hello\n", executable=False)
    assert hook_argv(path) == []


def test_build_env_whitelists_and_carries_the_payload():
    base = {
        "PATH": "/usr/bin",
        "TOPSAILAI_WEIXIN_STATE_DIR": "/tmp/state",
        "TOPSAILAI_WEIXIN_BOT_TOKEN_PATH": "/secret/token",
        "UNRELATED": "value",
    }
    payload = {
        "transition": "running_to_waiting_input",
        "previous_state": "running",
        "state": "waiting_input",
        "session_id": "wa-1",
        "session_name": "demo",
        "endpoint": "ac.test",
        "workspace": "/tmp/work",
        "observed_at_ms": 1797997424167,
        "report": "Agent Cluster session state",
    }

    env = build_env(payload, base)
    assert env["PATH"] == "/usr/bin"
    assert env["TOPSAILAI_WEIXIN_STATE_DIR"] == "/tmp/state"
    assert env["TOPSAILAI_WEIXIN_HOOK_SESSION_ID"] == "wa-1"
    assert env["TOPSAILAI_WEIXIN_HOOK_STATE"] == "waiting_input"
    assert env["TOPSAILAI_WEIXIN_HOOK_PREVIOUS_STATE"] == "running"
    assert env["TOPSAILAI_WEIXIN_HOOK_OBSERVED_AT_MS"] == "1797997424167"
    assert "TOPSAILAI_WEIXIN_BOT_TOKEN_PATH" not in env
    assert "UNRELATED" not in env


def test_run_hook_reports_success_and_captures_output(tmp_path):
    lines = []
    path = write_script(str(tmp_path), "ok.sh", "#!/bin/sh\necho hello\n")
    assert run_hook(path, {"PATH": os.environ["PATH"]}, 5.0, lines.append) is True
    assert any("ok" in line and "hello" in line for line in lines)


def test_run_hook_reports_a_non_zero_exit(tmp_path):
    lines = []
    path = write_script(str(tmp_path), "bad.sh", "#!/bin/sh\necho boom\nexit 3\n")
    assert run_hook(path, {"PATH": os.environ["PATH"]}, 5.0, lines.append) is False
    assert any("exited 3" in line and "boom" in line for line in lines)


def test_run_hook_kills_the_whole_process_group_on_timeout(tmp_path):
    """A script that spawns a helper must not leave the helper running."""
    lines = []
    marker = tmp_path / "helper.pid"
    path = write_script(
        str(tmp_path),
        "slow.sh",
        "#!/bin/sh\nsleep 60 &\necho $! > {}\nwait\n".format(marker),
    )
    started = time.monotonic()
    assert run_hook(path, {"PATH": os.environ["PATH"]}, 1.0, lines.append) is False
    elapsed = time.monotonic() - started
    assert elapsed < 10.0
    assert any("timed out" in line for line in lines)

    helper_pid = int(marker.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(helper_pid, 0)
        except OSError:
            alive = False
            break
        time.sleep(0.1)
    assert alive is False


def test_the_runner_is_off_when_disabled(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    marker = tmp_path / "ran"
    write_script(
        str(directory),
        "a.sh",
        "#!/bin/sh\ntouch {}\n".format(marker),
    )
    runner = StateHookRunner(root=str(tmp_path), enabled=False)
    assert runner.run("running_to_waiting_input", {}) == 0
    assert not marker.exists()


def test_the_runner_runs_every_script_and_isolates_a_failure(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_script(str(directory), "01-fail.sh", "#!/bin/sh\nexit 1\n")
    write_script(str(directory), "02-ok.sh", "#!/bin/sh\ntouch {}\n".format(first))
    write_script(str(directory), "03-ok.sh", "#!/bin/sh\ntouch {}\n".format(second))

    lines = []
    runner = StateHookRunner(root=str(tmp_path), log=lines.append)
    assert runner.run("running_to_waiting_input", {}) == 2
    assert first.exists() and second.exists()
    assert runner.stats == {"scripts": 3, "failures": 1}
    assert any("2 of 3 scripts ran" in line for line in lines)


def test_the_runner_passes_the_payload_to_the_script(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    out = tmp_path / "payload.txt"
    write_script(
        str(directory),
        "a.sh",
        "#!/bin/sh\nprintf '%s|%s' \"$TOPSAILAI_WEIXIN_HOOK_SESSION_ID\" "
        "\"$TOPSAILAI_WEIXIN_HOOK_STATE\" > {}\n".format(out),
    )
    runner = StateHookRunner(root=str(tmp_path))
    assert runner.run(
        "running_to_waiting_input",
        {"session_id": "wa-1", "state": "waiting_input"},
    ) == 1
    assert out.read_text(encoding="utf-8") == "wa-1|waiting_input"


def test_the_runner_skips_a_script_once_the_budget_is_spent(tmp_path):
    directory = tmp_path / "running_to_waiting_input"
    marker = tmp_path / "ran"
    write_script(str(directory), "01-slow.sh", "#!/bin/sh\nsleep 5\n")
    write_script(str(directory), "02-ok.sh", "#!/bin/sh\ntouch {}\n".format(marker))

    lines = []
    runner = StateHookRunner(root=str(tmp_path), timeout_s=5.0, budget_s=1.0, log=lines.append)
    assert runner.run("running_to_waiting_input", {}) == 0
    assert not marker.exists()
    assert any("budget is spent" in line for line in lines)


def test_the_runner_returns_zero_for_a_transition_with_no_directory(tmp_path):
    runner = StateHookRunner(root=str(tmp_path))
    assert runner.run("running_to_waiting_input", {}) == 0
    assert runner.stats == {"scripts": 0, "failures": 0}
