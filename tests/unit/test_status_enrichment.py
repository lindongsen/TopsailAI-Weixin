'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-28
Purpose: Unit tests for the two-observation order behind the `/status` reply.

The listing is the only liveness authority. `session info` is an enrichment that
may run only after the listing has already proved absence, so it can never turn a
live or unknown reading into an absent one. These tests pin that order, because a
reversed order would let a failed enrichment decide whether an agent is running.
'''

import asyncio

import config as listener_config
import weixin_listener
from rotating_log import RotatingLog
from weixin_listener import Listener

SESSION = "sess-abc"


class RecordingSupervisor:
    """A supervisor that records which observations the listener requested."""

    def __init__(self, items, session_id, detail="", document=None, detail_error=""):
        """Store the canned answers and an empty call log.

        Args:
            items: The listing items to report.
            session_id (str): The recorded session id to report.
            detail (str): The listing failure detail to report.
            document: The `session info` document to report.
            detail_error (str): The enrichment failure detail to report.
        """
        self.items = items
        self.session_id = session_id
        self.detail = detail
        self.document = document
        self.detail_error = detail_error
        self.detail_calls = []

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
        """Report the canned listing.

        Returns:
            tuple: The canned items, session id, and detail.
        """
        return self.items, self.session_id, self.detail

    async def observe_session_detail(self, session_id: str) -> tuple:
        """Record the request and report the canned document.

        Args:
            session_id (str): The session the listener asked about.

        Returns:
            tuple: The canned document and failure detail.
        """
        self.detail_calls.append(session_id)
        return self.document, self.detail_error


def _listener(tmp_path, supervisor) -> Listener:
    """Build a listener wired to one recording supervisor.

    Args:
        tmp_path: The pytest temporary directory.
        supervisor (RecordingSupervisor): The double to install.

    Returns:
        Listener: A listener that never binds a socket or polls WeChat.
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
    return Listener(resolved, log, supervisor)


def _row(**overrides) -> dict:
    """Build one live listing row.

    Args:
        **overrides: Fields to replace.

    Returns:
        dict: A listing row with the measured field names.
    """
    row = {
        "session_name": "worker-1",
        "session_id": SESSION,
        "pid": 4242,
        "status": "input",
        "project_workspace": "/srv/projects/topsailai-weixin",
        "last_stats": {"current_time": "2026-11-25T13:00:00+08:00"},
        "total_usage_tokens": 128_000,
    }
    row.update(overrides)
    return row


def _status(listener: Listener) -> str:
    """Render the `/status` reply for a listener.

    Args:
        listener (Listener): The listener under test.

    Returns:
        str: The reply text.
    """
    return asyncio.run(listener._status_text())


def test_live_session_never_asks_for_the_detail_document(tmp_path):
    supervisor = RecordingSupervisor([_row()], SESSION)
    text = _status(_listener(tmp_path, supervisor))
    assert supervisor.detail_calls == []
    assert "state: input" in text


def test_unknown_session_never_asks_for_the_detail_document(tmp_path):
    supervisor = RecordingSupervisor(None, SESSION, detail="CLI timed out")
    text = _status(_listener(tmp_path, supervisor))
    assert supervisor.detail_calls == []
    assert "unknown, not absent" in text


def test_absent_session_asks_once_for_the_detail_document(tmp_path):
    supervisor = RecordingSupervisor([], SESSION, document={"session_name": "worker-1"})
    _status(_listener(tmp_path, supervisor))
    assert supervisor.detail_calls == [SESSION]


def test_absent_session_shows_the_persisted_counters(tmp_path):
    document = {"session_name": "worker-1", "total_usage_tokens": 128_000}
    supervisor = RecordingSupervisor([], SESSION, document=document)
    text = _status(_listener(tmp_path, supervisor))
    assert "total 128K" in text
    assert "No live agent process was found" in text


def test_a_failed_enrichment_keeps_the_absent_verdict(tmp_path):
    supervisor = RecordingSupervisor(
        [], SESSION, detail_error="session info exited 1"
    )
    text = _status(_listener(tmp_path, supervisor))
    assert "No live agent process was found" in text
    assert "session info exited 1" in text
    assert "unknown, not absent" not in text


def test_no_recorded_session_never_asks_for_a_detail_document(tmp_path):
    supervisor = RecordingSupervisor([], "")
    text = _status(_listener(tmp_path, supervisor))
    assert supervisor.detail_calls == []
    assert "no session has been recorded" in text
