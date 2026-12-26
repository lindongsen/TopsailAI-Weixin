'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: End-to-end test of the listener against a fake iLink Bot server.

This exercises the real path with no mocks inside the listener: a local HTTP
server speaks the iLink protocol, the listener long-polls it, delivers the
message into a real session FIFO, and the bridge socket sends a reply back
through the same server.

The fake server is a local loopback address, so the test proves the transport
and the framing rather than only the internal function calls.
'''

import asyncio
import json
import os
import sys
import threading
import time

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web

import bridge_server
import config as listener_config
import pipe_writer
import state
from weixin_adapter import WeixinAdapter
from weixin_listener import Listener

TOKEN = "test-bot-token"
ACCOUNT_ID = "bot-account@example.bot"
BOT_USER_ID = "bot-user@im.wechat"
HUMAN_USER_ID = "human-user@im.wechat"


class FakeIlink:
    """Minimal iLink Bot server: getupdates, sendmessage, getconfig."""

    def __init__(self) -> None:
        self.sent = []
        self.polls = 0
        self._pending = [
            {
                "message_id": 1,
                "from_user_id": HUMAN_USER_ID,
                "to_user_id": BOT_USER_ID,
                "client_id": "c1",
                "create_time_ms": 1700000000000,
                "message_type": 1,
                "message_state": 2,
                "context_token": "ctx-human",
                "item_list": [{"type": 1, "text_item": {"text": "hello agent"}}],
            }
        ]

    async def get_updates(self, request: web.Request) -> web.Response:
        self.polls += 1
        messages = self._pending
        self._pending = []
        return web.json_response(
            {"ret": 0, "get_updates_buf": f"cursor-{self.polls}", "msgs": messages}
        )

    async def send_message(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.sent.append(body)
        return web.json_response({"ret": 0})

    async def get_config(self, request: web.Request) -> web.Response:
        return web.json_response({"ret": 0, "typing_ticket": "ticket-1"})

    async def send_typing(self, request: web.Request) -> web.Response:
        return web.json_response({"ret": 0})


def _build_app(fake: FakeIlink) -> web.Application:
    app = web.Application()
    app.router.add_post("/ilink/bot/getupdates", fake.get_updates)
    app.router.add_post("/ilink/bot/sendmessage", fake.send_message)
    app.router.add_post("/ilink/bot/getconfig", fake.get_config)
    app.router.add_post("/ilink/bot/sendtyping", fake.send_typing)
    return app


def _write_credentials(token_path: str, base_url: str) -> None:
    payload = {
        "token": TOKEN,
        "baseUrl": base_url,
        "accountId": ACCOUNT_ID,
        "userId": BOT_USER_ID,
    }
    with open(token_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.chmod(token_path, 0o600)


def _read_fifo(fifo_path: str, timeout_s: float = 5.0) -> bytes:
    deadline = time.monotonic() + timeout_s
    fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        collected = b""
        while time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                time.sleep(0.02)
                continue
            if chunk:
                collected += chunk
                if b"EOF\n" in collected:
                    return collected
            else:
                time.sleep(0.02)
        return collected
    finally:
        os.close(fd)


def _sent_texts(fake: "FakeIlink", text: str) -> list:
    """Return the sent messages whose text item equals the given text.

    Progress reports share the same sendmessage endpoint as agent replies, so a
    test that asserts on a reply must select it by text instead of assuming it
    is the only message the server received.

    Args:
        fake (FakeIlink): The fake server that recorded the sends.
        text (str): The exact text to select.

    Returns:
        list: The matching request bodies, in send order.
    """
    selected = []
    for body in fake.sent:
        items = (body.get("msg") or {}).get("item_list") or []
        for item in items:
            if (item.get("text_item") or {}).get("text") == text:
                selected.append(body)
                break
    return selected


class FakeCliAgent:
    """Stand-in for the public-CLI agent client.

    The listener only depends on the set_progress/deliver/stop seam, so this
    fake plays the TopsailAI side: it creates the session FIFO and writes the
    framed payload exactly as the real CLI would. That keeps the test on the
    real transport without launching TopsailAI or touching its internals.
    """

    def __init__(self, fifo_path: str, pid: int) -> None:
        """Store the FIFO this fake agent serves.

        Args:
            fifo_path (str): FIFO the fake agent creates on first delivery.
            pid (int): Pid reported in the started stage.
        """
        self._fifo_path = fifo_path
        self._pid = pid
        self._progress = None
        self.stopped = False

    def set_progress(self, progress) -> None:
        """Attach the listener's stage reporter.

        Args:
            progress (callable): Receives (event, detail), or None.
        """
        self._progress = progress

    def _emit(self, event: str, detail: str = "") -> None:
        """Report one stage the way the real client does.

        Args:
            event (str): Stage name understood by format_stage.
            detail (str): Optional pid or byte count.
        """
        if self._progress is not None:
            self._progress(event, detail)

    async def deliver(self, text: str) -> bool:
        """Create the FIFO when needed, then write one framed message.

        Args:
            text (str): The inbound WeChat message.

        Returns:
            bool: True when the payload was written.
        """
        self._emit("agent_starting")
        if not os.path.exists(self._fifo_path):
            os.mkfifo(self._fifo_path)
        self._emit("agent_started", str(self._pid))
        self._emit("pipe_waiting")
        self._emit("pipe_ready")
        written = await asyncio.to_thread(
            pipe_writer.deliver, self._fifo_path, text, 3.0
        )
        self._emit("delivered", str(written))
        return True

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped = True


def _fifo_agent(fifo_path: str, pid: int) -> FakeCliAgent:
    """Build a fake CLI agent that serves one FIFO.

    Args:
        fifo_path (str): FIFO the fake agent creates on first delivery.
        pid (int): Pid reported in the started stage.

    Returns:
        FakeCliAgent: A client wired to the real FIFO transport.
    """
    return FakeCliAgent(fifo_path, pid)


def test_listener_delivers_inbound_and_sends_reply(tmp_path):
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.999.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 999)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
            assert payload == b"hello agent\nEOF\n"

            reply = await _bridge_send(
                resolved.socket_path, HUMAN_USER_ID, "reply from agent"
            )
            assert reply["ok"] is True

            await asyncio.sleep(0.1)
            assert fake.sent, "the listener did not send the reply"
            assert fake.sent[0]["msg"]["context_token"] == "ctx-human"
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


async def _bridge_send(socket_path: str, user_id: str, text: str) -> dict:
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(
            json.dumps({"action": "send", "to": user_id, "text": text}).encode()
            + b"\n"
        )
        await writer.drain()
        raw = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(raw.decode("utf-8"))


def test_allowlist_drops_unknown_user(tmp_path):
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.1000.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=1.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=("someone-else@im.wechat",),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 1000)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 1.5)
            assert payload == b""
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


async def _bridge_reply_pending(socket_path: str, text: str) -> dict:
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(
            json.dumps({"action": "reply_pending", "text": text}).encode() + b"\n"
        )
        await writer.drain()
        raw = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(raw.decode("utf-8"))


def test_reply_pending_answers_the_waiting_conversation(tmp_path):
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.2000.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 2000)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
            assert payload == b"hello agent\nEOF\n"

            first = await _bridge_reply_pending(
                resolved.socket_path, "answer for the human"
            )
            assert first["ok"] is True
            assert first["sent"] is True
            assert first["to"] == HUMAN_USER_ID

            await asyncio.sleep(0.1)
            replies = _sent_texts(fake, "answer for the human")
            assert replies, "the reply never reached the server"
            assert replies[0]["msg"]["context_token"] == "ctx-human"
            assert replies[0]["msg"]["to_user_id"] == HUMAN_USER_ID

            second = await _bridge_reply_pending(
                resolved.socket_path, "a terminal turn"
            )
            assert second["sent"] is False
            # Progress reports also travel through the same server, so the
            # assertion is on the reply text rather than on the total count.
            assert not _sent_texts(fake, "a terminal turn")
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


def test_inbound_message_is_acknowledged_and_delivery_is_reported(tmp_path):
    """The operator sees the arrival and the delivery, in that order.

    This is the whole point of the progress feature: the listener runs as a
    background service, so WeChat is the only place the operator can observe it.
    The test asserts on the real path, from the fake iLink server through the
    real FIFO and back out through the same server.
    """
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.3000.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 3000)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
            assert payload == b"hello agent\nEOF\n"

            # The reporter sends asynchronously, so wait for the queue to drain.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if _sent_texts(fake, "✅ Message delivered to the agent."):
                    break
                await asyncio.sleep(0.05)

            texts = _all_sent_texts(fake)
            assert "ℹ️ Message received." in texts, texts
            assert "✅ Message delivered to the agent." in texts, texts
            # The acknowledgement must arrive before the delivery report, so the
            # operator never sees success before the message was even accepted.
            assert texts.index("ℹ️ Message received.") < texts.index("✅ Message delivered to the agent.")
            # Every report goes to the conversation that sent the message.
            for body in fake.sent:
                assert body["msg"]["to_user_id"] == HUMAN_USER_ID
                assert body["msg"]["context_token"] == "ctx-human"
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


def _all_sent_texts(fake: "FakeIlink") -> list:
    """Return every text the fake server received, in send order.

    Args:
        fake (FakeIlink): The fake server that recorded the sends.

    Returns:
        list: The text of each sent message.
    """
    texts = []
    for body in fake.sent:
        for item in (body.get("msg") or {}).get("item_list") or []:
            text = (item.get("text_item") or {}).get("text")
            if isinstance(text, str):
                texts.append(text)
                break
    return texts


def test_progress_can_be_disabled(tmp_path):
    """An operator who wants a quiet bot can turn the reports off."""
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.3100.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
        progress_enabled=False,
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 3100)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
            assert payload == b"hello agent\nEOF\n"
            await asyncio.sleep(0.3)
            assert _all_sent_texts(fake) == []
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


def test_two_messages_in_a_row_send_the_receipts_once(tmp_path):
    """A burst of messages must not repeat the two per-message receipts.

    The operator sends two messages inside the default window. Both reach the
    agent, but the two receipts are sent once, so the chat is not flooded.
    """
    fake = FakeIlink()
    fake._pending = [
        {
            "message_id": 1,
            "from_user_id": HUMAN_USER_ID,
            "to_user_id": BOT_USER_ID,
            "client_id": "c1",
            "create_time_ms": 1700000000000,
            "message_type": 1,
            "message_state": 2,
            "context_token": "ctx-human",
            "item_list": [{"type": 1, "text_item": {"text": "first message"}}],
        },
        {
            "message_id": 2,
            "from_user_id": HUMAN_USER_ID,
            "to_user_id": BOT_USER_ID,
            "client_id": "c2",
            "create_time_ms": 1700000001000,
            "message_type": 1,
            "message_state": 2,
            "context_token": "ctx-human",
            "item_list": [{"type": 1, "text_item": {"text": "second message"}}],
        },
    ]
    fifo_path = str(tmp_path / "sess.3200.session.pipe")
    os.mkfifo(fifo_path)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 3200)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
            assert b"first message\nEOF\n" in payload, payload
            assert b"second message\nEOF\n" in payload, payload

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if _sent_texts(fake, "✅ Message delivered to the agent."):
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)

            texts = _all_sent_texts(fake)
            assert texts.count("ℹ️ Message received.") == 1, texts
            assert texts.count("✅ Message delivered to the agent.") == 1, texts
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())
async def _bridge_status(socket_path: str) -> dict:
    """Ask the bridge for its current login state.

    Args:
        socket_path (str): The bridge socket path.

    Returns:
        dict: The decoded status reply.
    """
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(json.dumps({"action": "status"}).encode() + b"\n")
        await writer.drain()
        raw = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(raw.decode("utf-8"))


def test_connect_marker_keeps_the_bridge_without_logging_in(tmp_path):
    """With the marker present the listener serves the bridge but never WeChat.

    This is the agent-facing half of the bridge on a host that must not talk to
    WeChat: no login, no poll, the bridge socket still answers, and an outbound
    send is refused with the marker reason instead of the missing-token error.
    """
    fake = FakeIlink()
    fifo_path = str(tmp_path / "sess.999.session.pipe")
    os.mkfifo(fifo_path)
    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        pipe_wait_s=3.0,
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
    )

    from rotating_log import RotatingLog

    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)

    # The marker file is the whole decision: its presence closes the gate.
    marker = resolved.resolved_connect_marker_path
    with open(marker, "w", encoding="utf-8"):
        pass

    async def scenario():
        runner = web.AppRunner(_build_app(fake))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        _write_credentials(resolved.token_path, base_url)
        resolved.base_url = base_url

        supervisor = _fifo_agent(fifo_path, 999)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            # Give run() time to reach the gate and settle into _stay_disconnected.
            await asyncio.sleep(0.4)
            assert fake.polls == 0, "the listener polled WeChat despite the marker"
            assert fake.sent == [], "the listener sent to WeChat despite the marker"

            status = await _bridge_status(resolved.socket_path)
            assert status["ok"] is True
            assert status["logged_in"] is False

            # Cache a context token so the bridge passes its token check and the
            # send reaches the listener, where the connect gate must refuse it.
            listener._state.remember_context(HUMAN_USER_ID, "ctx-human")
            reply = await _bridge_send(
                resolved.socket_path, HUMAN_USER_ID, "reply from agent"
            )
            assert reply["ok"] is False
            assert "connect marker" in reply["error"]
            assert fake.sent == []
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())