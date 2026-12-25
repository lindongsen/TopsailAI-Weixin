'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Unit tests for the persistent Agent Cluster terminal used by `/ac`.

The tmux boundary is replaced by a scripted fake, so these tests never start a
real terminal and never depend on a live cluster. The fake reproduces the
measured behaviour that matters: scope-dependent prompts, the `answer>`
confirmation prompt, and a capture that grows as output is produced.
'''

import json
import os

import pytest

import ac_pane
import ac_terminal
from ac_terminal import (
    AcError,
    AcTerminal,
    STATE_ABSENT,
    STATE_ALIVE,
    STATE_UNKNOWN,
    TERMINAL_AWAITING_CONFIRMATION,
    TERMINAL_BUSY,
    TERMINAL_INTERACTIVE,
    TERMINAL_READY,
    TERMINAL_UNKNOWN,
    _cap,
    _last_prompt,
    resolve_executable,
)


class FakeTmux:
    """A scripted tmux that answers from a mutable pane buffer."""

    def __init__(self, pane="workspace>", alive=True, absent_detail="no server running"):
        """Create a fake with one pane and a liveness answer.

        Args:
            pane (str): The initial pane content.
            alive (bool): Whether `has-session` reports a live session.
            absent_detail (str): The stderr used when the session is absent.
        """
        self.pane = pane
        self.alive = alive
        self.absent_detail = absent_detail
        self.calls = []
        self.created = 0
        self.sent = []
        self.fail_capture = False
        self.unknown_liveness = False
        # Text appended to the pane when a command is submitted.
        self.reply = ""

    def __call__(self, args, timeout_s=10.0):
        """Answer one tmux invocation.

        Args:
            args (list[str]): The tmux arguments after the socket option.
            timeout_s (float): Ignored by the fake.

        Returns:
            tuple[int, str, str]: Exit code, stdout, and stderr.
        """
        self.calls.append(list(args))
        verb = args[0]

        if verb == "has-session":
            if self.unknown_liveness:
                return 1, "", "unexpected internal failure"
            if self.alive:
                return 0, "", ""
            return 1, "", self.absent_detail

        if verb == "new-session":
            self.created += 1
            self.alive = True
            self.pane = "workspace>"
            return 0, "", ""

        if verb == "set-option":
            return 0, "", ""

        if verb == "capture-pane":
            if self.fail_capture:
                return 1, "", "capture failed"
            return 0, self.pane, ""

        if verb == "send-keys":
            if "-l" in args:
                text = args[-1]
                self.sent.append(text)
                # The REPL echoes the typed text on the prompt line itself.
                lines = self.pane.splitlines()
                if lines:
                    lines[-1] = f"{lines[-1].rstrip()} {text}"
                self.pane = "\n".join(lines)
                return 0, "", ""
            # The Enter key: append the scripted reply, then a prompt unless the
            # reply already ends at one, which is how a confirmation question
            # leaves the terminal at `answer>`.
            lines = self.pane.splitlines()
            if self.reply:
                lines.extend(self.reply.splitlines())
            last = lines[-1].rstrip() if lines else ""
            if not ac_pane.PROMPT_PATTERN.match(last):
                lines.append("workspace>")
            self.pane = "\n".join(lines)
            return 0, "", ""

        return 0, "", ""


def make_terminal(tmp_path, fake, **overrides):
    """Build a terminal bound to a fake tmux.

    Args:
        tmp_path: pytest temporary directory.
        fake (FakeTmux): The scripted tmux.
        **overrides: Constructor overrides.

    Returns:
        AcTerminal: The terminal under test.
    """
    terminal = AcTerminal(
        cli_path="/usr/bin/topsailai2",
        tmux_path="/usr/bin/tmux",
        socket_path=str(tmp_path / "ac.tmux.sock"),
        state_path=str(tmp_path / "ac.session.json"),
        timeout_s=overrides.pop("timeout_s", 0.5),
        max_output_chars=overrides.pop("max_output_chars", 3500),
        **overrides,
    )
    terminal._tmux = fake
    return terminal


def test_last_prompt_recognises_every_scope():
    """Every measured prompt shape is recognised, including trailing padding."""
    assert _last_prompt("output\nworkspace>   ") == "workspace>"
    assert _last_prompt("output\nendpoint[host-a/ac.1]>  ") == "endpoint[host-a/ac.1]>"
    assert _last_prompt("output\nsession[host-a/wa-1]>") == "session[host-a/wa-1]>"
    assert _last_prompt("output\nanswer>") == "answer>"


def test_last_prompt_rejects_output_lines():
    """A line that is not a prompt is not mistaken for one."""
    assert _last_prompt("error: invalid arguments\nusage: stop [session]") == ""
    assert _last_prompt("") == ""
    assert _last_prompt("   \n  ") == ""


def test_cap_keeps_head_and_tail_with_a_counted_marker():
    """An oversized result keeps both ends and names the dropped count."""
    text = "HEAD" + "x" * 92 + "TAIL"
    capped = _cap(text, 40)

    assert len(capped) == 40
    assert capped.startswith("HEAD")
    assert capped.endswith("TAIL")
    assert "\n... [truncated 90 chars] ...\n" in capped


def test_cap_does_not_drop_the_tail():
    """Control: the old drop-the-tail cut would fail this assertion.

    The operator needs the last lines of a command result, so a cap that keeps
    only a prefix is a defect even when the length is within the budget.
    """
    text = "first-line\n" + "middle\n" * 50 + "last-line"
    capped = _cap(text, 120)

    assert capped.startswith("first-line")
    assert capped.endswith("last-line")
    assert len(capped) <= 120


def test_cap_uses_the_bare_marker_when_the_budget_is_tiny():
    """A budget too small for the counted marker still states the truncation."""
    capped = _cap("x" * 100, 20)

    assert capped.endswith(ac_pane.BARE_TRUNCATION_MARKER)
    assert capped.startswith("xx")
    assert len(capped) == 20


def test_cap_never_returns_a_silent_cut():
    """A budget below the marker length yields the marker, never bare text."""
    capped = _cap("x" * 100, 5)

    assert capped == ac_pane.BARE_TRUNCATION_MARKER


def test_cap_keeps_short_text():
    """Text inside the budget is returned unchanged."""
    assert _cap("short", 40) == "short"


def test_resolve_executable_uses_which(monkeypatch):
    """A bare name is resolved through PATH."""
    monkeypatch.setattr(
        ac_terminal.shutil, "which", lambda name, path=None: "/usr/bin/" + name
    )
    assert resolve_executable("tmux") == "/usr/bin/tmux"


def test_resolve_executable_searches_system_directories(monkeypatch):
    """A command in a standard sbin directory is found without configuration.

    The service PATH omits /usr/local/sbin and a login profile is not guaranteed
    to add it, so the default command would otherwise be undiscoverable even
    though it is installed.
    """
    calls = []

    def fake_which(name, path=None):
        calls.append(path)
        if path is None:
            return None
        return "/usr/local/sbin/" + name if "/usr/local/sbin" in path else None

    monkeypatch.setattr(ac_terminal.shutil, "which", fake_which)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    assert resolve_executable("topsailai2") == "/usr/local/sbin/topsailai2"
    assert len(calls) == 2
    assert "/usr/local/sbin" in calls[1]


def test_resolve_executable_accepts_absolute_path(tmp_path):
    """A configured absolute path is used when it is executable."""
    binary = tmp_path / "topsailai2"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(binary, 0o755)
    assert resolve_executable(str(binary)) == str(binary)


def test_resolve_executable_rejects_missing_absolute_path(tmp_path):
    """A configured path that does not exist is an error, not a fallback."""
    with pytest.raises(AcError):
        resolve_executable(str(tmp_path / "missing"))


def test_resolve_executable_falls_back_to_login_shell(monkeypatch):
    """A login shell is consulted when PATH does not contain the command."""
    monkeypatch.setattr(ac_terminal.shutil, "which", lambda name, path=None: None)

    class Completed:
        returncode = 0
        stdout = "/usr/local/sbin/topsailai2\n"

    monkeypatch.setattr(
        ac_terminal.subprocess, "run", lambda *a, **k: Completed()
    )
    monkeypatch.setattr(ac_terminal.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(ac_terminal.os, "access", lambda path, mode: True)
    assert resolve_executable("topsailai2") == "/usr/local/sbin/topsailai2"


def test_resolve_executable_reports_searched_path(monkeypatch):
    """An unresolvable command names the command and the PATH that was searched."""
    monkeypatch.setattr(ac_terminal.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(
        ac_terminal.subprocess,
        "run",
        lambda *a, **k: (_ for _ in ()).throw(OSError("no shell")),
    )
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    with pytest.raises(AcError) as error:
        resolve_executable("topsailai2")
    assert "topsailai2" in str(error.value)
    assert "/usr/bin:/bin" in str(error.value)


def test_observe_reports_alive(tmp_path):
    """A zero exit from has-session means the session is alive."""
    fake = FakeTmux(alive=True)
    assert make_terminal(tmp_path, fake).observe() == STATE_ALIVE


def test_observe_reports_absent_on_known_message(tmp_path):
    """A recognised absence message proves the session is gone."""
    fake = FakeTmux(alive=False, absent_detail="can't find session: ac")
    assert make_terminal(tmp_path, fake).observe() == STATE_ABSENT


def test_observe_reports_unknown_on_other_failure(tmp_path):
    """Any other failure is uncertainty, never absence."""
    fake = FakeTmux(alive=False, absent_detail="permission denied")
    assert make_terminal(tmp_path, fake).observe() == STATE_UNKNOWN


def test_ensure_adopts_live_session(tmp_path):
    """An alive session is adopted and no second session is created."""
    fake = FakeTmux(alive=True)
    terminal = make_terminal(tmp_path, fake)
    state, created = terminal.ensure()
    assert state == STATE_ALIVE
    assert created is False
    assert fake.created == 0


def test_ensure_creates_only_after_proven_absence(tmp_path):
    """A proven absence authorises exactly one creation."""
    fake = FakeTmux(alive=False)
    terminal = make_terminal(tmp_path, fake)
    state, created = terminal.ensure()
    assert state == STATE_ALIVE
    assert created is True
    assert fake.created == 1


def test_ensure_never_creates_on_unknown_state(tmp_path):
    """An uncertain observation never authorises a replacement."""
    fake = FakeTmux(alive=False, absent_detail="weird failure")
    terminal = make_terminal(tmp_path, fake)
    state, created = terminal.ensure()
    assert state == STATE_UNKNOWN
    assert created is False
    assert fake.created == 0


def test_run_returns_visible_output(tmp_path):
    """A completed command returns its output without the echo or the prompt."""
    fake = FakeTmux(alive=True, pane="workspace>")
    fake.reply = "ENDPOINT_ID  HOSTNAME\nac.1         host-a"
    terminal = make_terminal(tmp_path, fake)

    result = terminal.run("endpoints")

    assert result.ok is True
    assert "ac.1" in result.output
    assert "endpoints" not in result.output
    assert "workspace>" not in result.output
    assert result.terminal_state == TERMINAL_READY


def test_run_sends_text_literally(tmp_path):
    """The command text is sent with the literal flag, never as key names."""
    fake = FakeTmux(alive=True)
    fake.reply = "ok"
    terminal = make_terminal(tmp_path, fake)

    terminal.run("! id")

    literal_calls = [call for call in fake.calls if call[0] == "send-keys" and "-l" in call]
    assert literal_calls
    assert literal_calls[0][-1] == "! id"


def test_run_rejects_empty_command(tmp_path):
    """An empty command is a usage error and sends nothing."""
    fake = FakeTmux(alive=True)
    terminal = make_terminal(tmp_path, fake)

    result = terminal.run("   ")

    assert result.ok is False
    assert "Usage" in result.error
    assert fake.sent == []


def test_run_reports_timeout_and_records_busy(tmp_path):
    """A command that never returns to a prompt is reported as a timeout."""
    fake = FakeTmux(alive=True, pane="workspace>")
    terminal = make_terminal(tmp_path, fake, timeout_s=0.3)

    # The Enter handler appends a prompt, so the pane is replaced by a capture
    # that never shows one.
    original = fake.__call__

    def stuck(args, timeout_s=10.0):
        code, out, err = original(args, timeout_s)
        if args[0] == "capture-pane":
            return 0, "still working, no prompt here", ""
        return code, out, err

    terminal._tmux = stuck

    result = terminal.run("logs -f")

    assert result.ok is False
    assert result.timed_out is True
    assert result.terminal_state == TERMINAL_BUSY
    with open(tmp_path / "ac.session.json", encoding="utf-8") as handle:
        assert json.load(handle)["state"] == TERMINAL_BUSY


def test_run_does_not_accept_the_stale_prompt(tmp_path):
    """A pane that never changes must time out, not report a finished command.

    The pane still shows the previous prompt until the REPL echoes the typed
    line. Accepting that stale prompt would report a running command as complete
    and let the next message be typed into it.
    """
    fake = FakeTmux(alive=True, pane="workspace>")
    terminal = make_terminal(tmp_path, fake, timeout_s=0.3)

    original = fake.__call__

    def frozen(args, timeout_s=10.0):
        # The typed line is never echoed, so the capture never changes.
        if args[0] == "send-keys":
            return 0, "", ""
        return original(args, timeout_s)

    terminal._tmux = frozen

    result = terminal.run("list")

    assert result.ok is False
    assert result.timed_out is True
    assert result.terminal_state == TERMINAL_BUSY


def test_run_detects_confirmation_prompt(tmp_path):
    """A confirmation question is reported and recorded, not treated as output."""
    fake = FakeTmux(alive=True, pane="endpoint[host-a/ac.1]>")
    fake.reply = "model set Kimi? Confirm model set? [y/N]\nanswer>"
    terminal = make_terminal(tmp_path, fake)

    result = terminal.run("model set 1")

    assert result.ok is True
    assert result.awaiting_confirmation is True
    assert result.terminal_state == TERMINAL_AWAITING_CONFIRMATION
    assert "/ac y" in result.output
    with open(tmp_path / "ac.session.json", encoding="utf-8") as handle:
        assert json.load(handle)["state"] == TERMINAL_AWAITING_CONFIRMATION


def test_run_refuses_other_commands_while_confirmation_pending(tmp_path):
    """A pending confirmation refuses every command except an answer."""
    fake = FakeTmux(alive=True)
    terminal = make_terminal(tmp_path, fake)
    terminal._record(TERMINAL_AWAITING_CONFIRMATION, command="model set 1")

    result = terminal.run("list")

    assert result.ok is False
    assert result.awaiting_confirmation is True
    assert fake.sent == []


def test_run_accepts_answer_while_confirmation_pending(tmp_path):
    """An answer is accepted and reaches the terminal."""
    fake = FakeTmux(alive=True, pane="answer>")
    fake.reply = "model set cancelled"
    terminal = make_terminal(tmp_path, fake)
    terminal._record(TERMINAL_AWAITING_CONFIRMATION, command="model set 1")

    result = terminal.run("n")

    assert result.ok is True
    assert fake.sent == ["n"]
    assert result.terminal_state == TERMINAL_READY


def test_run_detects_interactive_step(tmp_path):
    """A sub-prompt such as `start.endpoint>` is reported as an interactive step."""
    fake = FakeTmux(alive=True, pane="workspace>")
    fake.reply = (
        "1. host-a / ac.1 / ac.1\n"
        "Choose an endpoint number or enter an endpoint ID; empty/cancel cancels.\n"
        "start.endpoint>"
    )
    terminal = make_terminal(tmp_path, fake)

    result = terminal.run("start")

    assert result.ok is True
    assert result.terminal_state == TERMINAL_INTERACTIVE
    assert result.awaiting_confirmation is False
    assert "/ac cancel" in result.output
    with open(tmp_path / "ac.session.json", encoding="utf-8") as handle:
        assert json.load(handle)["state"] == TERMINAL_INTERACTIVE


def test_run_refuses_commands_inside_interactive_step(tmp_path):
    """An interactive step would consume the next line, so it is refused."""
    fake = FakeTmux(alive=True, pane="start.endpoint>")
    terminal = make_terminal(tmp_path, fake)
    terminal._record(TERMINAL_INTERACTIVE, command="start")

    result = terminal.run("list")

    assert result.ok is False
    assert result.terminal_state == TERMINAL_INTERACTIVE
    assert fake.sent == []


def test_run_forwards_cancel_inside_interactive_step(tmp_path):
    """The documented cancel token is forwarded to leave the step."""
    fake = FakeTmux(alive=True, pane="start.endpoint>")
    fake.reply = "start cancelled"
    terminal = make_terminal(tmp_path, fake)
    terminal._record(TERMINAL_INTERACTIVE, command="start")

    result = terminal.run("cancel")

    assert result.ok is True
    assert fake.sent == ["cancel"]
    assert result.terminal_state == TERMINAL_READY


def test_settled_prompt_pattern_accepts_only_idle_prompts():
    """Only the idle scope prompts count as a finished command."""
    assert ac_terminal.SETTLED_PROMPT_PATTERN.match("workspace>")
    assert ac_terminal.SETTLED_PROMPT_PATTERN.match("endpoint[host-a/ac.1]>")
    assert ac_terminal.SETTLED_PROMPT_PATTERN.match("session[host-a/wa-1]>")
    assert not ac_terminal.SETTLED_PROMPT_PATTERN.match("answer>")
    assert not ac_terminal.SETTLED_PROMPT_PATTERN.match("start.endpoint>")
    assert not ac_terminal.SETTLED_PROMPT_PATTERN.match("start.folder>")


def test_run_caps_long_output(tmp_path):
    """Output above the cap keeps its head and tail with an explicit marker."""
    fake = FakeTmux(alive=True)
    fake.reply = "\n".join("line-%03d" % index for index in range(400))
    terminal = make_terminal(tmp_path, fake, max_output_chars=200)

    result = terminal.run("help all")

    assert result.ok is True
    assert len(result.output) == 200
    assert result.output.startswith("line-000")
    assert result.output.endswith("line-399")
    assert "[truncated " in result.output


def test_run_reports_unknown_state_without_sending(tmp_path):
    """An unknown terminal state sends nothing and starts nothing."""
    fake = FakeTmux(alive=False, absent_detail="unexpected internal failure")
    terminal = make_terminal(tmp_path, fake)

    result = terminal.run("list")

    assert result.ok is False
    assert result.terminal_state == TERMINAL_UNKNOWN
    assert fake.sent == []
    assert fake.created == 0


def test_state_record_is_owner_only(tmp_path):
    """The state record is written with owner-only permissions."""
    fake = FakeTmux(alive=True)
    fake.reply = "ok"
    terminal = make_terminal(tmp_path, fake)

    terminal.run("list")

    mode = os.stat(tmp_path / "ac.session.json").st_mode & 0o777
    assert mode == 0o600


def test_state_record_survives_a_broken_file(tmp_path):
    """A malformed record is treated as empty instead of failing the command."""
    fake = FakeTmux(alive=True)
    fake.reply = "ok"
    terminal = make_terminal(tmp_path, fake)
    (tmp_path / "ac.session.json").write_text("{not json", encoding="utf-8")

    result = terminal.run("list")

    assert result.ok is True
    with open(tmp_path / "ac.session.json", encoding="utf-8") as handle:
        assert json.load(handle)["state"] == TERMINAL_READY


def test_extract_uses_echo_boundary(tmp_path):
    """The echoed command line marks the start of this command's output."""
    terminal = make_terminal(tmp_path, FakeTmux(alive=True))
    before = "old output\nworkspace>"
    after = "old output\nworkspace> list\nNO  NAME\n1   worker\nworkspace>"

    assert terminal._extract(before, after, "list") == "NO  NAME\n1   worker"


def test_extract_falls_back_to_line_count(tmp_path):
    """When the echo is not visible, the earlier capture bounds the output."""
    terminal = make_terminal(tmp_path, FakeTmux(alive=True))
    before = "old output\nworkspace>"
    after = "old output\nworkspace>\nNO  NAME\n1   worker\nworkspace>"

    assert terminal._extract(before, after, "list") == "NO  NAME\n1   worker"
