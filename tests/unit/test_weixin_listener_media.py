'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-19
Purpose: Verify outbound-media fallback policy at the listener boundary.
'''

import asyncio
import tempfile

import config
from state import ListenerState
from weixin_adapter import SessionExpired
from weixin_listener import Listener


class AdapterRecorder:
    """Record native and fallback media calls with optional native failure."""

    def __init__(self, fail_kind: str = "") -> None:
        self.calls = []
        self.fail_kind = fail_kind

    async def send_image(self, user_id, context_token, media_path):
        self.calls.append(("image", user_id, context_token, media_path))
        if self.fail_kind == "image":
            raise RuntimeError("native image failed")
        if self.fail_kind == "expired-image":
            raise SessionExpired("session expired")

    async def send_video(self, user_id, context_token, media_path):
        self.calls.append(("video", user_id, context_token, media_path))
        if self.fail_kind == "video":
            raise RuntimeError("native video failed")

    async def send_file(self, user_id, context_token, media_path):
        self.calls.append(("file", user_id, context_token, media_path))
        if self.fail_kind == "file":
            raise RuntimeError("file failed")

    async def send_voice_as_file(self, user_id, context_token, media_path):
        self.calls.append(("voice-file", user_id, context_token, media_path))


def _listener(adapter):
    """Build only the state required by the media policy method.

    The connect gate reads the configuration, so a minimal configuration and a
    log stub are part of the state this method needs. The marker path points at
    a file that does not exist, so the gate stays open and the media policy is
    what these tests exercise.
    """
    listener = object.__new__(Listener)
    listener._adapter = adapter
    listener._state = ListenerState()
    listener._state.remember_context("user-a", "ctx-a")
    listener._config = config.ListenerConfig(
        state_dir=tempfile.gettempdir(),
        socket_path="/tmp/weixin-media-test.sock",
        token_path="/tmp/weixin-media-test.json",
        log_path="/tmp/weixin-media-test.log",
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
        connect_marker_path="/tmp/weixin-media-test-connect-marker",
    )
    listener._log = _LogStub()
    return listener


class _LogStub:
    """Accept log writes without touching the disk."""

    def write(self, message: str) -> None:
        """Discard one log line."""


def test_image_failure_falls_back_to_unchanged_file_by_default():
    """An observable native image failure retries through the file item."""
    adapter = AdapterRecorder(fail_kind="image")

    asyncio.run(_listener(adapter)._send_media("user-a", "/media/a.jpg", "image", True))

    assert [call[0] for call in adapter.calls] == ["image", "file"]
    assert adapter.calls[1][-1] == "/media/a.jpg"


def test_video_failure_does_not_fallback_when_disabled():
    """An explicit false preserves the native video failure."""
    adapter = AdapterRecorder(fail_kind="video")

    try:
        asyncio.run(
            _listener(adapter)._send_media(
                "user-a", "/media/a.mp4", "video", False
            )
        )
    except RuntimeError as error:
        assert str(error) == "native video failed"
    else:
        raise AssertionError("native video failure was not raised")

    assert [call[0] for call in adapter.calls] == ["video"]


def test_voice_uses_mp3_file_fallback_without_native_attempt():
    """Known-unavailable native voice goes directly to MP3 file fallback."""
    adapter = AdapterRecorder()

    asyncio.run(
        _listener(adapter)._send_media("user-a", "/media/a.wav", "voice", True)
    )

    assert [call[0] for call in adapter.calls] == ["voice-file"]


def test_voice_is_unsupported_when_fallback_is_disabled():
    """An explicit false rejects voice before any adapter call."""
    adapter = AdapterRecorder()

    try:
        asyncio.run(
            _listener(adapter)._send_media(
                "user-a", "/media/a.wav", "voice", False
            )
        )
    except ValueError as error:
        assert "unsupported" in str(error)
    else:
        raise AssertionError("voice without fallback was not rejected")

    assert adapter.calls == []


def test_file_failure_is_not_retried_recursively():
    """A file send is already fallback form and runs exactly once."""
    adapter = AdapterRecorder(fail_kind="file")

    try:
        asyncio.run(
            _listener(adapter)._send_media("user-a", "/media/a.bin", "file", True)
        )
    except RuntimeError as error:
        assert str(error) == "file failed"
    else:
        raise AssertionError("file failure was not raised")

    assert [call[0] for call in adapter.calls] == ["file"]



def test_session_expiry_never_falls_back_to_file():
    """Expired reply authority must reach the listener login-recovery path."""
    adapter = AdapterRecorder(fail_kind="expired-image")

    try:
        asyncio.run(
            _listener(adapter)._send_media(
                "user-a", "/media/a.jpg", "image", True
            )
        )
    except SessionExpired as error:
        assert str(error) == "session expired"
    else:
        raise AssertionError("session expiry was hidden by file fallback")

    assert [call[0] for call in adapter.calls] == ["image"]
