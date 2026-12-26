'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Unit tests for the connect marker that gates the WeChat connection.

The marker is a file: its presence means "do not connect to external WeChat",
its absence means "connect". These tests pin the decision matrix, the run()
gate, and the outbound refusal, because a wrong decision here either evicts the
primary session with a second login or silently disables the bot.
'''

import asyncio

import config as listener_config
import weixin_listener
from rotating_log import RotatingLog
from state import ListenerState
from weixin_listener import Listener


class RecordingSupervisor:
    """Stand-in for the agent client; records stop calls only."""

    def __init__(self) -> None:
        self.stopped = False
        self.latest_session_id = ""

    def set_progress(self, progress) -> None:
        """Accept the stage reporter without using it."""

    async def deliver(self, text: str) -> bool:
        """Accept a delivery without writing anywhere."""
        return True

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped = True


class AdapterRecorder:
    """Record outbound sends so a refused send is provably not sent."""

    def __init__(self) -> None:
        self.calls = []

    async def send_text(self, user_id, context_token, text):
        self.calls.append(("text", user_id, context_token, text))

    async def send_image(self, user_id, context_token, media_path):
        self.calls.append(("image", user_id, context_token, media_path))

    async def send_video(self, user_id, context_token, media_path):
        self.calls.append(("video", user_id, context_token, media_path))

    async def send_file(self, user_id, context_token, media_path):
        self.calls.append(("file", user_id, context_token, media_path))

    async def send_voice_as_file(self, user_id, context_token, media_path):
        self.calls.append(("voice-file", user_id, context_token, media_path))


class FakeBridge:
    """Record bridge start/stop so run() can be exercised without a socket."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class FakeWatcher:
    """Record watcher start/stop so run() does not poll the cluster."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.own_session_id = ""

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class FakeProgress:
    """Record progress start/stop so run() does not send anything."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


class FakeLock:
    """Stand-in for the instance lock; records acquire and release."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.acquired = False
        self.released = False

    def acquire(self) -> None:
        self.acquired = True

    def release(self) -> None:
        self.released = True


def _config(tmp_path, **overrides) -> listener_config.ListenerConfig:
    """Build a listener configuration rooted at the temporary directory.

    Args:
        tmp_path: The pytest temporary directory.
        **overrides: Field overrides applied on top of the defaults.

    Returns:
        ListenerConfig: The resolved configuration.
    """
    fields = dict(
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
    fields.update(overrides)
    return listener_config.ListenerConfig(**fields)


def _listener(tmp_path, **overrides) -> Listener:
    """Build a listener with a recording supervisor and fake peripherals.

    Args:
        tmp_path: The pytest temporary directory.
        **overrides: Configuration field overrides.

    Returns:
        Listener: A listener whose bridge, watcher, progress and lock are fakes.
    """
    resolved = _config(tmp_path, **overrides)
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    listener = Listener(resolved, log, RecordingSupervisor())
    listener._bridge = FakeBridge()
    listener._watcher = FakeWatcher()
    listener._progress = FakeProgress()
    return listener


def _bare_listener(tmp_path, adapter, **overrides) -> Listener:
    """Build only the state required by the outbound-send methods.

    Args:
        tmp_path: The pytest temporary directory.
        adapter: The adapter recorder.
        **overrides: Configuration field overrides.

    Returns:
        Listener: A listener with config, log, state and adapter only.
    """
    resolved = _config(tmp_path, **overrides)
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    listener = object.__new__(Listener)
    listener._config = resolved
    listener._log = log
    listener._adapter = adapter
    listener._state = ListenerState()
    listener._state.remember_context("user-a", "ctx-a")
    return listener


def test_marker_absent_connects(tmp_path):
    """Without the marker file the listener connects, as before."""
    listener = _listener(tmp_path)

    assert listener.connect_enabled() is True


def test_marker_present_blocks_connection(tmp_path):
    """The marker file's presence means do not connect."""
    listener = _listener(tmp_path)
    marker = listener._config.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    assert listener.connect_enabled() is False


def test_switch_off_ignores_the_marker(tmp_path):
    """With the switch off the marker is never consulted."""
    listener = _listener(tmp_path, connect_marker_enabled=False)
    marker = listener._config.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    assert listener.connect_enabled() is True


def test_unreadable_marker_connects_and_logs(tmp_path):
    """A broken marker must not silently disable the bot.

    A path under a regular file raises NotADirectoryError, a subclass of
    OSError, which stands in for any unreadable marker.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    listener = _listener(
        tmp_path, connect_marker_path=str(blocker / "connect.enabled")
    )

    assert listener.connect_enabled() is True
    log_text = (tmp_path / "listener.log").read_text(encoding="utf-8")
    assert "could not read connect marker" in log_text
    assert "connecting anyway" in log_text


def test_marker_path_defaults_to_the_state_directory(tmp_path):
    """The default marker lives beside the other listener state."""
    listener = _listener(tmp_path)

    assert listener._config.resolved_connect_marker_path == str(
        tmp_path / "connect.enabled"
    )


def test_explicit_marker_path_wins(tmp_path):
    """An explicit path replaces the state-directory default."""
    custom = tmp_path / "custom" / "marker"
    listener = _listener(tmp_path, connect_marker_path=str(custom))

    assert listener._config.resolved_connect_marker_path == str(custom)


def test_run_with_marker_present_skips_login_and_poll(tmp_path, monkeypatch):
    """The gate is checked in run(): no login, no poll, bridge still served."""
    listener = _listener(tmp_path)
    marker = listener._config.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    calls = []

    async def fake_login(_self):
        calls.append("login")

    async def fake_poll(_self):
        calls.append("poll")

    async def fake_stay(_self):
        calls.append("stay")

    async def fake_deliver(_self):
        return None

    monkeypatch.setattr(weixin_listener, "InstanceLock", FakeLock)
    monkeypatch.setattr(Listener, "_login", fake_login)
    monkeypatch.setattr(Listener, "_poll_forever", fake_poll)
    monkeypatch.setattr(Listener, "_stay_disconnected", fake_stay)
    monkeypatch.setattr(Listener, "_deliver_forever", fake_deliver)

    asyncio.run(listener.run())

    assert calls == ["stay"]
    assert listener._bridge.started is True
    assert listener._bridge.stopped is True
    assert listener._watcher.started is True
    assert listener._watcher.stopped is True
    assert listener._progress.started is True
    assert listener._progress.stopped is True


def test_run_without_marker_logs_in_and_polls(tmp_path, monkeypatch):
    """Without the marker the run keeps its current behaviour."""
    listener = _listener(tmp_path)

    calls = []

    async def fake_login(_self):
        calls.append("login")

    async def fake_poll(_self):
        calls.append("poll")

    async def fake_deliver(_self):
        return None

    monkeypatch.setattr(weixin_listener, "InstanceLock", FakeLock)
    monkeypatch.setattr(Listener, "_login", fake_login)
    monkeypatch.setattr(Listener, "_poll_forever", fake_poll)
    monkeypatch.setattr(Listener, "_deliver_forever", fake_deliver)

    asyncio.run(listener.run())

    assert calls == ["login", "poll"]


def test_send_text_refused_while_marker_present(tmp_path):
    """An outbound send names the marker instead of the missing token."""
    adapter = AdapterRecorder()
    listener = _bare_listener(tmp_path, adapter)
    marker = listener._config.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    try:
        asyncio.run(listener._send_text("user-a", "hello"))
        raised = None
    except RuntimeError as error:
        raised = error

    assert raised is not None
    assert "connect marker" in str(raised)
    assert adapter.calls == []


def test_send_media_refused_while_marker_present(tmp_path):
    """Media sends are refused by the same gate."""
    adapter = AdapterRecorder()
    listener = _bare_listener(tmp_path, adapter)
    marker = listener._config.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    try:
        asyncio.run(listener._send_media("user-a", "/media/a.jpg", "image", True))
        raised = None
    except RuntimeError as error:
        raised = error

    assert raised is not None
    assert "connect marker" in str(raised)
    assert adapter.calls == []


def test_send_text_works_without_marker(tmp_path):
    """Without the marker the send reaches the adapter as before."""
    adapter = AdapterRecorder()
    listener = _bare_listener(tmp_path, adapter)

    asyncio.run(listener._send_text("user-a", "hello"))

    assert adapter.calls == [("text", "user-a", "ctx-a", "hello")]