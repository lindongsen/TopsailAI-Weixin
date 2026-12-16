'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the mid-turn WeChat reply tool.

The tool exists so the agent can answer the operator while a task keeps running.
These tests pin the three properties that make it safe: it can only address the
waiting conversation, it never consumes the reply marker, and it is a separate
module from weixin_tool.py so enabling it cannot expose send or recent.
'''

import json
import os
import socket
import threading

import pytest

import weixin_chat


class FakeBridge:
    """A minimal Unix socket server that answers one request per connection."""

    def __init__(self, reply):
        self.reply = reply
        self.requests = []
        # AF_UNIX paths are limited to 108 bytes, so a short file name keeps the
        # suite runnable when the temporary root lives inside the project.
        self.socket_path = os.path.join(
            os.environ["PYTEST_TMP_SOCKET_DIR"], f"c{id(self)}.sock"
        )
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.socket_path)
        self._server.listen(8)
        self._stopped = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stopped:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if data:
                    self.requests.append(json.loads(data.split(b"\n", 1)[0]))
                body = json.dumps(self.reply, ensure_ascii=False).encode("utf-8")
                conn.sendall(body + b"\n")

    def close(self):
        self._stopped = True
        self._server.close()
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)


@pytest.fixture
def socket_dir(tmp_path, monkeypatch):
    """Provide a private directory for bridge sockets."""
    monkeypatch.setenv("PYTEST_TMP_SOCKET_DIR", str(tmp_path))
    return str(tmp_path)


@pytest.fixture
def bridge_factory(socket_dir, monkeypatch):
    """Create fake bridges and point the tool at them."""
    created = []

    def make(reply):
        bridge = FakeBridge(reply)
        created.append(bridge)
        monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", bridge.socket_path)
        monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "3000")
        return bridge

    yield make

    for bridge in created:
        bridge.close()


def test_registry_exposes_only_the_reply_action():
    """One action only: the tool must not grow a recipient parameter."""
    assert set(weixin_chat.TOOLS) == {"reply"}
    assert callable(weixin_chat.TOOLS["reply"])
    assert weixin_chat.TOOLS["reply"].__doc__


def test_tool_info_matches_registry():
    """The schema must describe the same single action."""
    assert set(weixin_chat.TOOLS_INFO) == set(weixin_chat.TOOLS)
    info = weixin_chat.TOOLS_INFO["reply"]["function"]
    assert info["name"] == "weixin_chat-reply"
    assert info["description"]
    assert list(info["parameters"]["properties"]) == ["text"]
    assert info["parameters"]["required"] == ["text"]


def test_tool_is_enabled_without_an_allowlist():
    """Enabling must not require TOPSAILAI_ENABLED_TOOLS.

    That variable is an allowlist, so requiring it would silently disable every
    built-in tool that is not named in it.
    """
    assert weixin_chat.FLAG_TOOL_ENABLED is True


def test_import_has_no_side_effects():
    """Importing the module must not create a socket or connect anywhere."""
    config = weixin_chat.weixin_bridge.load_config()
    assert not os.path.exists(config.socket_path)


def test_reply_sends_to_the_waiting_conversation(bridge_factory):
    """A successful bridge reply maps to the literal ok."""
    bridge = bridge_factory({"ok": True, "sent": True, "to": "user-a"})
    result = weixin_chat.reply("still working on it")
    assert result == "ok"
    assert bridge.requests[0]["action"] == "reply_now"
    assert bridge.requests[0]["text"] == "still working on it"
    assert "to" not in bridge.requests[0]


def test_reply_reports_when_nothing_is_waiting(bridge_factory):
    """A terminal turn has no waiting conversation, which is not an error."""
    bridge_factory({"ok": True, "sent": False, "reason": "no pending weixin reply"})
    result = weixin_chat.reply("hello")
    assert result == "not sent: no pending weixin reply"


def test_reply_surfaces_bridge_error(bridge_factory):
    """A bridge-level failure must surface as an error string."""
    bridge_factory({"ok": False, "error": "reply failed: transport down"})
    assert weixin_chat.reply("hello") == "error: reply failed: transport down"


def test_reply_rejects_empty_text(bridge_factory):
    """Empty text must fail before any bridge call."""
    bridge = bridge_factory({"ok": True, "sent": True})
    assert weixin_chat.reply("").startswith("error:")
    assert weixin_chat.reply("   ").startswith("error:")
    assert weixin_chat.reply(None).startswith("error:")
    assert bridge.requests == []


def test_reply_rejects_oversized_text(bridge_factory):
    """An oversized message must be refused locally, not truncated silently."""
    bridge = bridge_factory({"ok": True, "sent": True})
    result = weixin_chat.reply("x" * (weixin_chat.MAX_TEXT_CHARS + 1))
    assert result.startswith("error:")
    assert "longer than" in result
    assert bridge.requests == []


def test_reply_missing_bridge_is_actionable(monkeypatch, socket_dir):
    """A missing listener must produce a hint that names the next step."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET", os.path.join(socket_dir, "absent.sock")
    )
    result = weixin_chat.reply("hello")
    assert result.startswith("error:")
    assert "listener" in result


def test_reply_does_not_consume_the_pending_marker(tmp_path):
    """The final answer must still have a recipient after a mid-turn reply.

    This is the property that makes the tool safe: the reply hook consumes the
    marker, so a mid-turn reply that consumed it would leave the final answer
    with nowhere to go.
    """
    import asyncio

    import bridge_server
    import state

    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")

    sent = []

    async def send_text(user_id, text):
        sent.append((user_id, text))

    server = bridge_server.BridgeServer(socket_path, shared, send_text)

    async def scenario():
        await server.start()
        try:
            reader, writer = await asyncio.open_unix_connection(socket_path)
            try:
                payload = {"action": "reply_now", "text": "interim answer"}
                writer.write(json.dumps(payload).encode("utf-8") + b"\n")
                await writer.drain()
                raw = await reader.readline()
            finally:
                writer.close()
                await writer.wait_closed()
            return json.loads(raw.decode("utf-8"))
        finally:
            await server.stop()

    reply = asyncio.run(scenario())
    assert reply["ok"] is True
    assert reply["sent"] is True
    assert reply["to"] == "user-a"
    # The interim answer carries the reply marker so the operator can tell it
    # from the final answer, which arrives unprefixed when the turn ends.
    assert sent == [("user-a", f"{bridge_server.REPLY_PREFIX}interim answer")]
    # The marker survives, so the final answer still reaches the same person.
    assert shared.peek_pending_reply() == "user-a"
