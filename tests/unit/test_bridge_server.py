'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the bridge socket that the weixin tool calls.

The bridge is the contract between the stdlib-only tool module and the
listener. These tests pin the wire format, the refusal to send without a
context token, and the socket permissions.
'''

import asyncio
import json
import os
import stat

import bridge_server
import pytest
import state


class Recorder:
    """Capture the text the bridge asks to send."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self._fail = fail

    async def __call__(self, user_id: str, text: str) -> None:
        self.calls.append((user_id, text))
        if self._fail:
            raise RuntimeError("transport down")


async def _request(socket_path: str, payload: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(json.dumps(payload).encode("utf-8") + b"\n")
        await writer.drain()
        raw = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(raw.decode("utf-8"))


def _run(coro):
    return asyncio.run(coro)


def test_socket_is_private(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            mode = os.stat(socket_path).st_mode
            return stat.S_IMODE(mode)
        finally:
            await server.stop()

    assert _run(scenario()) == 0o600


def test_status_reports_login_state(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.set_logged_in("bot-1")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "status"})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["logged_in"] is True
    assert reply["account_id"] == "bot-1"


def test_send_requires_context_token(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "send", "to": "user-a", "text": "hi"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "messages the bot" in reply["error"]
    assert recorder.calls == []


def test_send_uses_cached_token(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "send", "to": "user-a", "text": "hi"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert recorder.calls == [("user-a", "hi")]


def test_send_failure_is_reported(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder(fail=True))

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "send", "to": "user-a", "text": "hi"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "transport down" in reply["error"]
    assert "transport down" in shared.snapshot()["last_error"]


def test_send_rejects_empty_text(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "send", "to": "user-a", "text": "  "}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "non-empty" in reply["error"]


def test_recent_returns_messages(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "hi", "text", 1))
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "recent", "limit": 5})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["messages"] == [
        {"user_id": "user-a", "text": "hi", "kind": "text", "timestamp_ms": 1}
    ]


def test_recent_rejects_bad_limit(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "recent", "limit": 999})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "between 1 and 50" in reply["error"]


def test_unknown_action_is_rejected(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "nope"})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "unknown action" in reply["error"]


def test_invalid_json_is_rejected(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            reader, writer = await asyncio.open_unix_connection(socket_path)
            try:
                writer.write(b"not json\n")
                await writer.drain()
                raw = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()
            return json.loads(raw.decode("utf-8"))
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "invalid JSON" in reply["error"]


def test_stale_socket_is_replaced(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    first = bridge_server.BridgeServer(socket_path, shared, Recorder())
    second = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await first.start()
        await first.stop()
        await second.start()
        try:
            return await _request(socket_path, {"action": "status"})
        finally:
            await second.stop()

    assert _run(scenario())["ok"] is True


def test_regular_file_at_socket_path_is_not_deleted(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    with open(socket_path, "w", encoding="utf-8") as handle:
        handle.write("keep me")

    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    with pytest.raises(OSError):
        _run(server.start())

    assert os.path.exists(socket_path)
    with open(socket_path, encoding="utf-8") as handle:
        assert handle.read() == "keep me"


def test_live_socket_is_not_stolen(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    first = bridge_server.BridgeServer(socket_path, shared, Recorder())
    second = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await first.start()
        try:
            with pytest.raises(OSError):
                await second.start()
            # The first listener must still answer after the refusal.
            return await _request(socket_path, {"action": "status"})
        finally:
            await first.stop()

    assert _run(scenario())["ok"] is True


def test_socket_is_live_detects_dead_socket(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        live = bridge_server.socket_is_live(socket_path)
        await server.stop()
        return live

    assert _run(scenario()) is True
    assert bridge_server.socket_is_live(socket_path) is False


def test_reply_pending_sends_to_waiting_user(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": "the answer"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is True
    assert reply["to"] == "user-a"
    assert recorder.calls == [("user-a", "the answer")]


def test_reply_pending_consumes_marker_once(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path, {"action": "reply_pending", "text": "one"}
            )
            second = await _request(
                socket_path, {"action": "reply_pending", "text": "two"}
            )
            return first, second
        finally:
            await server.stop()

    first, second = _run(scenario())
    assert first["sent"] is True
    assert second["sent"] is False
    assert second["reason"] == "no pending weixin reply"
    assert recorder.calls == [("user-a", "one")]


def test_reply_pending_without_marker_sends_nothing(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": "unrelated turn"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert recorder.calls == []


def test_reply_pending_rejects_empty_text(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": ""}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "non-empty" in reply["error"]
    assert shared.take_pending_reply() == "user-a"


def test_notify_pending_sends_without_consuming_marker(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            notice = await _request(
                socket_path, {"action": "notify_pending", "text": "waiting for input"}
            )
            answer = await _request(
                socket_path, {"action": "reply_pending", "text": "the answer"}
            )
            return notice, answer
        finally:
            await server.stop()

    notice, answer = _run(scenario())
    assert notice["ok"] is True
    assert notice["sent"] is True
    assert notice["to"] == "user-a"
    assert answer["sent"] is True
    assert recorder.calls == [("user-a", "waiting for input"), ("user-a", "the answer")]


def test_notify_pending_without_marker_sends_nothing(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "notify_pending", "text": "terminal turn"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_notify_pending_rejects_empty_text(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "notify_pending", "text": "   "}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "non-empty" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


def test_notify_pending_rejects_oversized_text(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "notify_pending", "text": "x" * (bridge_server.MAX_TEXT_CHARS + 1)},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "longer than" in reply["error"]


def test_notify_pending_reports_transport_failure(tmp_path):
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder(fail=True))

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "notify_pending", "text": "waiting"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "notice failed" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


def test_reply_now_sends_without_consuming_marker(tmp_path):
    """A mid-turn reply must reach the conversation and keep the marker.

    The reply hook consumes the marker, so a mid-turn reply that consumed it
    would leave the final answer with nowhere to go.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            interim = await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
            answer = await _request(
                socket_path, {"action": "reply_pending", "text": "the answer"}
            )
            return interim, answer
        finally:
            await server.stop()

    interim, answer = _run(scenario())
    assert interim["ok"] is True
    assert interim["sent"] is True
    assert interim["to"] == "user-a"
    assert answer["sent"] is True
    assert recorder.calls == [
        ("user-a", f"{bridge_server.REPLY_PREFIX}still working"),
        ("user-a", "the answer"),
    ]


def test_reply_now_prefixes_the_interim_answer(tmp_path):
    """An interim answer must be distinguishable from the final answer.

    Both arrive as plain WeChat text, so without a marker the operator cannot
    tell a mid-turn answer from the result that ends the turn.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert recorder.calls == [("user-a", "💬 [Reply] still working")]


def test_notify_pending_is_not_prefixed(tmp_path):
    """The before-input notice keeps its own marker and gains no reply prefix.

    The notice already carries the status marker, so adding the reply prefix
    would make one message claim to be two different kinds of update.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "notify_pending", "text": "waiting"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert recorder.calls == [("user-a", "waiting")]
    assert bridge_server.REPLY_PREFIX not in recorder.calls[0][1]


def test_reply_now_measures_the_limit_before_prefixing(tmp_path):
    """The documented limit must measure the agent's text, not the prefix.

    Text exactly at the limit is accepted, so the prefix cannot push a legal
    message over the boundary.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)
    text = "x" * bridge_server.MAX_TEXT_CHARS

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "reply_now", "text": text})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert recorder.calls == [("user-a", f"{bridge_server.REPLY_PREFIX}{text}")]


def test_reply_now_without_marker_sends_nothing(tmp_path):
    """A turn WeChat did not start must not message anyone."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "terminal turn"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_reply_now_rejects_empty_text(tmp_path):
    """Empty text must be refused and must not consume the marker."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(socket_path, {"action": "reply_now", "text": "  "})
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "non-empty" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


def test_reply_now_reports_transport_failure(tmp_path):
    """A transport failure must be reported and must keep the marker."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(socket_path, shared, Recorder(fail=True))

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "reply failed" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


async def _request_raw(socket_path: str, raw: bytes) -> dict:
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(raw)
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(line.decode("utf-8"))


def test_oversized_request_reports_the_documented_error(tmp_path):
    """A body beyond the limit must be refused, not leak a reader exception."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request_raw(
                socket_path, b"x" * (bridge_server.MAX_REQUEST_BYTES + 1)
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert reply["error"] == "empty or oversized request"


class InjectRecorder:
    """Capture the synthetic inbound messages the bridge asks to inject."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self._fail = fail

    async def __call__(self, user_id: str, text: str, kind: str) -> None:
        self.calls.append((user_id, text, kind))
        if self._fail:
            raise RuntimeError("intake closed")


def test_inject_inbound_forwards_to_the_listener_intake(tmp_path):
    """The bridge must hand the message to the listener, not queue it itself."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_inbound",
                    "user_id": "operator@im.wechat",
                    "text": "pipeline 123 failed in CI/",
                    "kind": "text",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert reply["user_id"] == "operator@im.wechat"
    assert intake.calls == [
        ("operator@im.wechat", "pipeline 123 failed in CI/", "text")
    ]


def test_inject_inbound_defaults_the_kind_to_text(tmp_path):
    """A caller that omits the kind must still produce a usable message."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_inbound",
                    "user_id": "operator@im.wechat",
                    "text": "pipeline 123 failed",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert intake.calls == [("operator@im.wechat", "pipeline 123 failed", "text")]


def test_inject_inbound_refuses_an_empty_user_id(tmp_path):
    """An unattributed message must be refused before it reaches the intake."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_inbound", "user_id": "  ", "text": "hello"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "user_id" in reply["error"]
    assert intake.calls == []


def test_inject_inbound_refuses_an_empty_text(tmp_path):
    """An empty message would cost a full agent turn for nothing."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_inbound", "user_id": "operator@im.wechat", "text": " "},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "text" in reply["error"]
    assert intake.calls == []


def test_inject_inbound_refuses_oversized_text(tmp_path):
    """The documented limit applies to injected text as well as sent text."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_inbound",
                    "user_id": "operator@im.wechat",
                    "text": "x" * (bridge_server.MAX_TEXT_CHARS + 1),
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "longer than" in reply["error"]
    assert intake.calls == []


def test_inject_inbound_reports_a_listener_failure(tmp_path):
    """A failing intake must be reported, not silently swallowed."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    intake = InjectRecorder(fail=True)
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_inbound=intake
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_inbound",
                    "user_id": "operator@im.wechat",
                    "text": "pipeline 123 failed",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "inbound injection failed" in reply["error"]
    assert "intake closed" in shared.snapshot()["last_error"]


def test_inject_inbound_is_refused_without_a_listener(tmp_path):
    """A server built without an intake must say so instead of pretending."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_inbound",
                    "user_id": "operator@im.wechat",
                    "text": "pipeline 123 failed",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "without inbound injection" in reply["error"]


def test_reply_now_falls_back_to_the_configured_operator(tmp_path):
    """A turn started outside WeChat must still be able to answer the operator.

    The operator can drive the agent from the ai_team input path, a cluster
    delivery or a scheduler task. None of those reaches the listener, so no
    pending marker is ever set, and without the fallback the reply would be
    refused on every such turn.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("operator-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is True
    assert reply["to"] == "operator-a"
    assert recorder.calls == [
        ("operator-a", f"{bridge_server.REPLY_PREFIX}still working")
    ]


def test_reply_now_prefers_the_waiting_conversation_over_the_operator(tmp_path):
    """A real WeChat turn must answer the person who asked, not the operator.

    The fallback exists only for turns that never reached WeChat. When a marker
    is present the conversation that produced it owns the answer.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.remember_context("operator-a", "ctx-2")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert reply["to"] == "user-a"
    assert recorder.calls == [("user-a", f"{bridge_server.REPLY_PREFIX}still working")]
    assert shared.peek_pending_reply() == "user-a"


def test_reply_now_without_operator_still_refuses(tmp_path):
    """No marker and no configured operator must keep the original refusal.

    An empty allowlist accepts every user who messages the bot, so there is no
    single operator to address. Addressing the first user who ever messaged the
    bot would be a guess, and the bridge must never guess a recipient.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "terminal turn"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_reply_now_fallback_still_requires_a_context_token(tmp_path):
    """The fallback must not bypass the per-conversation context token.

    WeChat requires a token supplied by an inbound message. A configured
    operator with no token cannot be reached, and the bridge must say so rather
    than attempt a send that cannot succeed.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_now", "text": "still working"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no context token for operator-a"
    assert recorder.calls == []


def test_notify_pending_does_not_fall_back_to_the_operator(tmp_path):
    """The before-input notice must never reach the operator on an unrelated turn.

    The notice hook runs on every turn. Falling back there would message the
    operator about turns that have nothing to do with him, so the fallback is
    limited to the mid-turn reply.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("operator-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "notify_pending", "text": "waiting"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_reply_pending_does_not_fall_back_to_the_operator(tmp_path):
    """The final-answer hook must never reach the operator on an unrelated turn.

    Same reason as the notice: the hook runs on every turn, so a fallback there
    would deliver a final answer to the operator for work he never started.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("operator-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": "the answer"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_send_action_is_unaffected_by_the_operator_fallback(tmp_path):
    """The explicit-recipient path the watch trigger uses must not change.

    The trigger already names its recipient, so it never depends on a marker and
    must keep working exactly as before.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator-a"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "send", "to": "user-a", "text": "pipeline failed"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert recorder.calls == [("user-a", "pipeline failed")]


def test_reply_pending_restores_marker_when_the_send_fails(tmp_path):
    """A failed send must leave the conversation waiting for the next hook.

    In ai_team mode the Manager and every member share one marker and one
    post-final-answer hook, so whichever hook finishes first claims the marker.
    If that send fails and the claim is not restored, every later hook in the
    same turn finds nothing and the answer is silently dropped.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder(fail=True)
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": "the answer"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "reply failed" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


def test_a_failed_hook_does_not_starve_the_next_hook(tmp_path):
    """One agent's failed send must not stop another agent's send.

    This is the reported defect: a member's hook claimed the marker, hit a
    transient platform failure, and the Manager's hook then reported
    "skipped: no pending weixin reply". The answer never reached the operator.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    failing = Recorder(fail=True)
    server = bridge_server.BridgeServer(socket_path, shared, failing)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path, {"action": "reply_pending", "text": "member answer"}
            )
            return first
        finally:
            await server.stop()

    first = _run(scenario())
    assert first["ok"] is False

    # The listener keeps running; the next hook reaches the same state object.
    succeeding = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, succeeding)

    async def second_scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_pending", "text": "manager answer"}
            )
        finally:
            await server.stop()

    second = _run(second_scenario())
    assert second["ok"] is True
    assert second["sent"] is True
    assert second["to"] == "user-a"
    # The failed answer is no longer lost: it is cached and resent in order
    # before the new answer, so the operator sees both.
    assert succeeding.calls == [
        ("user-a", "member answer"),
        ("user-a", "manager answer"),
    ]


def test_two_successful_hooks_deliver_exactly_one_message(tmp_path):
    """Two agents finishing in one turn must not send the answer twice.

    The claim is atomic, so the first hook to finish delivers and the second
    finds nothing pending. Restoring on failure must not weaken this.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path, {"action": "reply_pending", "text": "member answer"}
            )
            second = await _request(
                socket_path, {"action": "reply_pending", "text": "manager answer"}
            )
            return first, second
        finally:
            await server.stop()

    first, second = _run(scenario())
    assert first["sent"] is True
    assert second["sent"] is False
    assert second["reason"] == "no pending weixin reply"
    assert recorder.calls == [("user-a", "member answer")]


def test_reply_agent_delivers_for_every_agent_in_one_turn(tmp_path):
    """The manager and a member must each deliver their own answer.

    The old consuming action let the first agent to finish take the recipient
    away from every other agent, so the manager's answer was lost. This action
    must not consume the marker, so both agents deliver.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            member = await _request(
                socket_path,
                {"action": "reply_agent", "text": "member answer", "agent_id": "wx-ops:1"},
            )
            manager = await _request(
                socket_path,
                {"action": "reply_agent", "text": "manager answer", "agent_id": "manager"},
            )
            return member, manager
        finally:
            await server.stop()

    member, manager = _run(scenario())
    assert member["sent"] is True
    assert manager["sent"] is True
    assert recorder.calls == [
        ("user-a", "member answer"),
        ("user-a", "manager answer"),
    ]


def test_reply_agent_keeps_the_marker_for_the_next_agent(tmp_path):
    """Delivering must leave the marker intact.

    A consumed marker is what starved the manager. The marker must still be
    present after a delivery, so a later agent finds a recipient.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "member answer", "agent_id": "wx-ops:1"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert shared.peek_pending_reply() == "user-a"


def test_reply_agent_suppresses_an_identical_repeat_from_one_agent(tmp_path):
    """One agent must not deliver the identical answer twice.

    This is duplicate suppression, not a rate limit: a different agent, or a
    different text from the same agent, still delivers.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path,
                {"action": "reply_agent", "text": "same answer", "agent_id": "wx-ops:1"},
            )
            repeat = await _request(
                socket_path,
                {"action": "reply_agent", "text": "same answer", "agent_id": "wx-ops:1"},
            )
            other = await _request(
                socket_path,
                {"action": "reply_agent", "text": "same answer", "agent_id": "manager"},
            )
            return first, repeat, other
        finally:
            await server.stop()

    first, repeat, other = _run(scenario())
    assert first["sent"] is True
    assert repeat["sent"] is False
    assert "duplicate" in repeat["reason"]
    assert other["sent"] is True
    assert recorder.calls == [
        ("user-a", "same answer"),
        ("user-a", "same answer"),
    ]


def test_reply_agent_allows_a_new_answer_from_the_same_agent(tmp_path):
    """A later, different answer from one agent must still be delivered.

    Suppression is keyed on the text, so a new answer is not blocked. Without
    this the second turn of a long-lived manager would go silent.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path,
                {"action": "reply_agent", "text": "first answer", "agent_id": "manager"},
            )
            second = await _request(
                socket_path,
                {"action": "reply_agent", "text": "second answer", "agent_id": "manager"},
            )
            return first, second
        finally:
            await server.stop()

    first, second = _run(scenario())
    assert first["sent"] is True
    assert second["sent"] is True
    assert recorder.calls == [
        ("user-a", "first answer"),
        ("user-a", "second answer"),
    ]


def test_reply_agent_falls_back_to_the_configured_operator(tmp_path):
    """A turn started outside WeChat must still reach the operator.

    No inbound message exists for an ai_team input path or a scheduler task, so
    no marker is ever set. The configured operator is the only recipient the
    bridge may address without a marker.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("operator", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, recorder, operator_user="operator"
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "manager answer", "agent_id": "manager"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert reply["to"] == "operator"
    assert recorder.calls == [("operator", "manager answer")]


def test_reply_agent_without_marker_or_operator_sends_nothing(tmp_path):
    """An empty operator must keep the original refusal.

    Addressing the first user who ever messaged the bot would be a guess, and
    the bridge must never guess a recipient.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "manager answer", "agent_id": "manager"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is False
    assert reply["reason"] == "no pending weixin reply"
    assert recorder.calls == []


def test_reply_agent_requires_an_agent_id(tmp_path):
    """The sender identity is mandatory, so delivery cannot be anonymous."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder()
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path, {"action": "reply_agent", "text": "the answer"}
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "agent_id" in reply["error"]
    assert recorder.calls == []


def test_reply_agent_reports_a_transport_failure_without_losing_the_marker(tmp_path):
    """A failed send must leave the recipient available for a retry.

    The marker is never consumed, so a failure needs no restore and the next
    attempt still finds the conversation.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = Recorder(fail=True)
    server = bridge_server.BridgeServer(socket_path, shared, recorder)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "the answer", "agent_id": "manager"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "reply failed" in reply["error"]
    assert shared.peek_pending_reply() == "user-a"


def test_reply_agent_does_not_record_a_failed_delivery_as_sent(tmp_path):
    """A failed send must not suppress the retry as a duplicate.

    Recording the digest before the send would make the retry look like a
    repeat and silently drop the answer.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    failing = Recorder(fail=True)
    server = bridge_server.BridgeServer(socket_path, shared, failing)

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "the answer", "agent_id": "manager"},
            )
        finally:
            await server.stop()

    _run(scenario())

    succeeding = Recorder()
    retry_server = bridge_server.BridgeServer(socket_path, shared, succeeding)

    async def retry():
        await retry_server.start()
        try:
            return await _request(
                socket_path,
                {"action": "reply_agent", "text": "the answer", "agent_id": "manager"},
            )
        finally:
            await retry_server.stop()

    reply = _run(retry())
    assert reply["sent"] is True
    assert succeeding.calls == [("user-a", "the answer")]
class BtwRecorder:
    """Capture the btw messages the bridge asks to inject."""

    def __init__(self, result: bool = True, fail: bool = False) -> None:
        self.calls = []
        self.sender_ids = []
        self._result = result
        self._fail = fail

    async def __call__(self, text: str, sender_session_id: str | None = None) -> bool:
        self.calls.append(text)
        self.sender_ids.append(sender_session_id)
        if self._fail:
            raise RuntimeError("injection closed")
        return self._result


def test_inject_btw_forwards_to_the_listener_callback(tmp_path):
    """The bridge must hand the message to the listener, not queue it itself."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "pipeline 123 failed in CI/"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["pipeline 123 failed in CI/"]


def test_inject_btw_forwards_session_id_to_callback(tmp_path):
    """The bridge must forward the sender's session_id to the callback.

    The CLI-agent layer uses this to reject a self-to-self injection
    automatically, without relying on the manual exclude list.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "status update",
                    "session_id": "wa-producer",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["status update"]
    assert btw.sender_ids == ["wa-producer"]


def test_inject_btw_forwards_none_when_no_session_id(tmp_path):
    """When the request carries no session_id, the callback gets None."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "no sender info"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert btw.sender_ids == [None]


def test_inject_btw_refuses_an_empty_text(tmp_path):
    """An empty message would cost a full agent turn for nothing."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": " "},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "text" in reply["error"]
    assert btw.calls == []


def test_inject_btw_refuses_oversized_text(tmp_path):
    """The documented limit applies to injected text as well as sent text."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "x" * (bridge_server.MAX_TEXT_CHARS + 1),
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "longer than" in reply["error"]
    assert btw.calls == []


def test_inject_btw_reports_a_listener_failure(tmp_path):
    """A failing callback must be reported, not silently swallowed."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder(fail=True)
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "pipeline 123 failed"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "btw injection failed" in reply["error"]
    assert "injection closed" in shared.snapshot()["last_error"]


def test_inject_btw_is_refused_without_a_listener(tmp_path):
    """A server built without a callback must say so instead of pretending."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "pipeline 123 failed"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "without btw injection" in reply["error"]


def test_inject_btw_reports_a_refusal_when_no_agent_is_live(tmp_path):
    """A refusal is a valid outcome, not a failure: the agent simply is not running."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder(result=False)
    server = bridge_server.BridgeServer(
        socket_path, shared, Recorder(), inject_btw=btw
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "pipeline 123 failed"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is False
    assert "no live agent" in reply["reason"]
    assert btw.calls == ["pipeline 123 failed"]


def test_inject_btw_refuses_an_excluded_session_id(tmp_path):
    """A request whose session_id is excluded must be refused, not delivered."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-b5d54f750878",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "pipeline 123 failed",
                    "session_id": "wa-b5d54f750878",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "excluded" in reply["error"]
    assert btw.calls == []


def test_inject_btw_delivers_a_non_excluded_session_id(tmp_path):
    """A request whose session_id is not excluded must be delivered."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-b5d54f750878",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "pipeline 123 failed",
                    "session_id": "wa-other-session",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["pipeline 123 failed"]


def test_inject_btw_delivers_a_request_without_session_id(tmp_path):
    """A request without session_id is never filtered, keeping backward compatibility."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-b5d54f750878",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "pipeline 123 failed"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["pipeline 123 failed"]
def test_inject_btw_refuses_an_excluded_session(tmp_path):
    """A producer that loops back into its own session must be stopped here.

    The bridge owns the exclusion list so a producer cannot disable the guard
    by forgetting its own check. The refusal is reported as a failure of the
    request, and the listener callback is never invoked.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-self", "wa-other"),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "status update",
                    "session_id": "wa-self",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "excluded" in reply["error"]
    assert btw.calls == []


def test_inject_btw_delivers_for_a_session_not_in_the_exclusion_list(tmp_path):
    """The filter must not become a blanket refusal for every producer."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-self",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "status update",
                    "session_id": "wa-producer",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["status update"]


def test_inject_btw_without_a_session_id_is_never_filtered(tmp_path):
    """Backward compatibility: a request without session_id keeps working.

    An older producer that does not send the field must still be delivered;
    the filter only applies when the field is present and matches.
    """
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-self",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "inject_btw", "text": "legacy producer"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["legacy producer"]


def test_inject_btw_ignores_a_non_string_session_id(tmp_path):
    """A malformed session_id must not crash the filter or block delivery."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    btw = BtwRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        inject_btw=btw,
        exclude_session_ids=("wa-self",),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "inject_btw",
                    "text": "odd producer",
                    "session_id": 12345,
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["injected"] is True
    assert btw.calls == ["odd producer"]

class MediaRecorder:
    """Capture media calls accepted by the bridge."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = []
        self._fail = fail

    async def __call__(
        self, user_id: str, media_path: str, kind: str, fallback_as_file: bool
    ) -> None:
        self.calls.append((user_id, media_path, kind, fallback_as_file))
        if self._fail:
            raise RuntimeError("media transport down")


def test_send_media_accepts_an_allowlisted_file(tmp_path):
    """A bounded regular file below an approved root reaches the adapter."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media",
                    "to": "user-a",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply == {"ok": True}
    assert recorder.calls == [("user-a", str(media.resolve()), "image", True)]


def test_send_media_rejects_path_escape_before_callback(tmp_path):
    """A source outside the approved root must never reach media transport."""
    root = tmp_path / "approved"
    root.mkdir()
    outside = tmp_path / "private.jpg"
    outside.write_bytes(b"private")
    socket_path = str(tmp_path / "bridge-escape.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media",
                    "to": "user-a",
                    "media_path": str(outside),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "outside" in reply["error"]
    assert recorder.calls == []


def test_send_media_rejects_symlink_escape(tmp_path):
    """Resolving a symlink must not permit access outside an approved root."""
    root = tmp_path / "approved"
    root.mkdir()
    outside = tmp_path / "private.jpg"
    outside.write_bytes(b"private")
    link = root / "photo.jpg"
    link.symlink_to(outside)
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        state.ListenerState(),
        Recorder(),
        send_media=MediaRecorder(),
        outbound_media_dirs=(str(root),),
    )
    with pytest.raises(ValueError, match="outside"):
        server._validate_media_path(str(link), "image")


def test_send_media_rejects_kind_extension_and_size(tmp_path):
    """Kind, extension, empty-file, and size gates run before upload."""
    root = tmp_path / "approved"
    root.mkdir()
    wrong = root / "photo.txt"
    wrong.write_bytes(b"not image")
    empty = root / "empty.jpg"
    empty.write_bytes(b"")
    large = root / "large.mp4"
    large.write_bytes(b"12345")
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        state.ListenerState(),
        Recorder(),
        send_media=MediaRecorder(),
        outbound_media_dirs=(str(root),),
        media_max_bytes=4,
        video_max_bytes=4,
    )
    with pytest.raises(ValueError, match="must use one of"):
        server._validate_media_path(str(wrong), "image")
    with pytest.raises(ValueError, match="empty"):
        server._validate_media_path(str(empty), "image")
    with pytest.raises(ValueError, match="exceeds"):
        server._validate_media_path(str(large), "video")


def test_send_media_requires_context_token(tmp_path):
    """WeChat media cannot be sent before the conversation supplies a token."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-token.sock")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        state.ListenerState(),
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media",
                    "to": "user-a",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "messages the bot" in reply["error"]
    assert recorder.calls == []


def test_send_media_voice_defaults_to_file_fallback(tmp_path):
    """Voice defaults to the listener-owned MP3 file fallback path."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "message.ogg"
    media.write_bytes(b"original-audio")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    reply = _run(
        server._action_send_media(
            {
                "to": "user-a",
                "media_path": str(media),
                "kind": "voice",
            }
        )
    )

    assert reply == {"ok": True}
    assert recorder.calls == [
        ("user-a", str(media.resolve()), "voice", True)
    ]


def test_send_media_voice_rejects_disabled_file_fallback(tmp_path):
    """Disabling fallback refuses native voice before path access or upload."""
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(tmp_path),),
    )

    reply = _run(
        server._action_send_media(
            {
                "to": "user-a",
                "media_path": str(tmp_path / "missing.wav"),
                "kind": "voice",
                "fallback_as_file": False,
            }
        )
    )

    assert reply["ok"] is False
    assert "not rendered" in reply["error"]
    assert recorder.calls == []


def test_send_media_now_sends_to_the_waiting_conversation(tmp_path):
    """A recipient-less media send reaches the waiting conversation."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-now.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply == {"ok": True, "sent": True, "to": "user-a"}
    assert recorder.calls == [("user-a", str(media.resolve()), "image", True)]
    # The marker survives, so the final answer still has a recipient.
    assert shared.peek_pending_reply() == "user-a"


def test_send_media_now_falls_back_to_the_configured_operator(tmp_path):
    """A turn started outside WeChat must still reach the operator."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-operator.sock")
    shared = state.ListenerState()
    shared.remember_context("operator-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
        operator_user="operator-a",
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply == {"ok": True, "sent": True, "to": "operator-a"}
    assert recorder.calls == [("operator-a", str(media.resolve()), "image", True)]


def test_send_media_now_prefers_the_waiting_conversation_over_the_operator(tmp_path):
    """A real WeChat turn must answer the person who asked, not the operator."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-prefer.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.remember_context("operator-a", "ctx-2")
    shared.mark_pending_reply("user-a")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
        operator_user="operator-a",
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["sent"] is True
    assert reply["to"] == "user-a"
    assert recorder.calls == [("user-a", str(media.resolve()), "image", True)]
    assert shared.peek_pending_reply() == "user-a"


def test_send_media_now_without_operator_refuses(tmp_path):
    """No marker and no configured operator must send nothing."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-refuse.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply == {
        "ok": True,
        "sent": False,
        "reason": "no pending weixin reply",
    }
    assert recorder.calls == []


def test_send_media_now_fallback_still_requires_a_context_token(tmp_path):
    """The fallback must not bypass the per-conversation context token."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-token.sock")
    shared = state.ListenerState()
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
        operator_user="operator-a",
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply == {
        "ok": True,
        "sent": False,
        "reason": "no context token for operator-a",
    }
    assert recorder.calls == []


def test_send_media_now_rejects_path_escape_before_callback(tmp_path):
    """A source outside the approved root must never reach media transport."""
    root = tmp_path / "approved"
    root.mkdir()
    outside = tmp_path / "private.jpg"
    outside.write_bytes(b"private")
    socket_path = str(tmp_path / "bridge-media-escape.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(outside),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "outside" in reply["error"]
    assert recorder.calls == []


def test_send_media_now_rejects_invalid_kind_and_disabled_voice_fallback(tmp_path):
    """Kind and voice-fallback gates run before any recipient lookup."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "message.ogg"
    media.write_bytes(b"audio")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    recorder = MediaRecorder()
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        shared,
        Recorder(),
        send_media=recorder,
        outbound_media_dirs=(str(root),),
    )

    bad_kind = _run(
        server._action_send_media_now(
            {"media_path": str(media), "kind": "audio"}
        )
    )
    assert bad_kind["ok"] is False
    assert "kind" in bad_kind["error"]

    voice = _run(
        server._action_send_media_now(
            {
                "media_path": str(media),
                "kind": "voice",
                "fallback_as_file": False,
            }
        )
    )
    assert voice["ok"] is False
    assert "not rendered" in voice["error"]
    assert recorder.calls == []


def test_send_media_now_reports_transport_failure(tmp_path):
    """A transport failure is reported with the recipient, never as success."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    socket_path = str(tmp_path / "bridge-media-fail.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(
        socket_path,
        shared,
        Recorder(),
        send_media=MediaRecorder(fail=True),
        outbound_media_dirs=(str(root),),
    )

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {
                    "action": "send_media_now",
                    "media_path": str(media),
                    "kind": "image",
                },
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "media send failed" in reply["error"]
    assert reply["to"] == "user-a"
    assert shared.peek_pending_reply() == "user-a"


def test_send_media_now_without_media_transport_is_an_error(tmp_path):
    """A bridge built without a media callback must say so, not claim success."""
    root = tmp_path / "approved"
    root.mkdir()
    media = root / "photo.jpg"
    media.write_bytes(b"jpeg")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    server = bridge_server.BridgeServer(
        str(tmp_path / "unused.sock"),
        shared,
        Recorder(),
        outbound_media_dirs=(str(root),),
    )

    reply = _run(
        server._action_send_media_now(
            {"media_path": str(media), "kind": "image"}
        )
    )
    assert reply["ok"] is False
    assert "not configured" in reply["error"]


def test_recent_include_outbound_returns_both_directions(tmp_path):
    """The opt-in read must merge the outbound half and label each message."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "hi", "text", 1))
    shared.add_outbound(state.RecentMessage("user-a", "hello", "text", 2))
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "recent", "limit": 5, "include_outbound": True},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is True
    assert reply["messages"] == [
        {
            "user_id": "user-a",
            "text": "hi",
            "kind": "text",
            "timestamp_ms": 1,
            "direction": "in",
        },
        {
            "user_id": "user-a",
            "text": "hello",
            "kind": "text",
            "timestamp_ms": 2,
            "direction": "out",
        },
    ]


def test_recent_rejects_a_non_boolean_include_outbound(tmp_path):
    """A malformed flag must be refused, not read as truthy."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    server = bridge_server.BridgeServer(socket_path, shared, Recorder())

    async def scenario():
        await server.start()
        try:
            return await _request(
                socket_path,
                {"action": "recent", "limit": 5, "include_outbound": "yes"},
            )
        finally:
            await server.stop()

    reply = _run(scenario())
    assert reply["ok"] is False
    assert "include_outbound" in reply["error"]
