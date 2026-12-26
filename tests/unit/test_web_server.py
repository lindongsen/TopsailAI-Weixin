'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Unit tests for the web channel at its real HTTP boundary.

The channel is a bridge client, so the properties worth asserting are the ones
that decide whether a message is mirrored or silently lost, and whether a
foreign page can reach the conversation:

1. The page shows the messages the bridge has received, and never a user id.
2. A message typed on the web is injected through `inject_inbound` and mirrored
   through `send` to the configured operator; a refused injection mirrors
   nothing; a failed mirror is reported as a partial result.
3. No operator configured means no send and no guessed recipient.
4. A cross-origin page cannot drive the send endpoint, and a foreign Host is
   refused.

A fake bridge server speaks the real JSON-line protocol over a real Unix
socket, so the socket call, the framing and the HTTP boundary are all exercised
rather than mocked away.
'''

import asyncio
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

import web_bridge
import web_config
import web_server


class FakeBridge:
    """A real Unix-socket bridge that records every request."""

    def __init__(self, socket_path: str) -> None:
        """Store the socket path and start with an empty request log.

        Args:
            socket_path (str): Absolute path of the socket to bind.
        """
        self.socket_path = socket_path
        self.requests = []
        self.replies = {}
        self._server = None

    def reply_for(self, action: str, reply: dict) -> None:
        """Set the reply one action returns.

        Args:
            action (str): The bridge action name.
            reply (dict): The reply body.
        """
        self.replies[action] = reply

    async def _handle(self, reader, writer) -> None:
        """Serve one request line and close the connection."""
        try:
            raw = await reader.readline()
            request = json.loads(raw.decode("utf-8"))
            self.requests.append(request)
            action = request.get("action")
            reply = self.replies.get(action, {"ok": True})
        except Exception as error:  # pragma: no cover - defensive
            reply = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        try:
            writer.write(json.dumps(reply).encode("utf-8") + b"\n")
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _start(self) -> None:
        """Bind the socket."""
        self._server = await asyncio.start_unix_server(
            self._handle, path=self.socket_path
        )

    async def _stop(self) -> None:
        """Close the socket."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


class BridgeThread:
    """Run a FakeBridge on its own event loop in a background thread."""

    def __init__(self, socket_path: str) -> None:
        """Create the bridge and the thread that serves it.

        Args:
            socket_path (str): Absolute path of the socket to bind.
        """
        self.bridge = FakeBridge(socket_path)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        """Run the loop until it is stopped."""
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self.bridge._start())
        self._loop.run_forever()
        self._loop.run_until_complete(self.bridge._stop())
        self._loop.close()

    def start(self) -> None:
        """Start serving and wait until the socket exists."""
        self._thread.start()
        deadline = 50
        while deadline > 0 and not os.path.exists(self.bridge.socket_path):
            threading.Event().wait(0.02)
            deadline -= 1

    def stop(self) -> None:
        """Stop serving and join the thread."""
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


def _config(tmp_path, **overrides):
    """Build a web channel config pointing at a temporary bridge socket.

    Args:
        tmp_path: The pytest temporary directory.
        **overrides: Fields to replace.

    Returns:
        web_config.WebConfig: The resolved configuration.
    """
    values = dict(
        host="127.0.0.1",
        port=0,
        max_messages=50,
        bridge_socket=str(tmp_path / "bridge.sock"),
        bridge_timeout_s=2.0,
        operator_user="operator@im.wechat",
        allowed_hosts=("localhost", "127.0.0.1", "::1"),
    )
    values.update(overrides)
    return web_config.WebConfig(**values)


class Channel:
    """A running web channel plus its fake bridge."""

    def __init__(self, tmp_path, **overrides) -> None:
        """Start the bridge and the HTTP server.

        Args:
            tmp_path: The pytest temporary directory.
            **overrides: Config fields to replace.
        """
        self.config = _config(tmp_path, **overrides)
        self.bridge = BridgeThread(self.config.bridge_socket)
        self.bridge.start()
        self.server = web_server.build_server(self.config)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        """Stop the HTTP server and the bridge."""
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self.bridge.stop()

    def url(self, path: str) -> str:
        """Return the absolute URL of one path.

        Args:
            path (str): The request path.

        Returns:
            str: The absolute URL.
        """
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str, host: str | None = None):
        """Perform one GET request.

        Args:
            path (str): The request path.
            host (str | None): Optional Host header override.

        Returns:
            tuple: The status code and the decoded body.
        """
        request = urllib.request.Request(self.url(path))
        if host is not None:
            request.add_header("Host", host)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def post(self, path: str, payload, headers=None):
        """Perform one POST request.

        Args:
            path (str): The request path.
            payload: The JSON body, or raw bytes.
            headers (dict | None): Extra headers.

        Returns:
            tuple: The status code and the decoded body.
        """
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        request = urllib.request.Request(self.url(path), data=body, method="POST")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8")


@pytest.fixture
def channel(tmp_path):
    """Provide one running web channel and close it after the test."""
    instance = Channel(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


SEND_HEADERS = {
    "Content-Type": "application/json",
    "X-Requested-With": "topsailai-weixin-web",
}


def test_page_is_served_without_a_user_id(channel):
    """The page must render and must not name a user id."""
    status, body = channel.get("/")

    assert status == 200
    assert "TopsailAI Weixin" in body
    assert "user_id" not in body
    assert "operator@im.wechat" not in body


def test_messages_endpoint_shows_inbound_text_without_user_id(channel):
    """The message list must carry the text and never the sender id."""
    channel.bridge.bridge.reply_for(
        "status", {"ok": True, "logged_in": True, "account_id": "bot"}
    )
    channel.bridge.bridge.reply_for(
        "recent",
        {
            "ok": True,
            "messages": [
                {
                    "user_id": "operator@im.wechat",
                    "text": "hello from wechat",
                    "kind": "text",
                    "timestamp_ms": 1700000000000,
                    "direction": "in",
                }
            ],
        },
    )

    status, body = channel.get("/api/messages")

    payload = json.loads(body)
    assert status == 200
    assert payload["ok"] is True
    assert payload["logged_in"] is True
    assert payload["messages"] == [
        {
            "text": "hello from wechat",
            "kind": "text",
            "timestamp_ms": 1700000000000,
            "direction": "in",
        }
    ]
    assert "user_id" not in body
    assert "operator@im.wechat" not in body


def test_messages_endpoint_asks_the_bridge_for_both_directions(channel):
    """The channel must request the outbound half, or the page shows one side."""
    channel.bridge.bridge.reply_for(
        "status", {"ok": True, "logged_in": True, "account_id": "bot"}
    )
    channel.bridge.bridge.reply_for("recent", {"ok": True, "messages": []})

    channel.get("/api/messages")

    recent_requests = [
        request
        for request in channel.bridge.bridge.requests
        if request.get("action") == "recent"
    ]
    assert recent_requests
    assert recent_requests[0].get("include_outbound") is True


def test_messages_endpoint_shows_an_outbound_reply_beside_the_inbound_one(channel):
    """A message sent to WeChat must appear on the page, labelled as sent."""
    channel.bridge.bridge.reply_for(
        "status", {"ok": True, "logged_in": True, "account_id": "bot"}
    )
    channel.bridge.bridge.reply_for(
        "recent",
        {
            "ok": True,
            "messages": [
                {
                    "user_id": "operator@im.wechat",
                    "text": "hello from wechat",
                    "kind": "text",
                    "timestamp_ms": 1700000000000,
                    "direction": "in",
                },
                {
                    "user_id": "operator@im.wechat",
                    "text": "the agent's answer",
                    "kind": "text",
                    "timestamp_ms": 1700000001000,
                    "direction": "out",
                },
            ],
        },
    )

    status, body = channel.get("/api/messages")

    payload = json.loads(body)
    assert status == 200
    assert [message["text"] for message in payload["messages"]] == [
        "hello from wechat",
        "the agent's answer",
    ]
    assert [message["direction"] for message in payload["messages"]] == ["in", "out"]
    assert "user_id" not in body
    assert "operator@im.wechat" not in body


def test_messages_endpoint_reports_an_unreachable_bridge(tmp_path):
    """A missing bridge must be reported, not rendered as an empty list."""
    config = _config(tmp_path, bridge_socket=str(tmp_path / "absent.sock"))
    channel = web_server.WebChannel(config)

    result = channel.messages()

    assert result["ok"] is False
    assert "error" in result
    assert result["messages"] == []


def test_send_injects_then_mirrors_to_the_operator(channel):
    """A web message must reach the agent and be mirrored to WeChat."""
    status, body = channel.post("/api/send", {"text": "hello agent"}, SEND_HEADERS)

    payload = json.loads(body)
    assert status == 200
    assert payload == {"ok": True, "mirrored": True}
    actions = [request["action"] for request in channel.bridge.bridge.requests]
    assert actions == ["inject_inbound", "send"]
    injected, mirrored = channel.bridge.bridge.requests
    assert injected["user_id"] == "operator@im.wechat"
    assert injected["text"] == "hello agent"
    assert injected["kind"] == "text"
    assert mirrored["to"] == "operator@im.wechat"
    assert mirrored["text"] == "hello agent"


def test_refused_injection_mirrors_nothing(channel):
    """A message the listener refuses must not appear in WeChat."""
    channel.bridge.bridge.reply_for(
        "inject_inbound", {"ok": False, "error": "listener refused"}
    )

    status, body = channel.post("/api/send", {"text": "hello"}, SEND_HEADERS)

    payload = json.loads(body)
    assert status == 400
    assert payload["ok"] is False
    assert "listener refused" in payload["error"]
    actions = [request["action"] for request in channel.bridge.bridge.requests]
    assert actions == ["inject_inbound"]


def test_failed_mirror_is_a_partial_result(channel):
    """A failed mirror must not claim the message was not delivered."""
    channel.bridge.bridge.reply_for(
        "send", {"ok": False, "error": "no conversation with operator@im.wechat"}
    )

    status, body = channel.post("/api/send", {"text": "hello"}, SEND_HEADERS)

    payload = json.loads(body)
    assert status == 200
    assert payload["ok"] is True
    assert payload["mirrored"] is False
    assert "no conversation" in payload["mirror_error"]


def test_send_without_an_operator_is_refused(tmp_path):
    """An empty allowlist leaves no recipient, so nothing is sent."""
    channel = Channel(tmp_path, operator_user="")
    try:
        status, body = channel.post("/api/send", {"text": "hello"}, SEND_HEADERS)
    finally:
        channel.close()

    payload = json.loads(body)
    assert status == 400
    assert payload["ok"] is False
    assert "operator" in payload["error"]
    assert channel.bridge.bridge.requests == []


def test_send_refuses_empty_and_oversized_text(channel):
    """An empty or over-long message must not reach the bridge."""
    status, body = channel.post("/api/send", {"text": "   "}, SEND_HEADERS)
    assert status == 400
    assert json.loads(body)["ok"] is False

    too_long = "a" * (web_bridge.MAX_TEXT_CHARS + 1)
    status, body = channel.post("/api/send", {"text": too_long}, SEND_HEADERS)
    assert status == 400
    assert json.loads(body)["ok"] is False

    assert channel.bridge.bridge.requests == []


def test_send_requires_the_json_content_type(channel):
    """A form-encoded cross-origin post must be refused."""
    status, body = channel.post(
        "/api/send",
        {"text": "hello"},
        {"Content-Type": "text/plain", "X-Requested-With": "topsailai-weixin-web"},
    )

    assert status == 415
    assert channel.bridge.bridge.requests == []


def test_send_requires_the_custom_header(channel):
    """A cross-origin page cannot set the custom header without a preflight."""
    status, body = channel.post(
        "/api/send", {"text": "hello"}, {"Content-Type": "application/json"}
    )

    assert status == 403
    assert channel.bridge.bridge.requests == []


def test_foreign_host_is_refused(channel):
    """A DNS-rebinding request must not read the conversation."""
    status, body = channel.get("/api/messages", host="evil.example:8787")

    assert status == 403
    assert json.loads(body)["ok"] is False


def test_unknown_path_is_not_found(channel):
    """An unknown path must answer 404, not the page."""
    status, body = channel.get("/nope")

    assert status == 404


def test_oversized_body_is_refused(channel):
    """One request must not be able to exhaust memory."""
    status, body = channel.post(
        "/api/send", b"x" * (web_server.MAX_BODY_BYTES + 1), SEND_HEADERS
    )

    assert status == 413
    assert channel.bridge.bridge.requests == []


def test_config_defaults_are_loopback(monkeypatch):
    """The channel must bind loopback and read the operator from the allowlist."""
    for name in (
        "TOPSAILAI_WEIXIN_WEB_HOST",
        "TOPSAILAI_WEIXIN_WEB_PORT",
        "TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES",
        "TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS",
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", " user-a , user-b ")

    resolved = web_config.load_config()

    assert resolved.host == "127.0.0.1"
    assert resolved.port == web_config.DEFAULT_PORT
    assert resolved.max_messages == web_config.DEFAULT_MAX_MESSAGES
    assert resolved.operator_user == "user-a"
    assert resolved.allowed_hosts == web_config.DEFAULT_ALLOWED_HOSTS


def test_config_clamps_the_message_bound(monkeypatch):
    """A bound above the bridge limit must be clamped, not rejected by it."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES", "999")

    assert web_config.load_config().max_messages == 50


def test_config_falls_back_on_invalid_values(monkeypatch):
    """An invalid port or timeout must not become zero."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WEB_PORT", "not-a-port")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "-5")

    resolved = web_config.load_config()

    assert resolved.port == web_config.DEFAULT_PORT
    assert resolved.bridge_timeout_s == pytest.approx(15.0)
