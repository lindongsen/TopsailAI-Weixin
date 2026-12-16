'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the `/sessions` reply rendered by the listener.

The dispatcher tests prove that `/sessions` reaches a provider, but they never
inspect the text the provider returns. The rendering lives in the listener, so a
wrong timestamp format or a missing empty-history message would still pass every
other test. These tests assert the reply text itself.
'''

import asyncio
import os
import time

import config as listener_config
import session_history
import weixin_listener
from rotating_log import RotatingLog
from weixin_listener import Listener


class RecordingSupervisor:
    """A supervisor that never touches the CLI or the WeChat API."""

    def set_progress(self, progress) -> None:
        """Accept the progress callback without using it."""

    async def deliver(self, text: str) -> bool:
        """Report a successful delivery without sending anything.

        Args:
            text (str): The inbound message text.

        Returns:
            bool: Always True.
        """

        return True

    def stop(self) -> None:
        """Release nothing, because no agent was launched."""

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
    """Build a listener whose history file lives in the temporary directory.

    Args:
        tmp_path: The pytest temporary directory.

    Returns:
        Listener: A listener with a recording supervisor and a private history.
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
        session_history_path=str(tmp_path / "agent.sessions.json"),
    )
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    return Listener(resolved, log, RecordingSupervisor())


def _render(listener: Listener) -> str:
    """Render the `/sessions` reply for a listener.

    Args:
        listener (Listener): The listener whose history is rendered.

    Returns:
        str: The reply text.
    """

    return asyncio.run(listener._sessions_text())


def test_sessions_reports_an_empty_history(tmp_path):
    """An empty history must say so instead of printing a bare header."""

    listener = _listener(tmp_path)

    assert _render(listener) == "No agent session has been launched by this bridge yet."


def test_sessions_renders_one_record(tmp_path):
    """One record must appear as a numbered line with its known fields."""

    listener = _listener(tmp_path)
    listener._session_history.record(
        "wa-abc", pid=4242, session_name="sync skill", now_ms=1000
    )

    text = _render(listener)

    assert text.splitlines()[0] == "Recent agent sessions (1):"
    assert text.splitlines()[1] == "1. wa-abc name=sync skill pid=4242 at=1970-01-01T08:00:01"


def test_sessions_renders_every_record_newest_first(tmp_path):
    """The reply must list all retained records in newest-first order."""

    listener = _listener(tmp_path)
    for index in range(3):
        listener._session_history.record(f"wa-{index}", now_ms=1000 + index)

    lines = _render(listener).splitlines()

    assert lines[0] == "Recent agent sessions (3):"
    assert lines[1].startswith("1. wa-2")
    assert lines[2].startswith("2. wa-1")
    assert lines[3].startswith("3. wa-0")


def test_sessions_omits_fields_that_are_unknown(tmp_path):
    """A record with only an identifier must not print empty field fragments."""

    listener = _listener(tmp_path)
    listener._session_history.record("wa-only", now_ms=1000)

    line = _render(listener).splitlines()[1]

    assert line == "1. wa-only at=1970-01-01T08:00:01"


def test_sessions_omits_the_timestamp_when_it_is_absent(tmp_path):
    """A record without a timestamp must not print an epoch-zero time."""

    listener = _listener(tmp_path)
    listener._session_history.record("wa-no-time", now_ms=0)

    line = _render(listener).splitlines()[1]

    assert line == "1. wa-no-time"


def test_sessions_is_bounded_by_the_configured_limit(tmp_path):
    """The reply must never grow past the configured bound."""

    listener = _listener(tmp_path)
    for index in range(session_history.DEFAULT_MAX_ENTRIES + 4):
        listener._session_history.record(f"wa-{index}", now_ms=1000 + index)

    lines = _render(listener).splitlines()

    assert lines[0] == f"Recent agent sessions ({session_history.DEFAULT_MAX_ENTRIES}):"
    assert len(lines) == session_history.DEFAULT_MAX_ENTRIES + 1


def test_format_ms_uses_local_time(tmp_path):
    """The timestamp must render in local time, not UTC."""

    value = 1_000_000_000_000

    assert weixin_listener._format_ms(value) == time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(value / 1000)
    )


def test_format_ms_renders_a_fixed_width_stamp(tmp_path):
    """The stamp must keep a stable width so the reply stays aligned."""

    rendered = weixin_listener._format_ms(1_000_000_000_000)

    assert len(rendered) == len("YYYY-MM-DDTHH:MM:SS")
    assert rendered[4] == "-" and rendered[10] == "T"
