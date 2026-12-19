'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the weixin tool module.
'''

import json
import os
import socket
import threading

import pytest

import weixin_tool


class FakeBridge:
    """A minimal Unix socket server that answers one request per connection."""

    def __init__(self, reply):
        self.reply = reply
        self.requests = []
        # AF_UNIX paths are limited to 108 bytes, and pytest's tmp_path already
        # consumes most of that budget. A short file name keeps the suite
        # runnable when the temporary root lives inside the project.
        self.socket_path = os.path.join(
            os.environ["PYTEST_TMP_SOCKET_DIR"], f"b{id(self)}.sock"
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


def test_tools_registry_shape():
    """The module must expose the four documented actions."""
    assert set(weixin_tool.TOOLS) == {"send", "send_media", "recent", "status"}
    assert weixin_tool.FLAG_TOOL_ENABLED is False
    for name in weixin_tool.TOOLS:
        assert callable(weixin_tool.TOOLS[name])
        assert weixin_tool.TOOLS[name].__doc__


def test_tools_info_matches_registry():
    """Every action must have a schema and a matching function name."""
    assert set(weixin_tool.TOOLS_INFO) == set(weixin_tool.TOOLS)
    for action, info in weixin_tool.TOOLS_INFO.items():
        assert info["function"]["name"] == f"weixin_tool-{action}"
        assert info["function"]["description"]


def test_import_has_no_side_effects():
    """Importing the module must not create a socket or connect anywhere."""
    config = weixin_tool._load_config()
    assert not os.path.exists(config.socket_path)


def test_send_success(bridge_factory):
    """A successful bridge reply maps to the literal ok."""
    bridge = bridge_factory({"ok": True})
    result = weixin_tool.send("user@im.wechat", "hello")
    assert result == "ok"
    assert bridge.requests[0]["action"] == "send"
    assert bridge.requests[0]["to"] == "user@im.wechat"
    assert bridge.requests[0]["text"] == "hello"


def test_send_bridge_error_is_returned(bridge_factory):
    """A bridge-level failure must surface as an error string, not an exception."""
    bridge_factory({"ok": False, "error": "no context token for this user"})
    result = weixin_tool.send("user@im.wechat", "hello")
    assert result == "error: no context token for this user"


def test_send_rejects_empty_arguments(bridge_factory):
    """Empty arguments must fail before any bridge call."""
    bridge = bridge_factory({"ok": True})
    assert weixin_tool.send("", "hello").startswith("error:")
    assert weixin_tool.send("user@im.wechat", "").startswith("error:")
    assert weixin_tool.send(None, "hello").startswith("error:")
    assert bridge.requests == []


def test_send_missing_bridge_is_actionable(monkeypatch, socket_dir):
    """A missing listener must produce a hint that names the next step."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET", os.path.join(socket_dir, "absent.sock")
    )
    result = weixin_tool.send("user@im.wechat", "hello")
    assert result.startswith("error:")
    assert "listener" in result


def test_recent_returns_json(bridge_factory):
    """Recent messages must be returned as a JSON array."""
    messages = [
        {"user_id": "u1@im.wechat", "text": "hi", "type": "text", "timestamp_ms": 1}
    ]
    bridge = bridge_factory({"ok": True, "messages": messages})
    result = weixin_tool.recent(5)
    assert json.loads(result) == messages
    assert bridge.requests[0]["action"] == "recent"
    assert bridge.requests[0]["limit"] == 5


def test_recent_validates_limit(bridge_factory):
    """Out-of-range and non-integer limits must be rejected locally."""
    bridge = bridge_factory({"ok": True, "messages": []})
    assert weixin_tool.recent(0).startswith("error:")
    assert weixin_tool.recent(51).startswith("error:")
    assert weixin_tool.recent("abc").startswith("error:")
    assert bridge.requests == []


def test_recent_default_limit(bridge_factory):
    """The default limit must be ten."""
    bridge = bridge_factory({"ok": True, "messages": []})
    weixin_tool.recent()
    assert bridge.requests[0]["limit"] == 10


def test_status_reports_fields(bridge_factory):
    """Status must expose the documented summary fields."""
    bridge_factory(
        {"ok": True, "logged_in": True, "account_id": "bot@example.bot", "last_error": ""}
    )
    result = json.loads(weixin_tool.status())
    assert result["running"] is True
    assert result["logged_in"] is True
    assert result["account_id"] == "bot@example.bot"
    assert result["last_error"] == ""


def test_config_defaults(monkeypatch):
    """Configuration must fall back to documented defaults."""
    for name in (
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
        "TOPSAILAI_WEIXIN_TIMEOUT_MS",
    ):
        monkeypatch.delenv(name, raising=False)

    config = weixin_tool._load_config()
    assert config.socket_path.endswith("bridge.sock")
    assert config.timeout_s == pytest.approx(15.0)


def test_config_rejects_bad_timeout(monkeypatch):
    """A malformed timeout must fall back instead of crashing."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "not-a-number")
    assert weixin_tool._load_config().timeout_s == pytest.approx(15.0)

    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "-5")
    assert weixin_tool._load_config().timeout_s == pytest.approx(15.0)


def test_send_media_success(bridge_factory):
    """A media request must carry its recipient, absolute path, and kind."""
    bridge = bridge_factory({"ok": True})
    result = weixin_tool.send_media(
        "user@im.wechat", "/approved/photo.jpg", "image"
    )
    assert result == "ok"
    assert bridge.requests[0] == {
        "action": "send_media",
        "to": "user@im.wechat",
        "media_path": "/approved/photo.jpg",
        "kind": "image",
        "fallback_as_file": True,
    }


def test_send_media_rejects_invalid_arguments_before_bridge(bridge_factory):
    """Malformed media calls must not touch the local bridge."""
    bridge = bridge_factory({"ok": True})
    assert weixin_tool.send_media("", "/approved/a.jpg", "image").startswith(
        "error:"
    )
    assert weixin_tool.send_media("user@im.wechat", "", "image").startswith(
        "error:"
    )
    assert weixin_tool.send_media(
        "user@im.wechat", "/approved/a.jpg", "archive"
    ).startswith("error:")
    assert weixin_tool.send_media(
        "user@im.wechat", "/approved/a.wav", "voice", "yes"
    ).startswith("error:")
    assert bridge.requests == []


def test_send_media_voice_can_disable_file_fallback(bridge_factory):
    """The explicit false value reaches the bridge without coercion."""
    bridge = bridge_factory({"ok": False, "error": "native voice unsupported"})

    result = weixin_tool.send_media(
        "user@im.wechat",
        "/approved/message.wav",
        "voice",
        fallback_as_file=False,
    )

    assert result == "error: native voice unsupported"
    assert bridge.requests[0]["fallback_as_file"] is False


def test_send_media_bridge_failure_is_returned(bridge_factory):
    """A rejected media source must stay a visible tool failure."""
    bridge_factory({"ok": False, "error": "media path is outside approved roots"})
    result = weixin_tool.send_media(
        "user@im.wechat", "/private/photo.jpg", "image"
    )
    assert result == "error: media path is outside approved roots"
