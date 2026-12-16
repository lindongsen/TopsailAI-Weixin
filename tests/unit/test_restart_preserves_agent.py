'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the shutdown decision that keeps the in-use agent alive.

systemd sends the same SIGTERM for `systemctl restart` and `systemctl stop`, so
the signal cannot say whether the agent should survive. The operator's rule is
that a restart must never stop the session currently in use, so the default is
to preserve the agent and only an explicit intent stops it.

These tests assert the decision, the wiring that applies it, and the marker
lifecycle that carries an explicit stop across the process boundary.
'''

import asyncio
import json
import os
import signal

import pytest

import config as listener_config
import weixin_listener
from rotating_log import RotatingLog
from topsailai_cli_agent import AgentTarget, CliAgentConfig, TopsailAICliAgent
from weixin_listener import Listener


class RecordingSupervisor:
    """A supervisor that records whether the listener released the agent."""

    def __init__(self) -> None:
        """Create an empty recorder."""
        self.stopped = 0
        self.delivered = []

    def set_progress(self, progress) -> None:
        """Accept the progress callback without using it."""

    async def deliver(self, text: str) -> bool:
        """Record one delivery.

        Args:
            text (str): The inbound message text.

        Returns:
            bool: Always True.
        """
        self.delivered.append(text)
        return True

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped += 1

    async def observe_status(self) -> tuple:
        """Report no recorded session.

        Returns:
            tuple: Empty items, empty session id, empty detail.
        """
        return [], "", ""

    async def observe_session_detail(self, session_id: str) -> tuple:
        """Report no stopped-session document.

        Returns:
            tuple: No document and no failure detail.
        """
        return None, ""


def _listener(tmp_path) -> Listener:
    """Build a listener that never binds a socket or polls WeChat.

    Args:
        tmp_path: The pytest temporary directory.

    Returns:
        Listener: A listener with a recording supervisor.
    """
    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
        agent_target_path=str(tmp_path / "agent.target.json"),
    )
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    return Listener(resolved, log, RecordingSupervisor())


def _write_marker(listener: Listener) -> str:
    """Create the explicit-stop marker for a listener.

    Args:
        listener (Listener): The listener whose state directory owns the marker.

    Returns:
        str: The marker path.
    """
    path = listener._config.stop_marker_path
    with open(path, "w", encoding="utf-8"):
        pass
    return path


def test_sigterm_preserves_the_agent(tmp_path):
    """A restart must keep the agent, because it holds the in-use session."""
    listener = _listener(tmp_path)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert listener._supervisor.stopped == 0


def test_sigterm_keeps_the_target_record(tmp_path):
    """Preserving the agent must leave the record the next start adopts."""
    listener = _listener(tmp_path)
    record = listener._config.agent_target_path
    with open(record, "w", encoding="utf-8") as handle:
        handle.write('{"session_id": "wa-keep", "pid": 4242, "process_generation": 7}')

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert os.path.exists(record)
    with open(record, encoding="utf-8") as handle:
        assert "wa-keep" in handle.read()


def test_sigint_stops_the_agent(tmp_path):
    """Ctrl-C is a human asking for a stop, so the agent is released."""
    listener = _listener(tmp_path)

    listener.request_stop(stop_agent=True)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


def test_stop_marker_stops_the_agent(tmp_path):
    """The marker written by scripts/stop.sh is an explicit stop."""
    listener = _listener(tmp_path)
    _write_marker(listener)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


def test_stop_marker_is_consumed(tmp_path):
    """The marker must not survive, or a later restart would stop the agent."""
    listener = _listener(tmp_path)
    path = _write_marker(listener)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert not os.path.exists(path)


def test_stale_marker_does_not_affect_a_later_restart(tmp_path):
    """A consumed marker must not stop the agent on the next restart."""
    first = _listener(tmp_path)
    _write_marker(first)
    first.request_stop(stop_agent=False)
    first._release_agent()
    assert first._supervisor.stopped == 1

    second = _listener(tmp_path)
    second.request_stop(stop_agent=False)
    second._release_agent()

    assert second._supervisor.stopped == 0


def test_marker_is_honoured_when_it_cannot_be_removed(tmp_path, monkeypatch):
    """A marker that cannot be unlinked still means the operator asked to stop."""
    listener = _listener(tmp_path)
    _write_marker(listener)

    def refuse(path):
        raise OSError("read-only state directory")

    monkeypatch.setattr(weixin_listener.os, "unlink", refuse)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


def test_signal_handlers_carry_the_intent(tmp_path):
    """SIGINT must request a stop and SIGTERM must preserve the agent."""
    listener = _listener(tmp_path)
    registered = {}

    class FakeLoop:
        """A loop that records signal registrations instead of installing them."""

        def add_signal_handler(self, number, callback, *args):
            """Record one registration.

            Args:
                number (int): The signal number.
                callback: The handler.
                *args: Positional arguments bound to the handler.
            """
            registered[number] = (callback, args)

    weixin_listener._install_signal_handlers(listener, FakeLoop())

    assert registered[signal.SIGINT][1] == (True,)
    assert registered[signal.SIGTERM][1] == (False,)


def test_sigterm_handler_preserves_the_agent(tmp_path):
    """Invoking the registered SIGTERM handler must not stop the agent."""
    listener = _listener(tmp_path)
    registered = {}

    class FakeLoop:
        """A loop that records signal registrations instead of installing them."""

        def add_signal_handler(self, number, callback, *args):
            """Record one registration.

            Args:
                number (int): The signal number.
                callback: The handler.
                *args: Positional arguments bound to the handler.
            """
            registered[number] = (callback, args)

    weixin_listener._install_signal_handlers(listener, FakeLoop())
    callback, args = registered[signal.SIGTERM]
    callback(*args)
    listener._release_agent()

    assert listener._supervisor.stopped == 0


def test_sigint_handler_stops_the_agent(tmp_path):
    """Invoking the registered SIGINT handler must stop the agent."""
    listener = _listener(tmp_path)
    registered = {}

    class FakeLoop:
        """A loop that records signal registrations instead of installing them."""

        def add_signal_handler(self, number, callback, *args):
            """Record one registration.

            Args:
                number (int): The signal number.
                callback: The handler.
                *args: Positional arguments bound to the handler.
            """
            registered[number] = (callback, args)

    weixin_listener._install_signal_handlers(listener, FakeLoop())
    callback, args = registered[signal.SIGINT]
    callback(*args)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


def test_stop_marker_path_lives_in_the_state_directory(tmp_path):
    """The marker must sit beside the target record the listener already owns."""
    listener = _listener(tmp_path)

    assert listener._config.stop_marker_path == os.path.join(
        str(tmp_path), "stop.requested"
    )


def test_marker_from_an_earlier_run_does_not_stop_the_agent(tmp_path):
    """A marker left by a killed run must not stop a later run's agent.

    systemd escalates to SIGKILL when the listener misses `TimeoutStopSec`, and
    `scripts/stop.sh` also writes the marker when the service is already down.
    Either way the marker outlives the run that should have consumed it, so
    honouring it later would stop an agent the operator never asked to stop.
    """
    listener = _listener(tmp_path)
    path = _write_marker(listener)
    # Backdate the marker so it clearly belongs to an earlier run.
    stale = listener._started_at - 60
    os.utime(path, (stale, stale))

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert listener._supervisor.stopped == 0


def test_marker_from_an_earlier_run_is_removed(tmp_path):
    """A stale marker must be discarded, or it would be re-read forever."""
    listener = _listener(tmp_path)
    path = _write_marker(listener)
    stale = listener._started_at - 60
    os.utime(path, (stale, stale))

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert not os.path.exists(path)


def test_marker_written_during_this_run_still_stops_the_agent(tmp_path):
    """Coarse mtime granularity must not discard a legitimate stop.

    A marker written moments after start can appear up to one second older than
    the process, so the comparison carries a tolerance. Without it a real stop
    would be silently ignored.
    """
    listener = _listener(tmp_path)
    path = _write_marker(listener)
    # Simulate a filesystem that truncated the mtime to a whole second.
    just_after_start = listener._started_at - 0.5
    os.utime(path, (just_after_start, just_after_start))

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


def test_sigint_still_stops_the_agent_with_a_stale_marker_present(tmp_path):
    """An explicit SIGINT must win even when a stale marker is on disk."""
    listener = _listener(tmp_path)
    path = _write_marker(listener)
    stale = listener._started_at - 60
    os.utime(path, (stale, stale))

    listener.request_stop(stop_agent=True)
    listener._release_agent()

    assert listener._supervisor.stopped == 1


class _RefusingCli:
    """A CLI that refuses a graceful exit because the agent is mid-task.

    It records every invocation so a test can prove which commands were run, and
    it answers a non-graceful kill with a success receipt so a test that wrongly
    reaches the signal path still fails on the recorded argv instead of hanging.
    """

    def __init__(self) -> None:
        """Create a recorder with no calls."""
        self.calls = []

    def __call__(self, argv, **kwargs):
        """Record one invocation and answer it.

        Args:
            argv (list[str]): Full command line including the CLI name.
            **kwargs: Subprocess keyword arguments, ignored.

        Returns:
            _Receipt: The canned answer for this command.
        """
        self.calls.append(list(argv))
        if "--graceful" in argv:
            return _Receipt(
                {
                    "ok": False,
                    "delivery_state": "not_delivered",
                    "error_code": "graceful_agent_not_waiting",
                },
                returncode=3,
            )
        return _Receipt({"ok": True, "delivery_state": "signal_sent"})


class _Receipt:
    """Stand-in for a completed subprocess result."""

    def __init__(self, payload, returncode: int = 0, stderr: str = "") -> None:
        """Store the JSON payload and exit status.

        Args:
            payload (dict): The JSON object the CLI would print.
            returncode (int): Process exit status.
            stderr (str): Captured standard error.
        """
        self.stdout = json.dumps(payload)
        self.returncode = returncode
        self.stderr = stderr


def _listener_with_real_agent(tmp_path, cli) -> Listener:
    """Build a listener whose supervisor is the real CLI agent client.

    Args:
        tmp_path: The pytest temporary directory.
        cli (_RefusingCli): The fake CLI runner.

    Returns:
        Listener: A listener that decides the agent's fate through real code.
    """
    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
        agent_target_path=str(tmp_path / "agent.target.json"),
        graceful_wait_s=0.0,
    )
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    supervisor = TopsailAICliAgent(
        CliAgentConfig(
            workspace=str(tmp_path),
            target_path=resolved.agent_target_path,
            ready_timeout_s=0.5,
            command_timeout_s=5.0,
            restart_backoff_s=0.0,
            graceful_wait_s=0.0,
        ),
        log,
        run=cli,
    )
    return Listener(resolved, log, supervisor)


def test_a_mid_task_agent_survives_an_explicit_stop(tmp_path):
    """An explicit stop must ask, never kill, an agent that is mid-task.

    This is the regression for the failover flap: the coordinator wrote the
    operator's stop marker, the listener consumed it, the graceful request was
    refused because the agent was mid-tool-call, and the refusal was escalated to
    SIGTERM. The agent must survive that exact sequence.
    """
    cli = _RefusingCli()
    listener = _listener_with_real_agent(tmp_path, cli)
    record = listener._config.agent_target_path
    with open(record, "w", encoding="utf-8") as handle:
        handle.write('{"session_id": "wa-busy", "pid": 4242, "process_generation": 7}')
    listener._supervisor._submitted_session_id = "wa-busy"
    listener._supervisor._target = AgentTarget("wa-busy", 4242, 7)
    _write_marker(listener)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert [call[1:3] for call in cli.calls] == [["workspace", "kill"]]
    assert "--graceful" in cli.calls[0]
    assert os.path.exists(record)
    with open(record, encoding="utf-8") as handle:
        assert "wa-busy" in handle.read()


def test_a_mid_task_agent_survives_a_marker_less_stand_down(tmp_path):
    """A stand-down without a marker must not even ask the agent to leave.

    The failover coordinator releases the bot token and the getupdates cursor by
    stopping the unit. It must never express that as a stop of the agent, so the
    listener must reach no CLI kill command at all.
    """
    cli = _RefusingCli()
    listener = _listener_with_real_agent(tmp_path, cli)
    record = listener._config.agent_target_path
    with open(record, "w", encoding="utf-8") as handle:
        handle.write('{"session_id": "wa-busy", "pid": 4242, "process_generation": 7}')
    listener._supervisor._submitted_session_id = "wa-busy"
    listener._supervisor._target = AgentTarget("wa-busy", 4242, 7)

    listener.request_stop(stop_agent=False)
    listener._release_agent()

    assert cli.calls == []
    assert os.path.exists(record)
