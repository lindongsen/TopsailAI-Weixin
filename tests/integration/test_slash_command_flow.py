'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: End-to-end test of slash commands through the real listener flow.

The listener is the real one and the transport is the real one: a local HTTP
server speaks the iLink protocol, the listener long-polls it, and replies travel
back through the same server. Only the cluster CLI is replaced, by a stub script
that records its argv and replays canned output.

That combination is what makes these tests meaningful. A unit test can prove the
dispatcher returns text; only this test proves the operator actually receives it
over WeChat, that the agent never sees the command, and that a destructive
command runs no subprocess until the code comes back.
'''

import asyncio
import json
import os
import sys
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

LISTING = [
    {
        "endpoint_id": "ep1",
        "cluster_session_id": "sess-1",
        "provider_session_id": "prov-1",
        "provider_display_name": "worker",
        "provider_generation": "gen-7",
        "state": "running",
    }
]

APPLIED_RECEIPT = {
    "command_id": "cmd-9",
    "status": "applied",
    "effect_certainty": "applied",
}

REJECTED_RECEIPT = {
    "command_id": "cmd-9",
    "status": "rejected",
    "error_code": "target_not_found",
    "effect_certainty": "not_applied",
}


class FakeIlink:
    """Minimal iLink Bot server: getupdates, sendmessage, getconfig."""

    def __init__(self, texts) -> None:
        """Queue the inbound texts this server will hand to the listener.

        Args:
            texts (list[str]): One inbound message per text, in order.
        """
        self.sent = []
        self.polls = 0
        self._pending = [
            {
                "message_id": index + 1,
                "from_user_id": HUMAN_USER_ID,
                "to_user_id": BOT_USER_ID,
                "client_id": f"c{index}",
                "create_time_ms": 1700000000000 + index,
                "message_type": 1,
                "message_state": 2,
                "context_token": "ctx-human",
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            }
            for index, text in enumerate(texts)
        ]

    async def get_updates(self, request: web.Request) -> web.Response:
        self.polls += 1
        messages = self._pending
        self._pending = []
        return web.json_response(
            {"ret": 0, "get_updates_buf": f"cursor-{self.polls}", "msgs": messages}
        )

    def push(self, text: str) -> None:
        """Queue one more inbound message for the next poll.

        A confirmation is a second inbound message from the same operator, so
        the test must inject it as inbound. Sending it through the bridge socket
        would make it an outbound reply and the listener would never dispatch it.

        Args:
            text (str): The inbound message text.
        """
        self._pending.append(
            {
                "message_id": len(self.sent) + 1000,
                "from_user_id": HUMAN_USER_ID,
                "to_user_id": BOT_USER_ID,
                "client_id": "c-late",
                "create_time_ms": 1700000009000,
                "message_type": 1,
                "message_state": 2,
                "context_token": "ctx-human",
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            }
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


def _wait_for_text(fake: "FakeIlink", predicate, timeout_s: float = 5.0) -> str:
    """Wait until a sent text satisfies the predicate.

    Args:
        fake (FakeIlink): The fake server that recorded the sends.
        predicate (callable): Takes one text and returns a bool.
        timeout_s (float): Maximum seconds to wait.

    Returns:
        str: The first matching text, or an empty string on timeout.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for text in _all_sent_texts(fake):
            if predicate(text):
                return text
        time.sleep(0.02)
    return ""


def _write_stub_cli(path: str, calls_path: str, receipts: dict) -> None:
    """Write a stub cluster CLI that records argv and replays canned output.

    The stub appends one JSON line per invocation, so the test can prove exactly
    which subcommands ran and with which arguments.

    Args:
        path (str): Where to write the stub script.
        calls_path (str): File the stub appends its argv to.
        receipts (dict): Subcommand name to the JSON document to print.
    """
    script = f'''#!/usr/bin/env python3
import json
import sys

argv = sys.argv[1:]
with open({calls_path!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\\n")

receipts = {json.dumps(receipts)}
name = argv[0] if argv else ""
document = receipts.get(name)
if document is None:
    sys.stderr.write("unknown subcommand: " + name + "\\n")
    sys.exit(2)
print(json.dumps(document))
'''
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(script)
    os.chmod(path, 0o755)


def _read_calls(calls_path: str) -> list:
    """Return every argv the stub CLI recorded.

    Args:
        calls_path (str): File the stub appended to.

    Returns:
        list: One argv list per invocation, in order.
    """
    if not os.path.exists(calls_path):
        return []
    calls = []
    with open(calls_path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                calls.append(json.loads(line))
    return calls


class FakeCliAgent:
    """Stand-in for the public-CLI agent client.

    The listener only depends on the set_progress/deliver/stop seam, so this
    fake plays the TopsailAI side: it creates the session FIFO and writes the
    framed payload exactly as the real CLI would.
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
        self.delivered = []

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
        self.delivered.append(text)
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

    async def observe_status(self) -> tuple:
        """Report no recorded session, so `/status` stays bridge-local.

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


def _read_fifo(fifo_path: str, timeout_s: float = 5.0) -> bytes:
    """Read one framed payload from the session FIFO.

    Args:
        fifo_path (str): The FIFO to read.
        timeout_s (float): Maximum seconds to wait.

    Returns:
        bytes: Everything read, including the EOF marker when present.
    """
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


def _run_scenario(tmp_path, texts, receipts, check):
    """Drive one listener run against a fake server and a stub CLI.

    Args:
        tmp_path: The pytest temporary directory.
        texts (list[str]): Inbound messages, in order.
        receipts (dict): Subcommand name to the JSON document the stub prints.
        check (callable): Receives (fake, listener, calls_path) and asserts.
    """
    fake = FakeIlink(texts)
    fifo_path = str(tmp_path / "sess.999.session.pipe")
    os.mkfifo(fifo_path)
    calls_path = str(tmp_path / "cli-calls.jsonl")
    stub_path = str(tmp_path / "agent-cluster-cli")
    _write_stub_cli(stub_path, calls_path, receipts)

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
        cluster_cli_path=stub_path,
        cluster_timeout_s=5.0,
        cluster_confirm_ttl_s=120.0,
        watcher_enabled=False,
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

        supervisor = FakeCliAgent(fifo_path, 999)
        listener = Listener(resolved, log, supervisor)
        task = asyncio.create_task(listener.run())

        try:
            await check(fake, listener, calls_path, fifo_path)
        finally:
            listener.request_stop()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await runner.cleanup()

    asyncio.run(scenario())


def test_command_is_answered_locally_and_never_reaches_the_agent(tmp_path):
    """`/list` is answered over WeChat and the agent receives nothing."""

    async def check(fake, listener, calls_path, fifo_path):
        reply = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "worker" in text
        )
        assert reply, _all_sent_texts(fake)
        assert _read_calls(calls_path) == [["list", "--json"]]
        # The reply is rendered from the document, not forwarded as raw JSON.
        assert "1. worker  [running]" in reply
        assert "{" not in reply
        # The FIFO stays empty: the command never became an agent turn.
        assert await asyncio.to_thread(_read_fifo, fifo_path, 0.5) == b""
        assert listener._supervisor.delivered == []

    _run_scenario(tmp_path, ["/list"], {"list": LISTING}, check)


def test_ordinary_message_still_reaches_the_agent(tmp_path):
    """A plain message is delivered exactly as before the feature."""

    async def check(fake, listener, calls_path, fifo_path):
        payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
        assert payload == b"hello agent\nEOF\n"
        assert listener._supervisor.delivered == ["hello agent"]
        # No cluster subprocess runs for ordinary conversation.
        assert _read_calls(calls_path) == []

    _run_scenario(tmp_path, ["hello agent"], {}, check)


def test_exit_command_reaches_the_agent_verbatim(tmp_path):
    """`/exit` is passthrough: the agent receives the exact string over the
    pipe, and no cluster subprocess runs for it."""

    async def check(fake, listener, calls_path, fifo_path):
        payload = await asyncio.to_thread(_read_fifo, fifo_path, 5.0)
        assert payload == b"/exit\nEOF\n"
        assert listener._supervisor.delivered == ["/exit"]
        # The bridge never interprets the command: no cluster call, no reply.
        assert _read_calls(calls_path) == []

    _run_scenario(tmp_path, ["/exit"], {}, check)


def test_unknown_command_reports_an_error_and_delivers_nothing(tmp_path):
    """An unknown command is an error, never agent input."""

    async def check(fake, listener, calls_path, fifo_path):
        reply = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "Unknown command" in text
        )
        assert reply, _all_sent_texts(fake)
        assert "/help" in reply
        assert await asyncio.to_thread(_read_fifo, fifo_path, 0.5) == b""
        assert listener._supervisor.delivered == []
        assert _read_calls(calls_path) == []

    _run_scenario(tmp_path, ["/nonsense"], {}, check)


def test_stop_alone_runs_no_destructive_subprocess(tmp_path):
    """The first `/stop` message only mints a code; nothing is destroyed."""

    async def check(fake, listener, calls_path, fifo_path):
        reply = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "Nothing has run yet" in text
        )
        assert reply, _all_sent_texts(fake)
        assert "gen-7" in reply
        # Only the listing ran, so no destructive subcommand was executed.
        assert [call[0] for call in _read_calls(calls_path)] == ["list"]
        assert await asyncio.to_thread(_read_fifo, fifo_path, 0.5) == b""

    _run_scenario(tmp_path, ["/stop worker"], {"list": LISTING}, check)


def test_confirm_runs_exactly_one_destructive_subprocess(tmp_path):
    """The code runs the destructive command once, with the resolved target."""

    async def check(fake, listener, calls_path, fifo_path):
        confirmation = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "Nothing has run yet" in text
        )
        assert confirmation, _all_sent_texts(fake)
        code = confirmation.split("code: ")[1].split("\n")[0].strip()

        # The code comes back as a second inbound message from the operator.
        fake.push(f"/confirm {code}")

        receipt = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "/stop done" in text
        )
        assert receipt, _all_sent_texts(fake)

        calls = _read_calls(calls_path)
        assert [call[0] for call in calls] == ["list", "stop"]
        assert calls[1] == ["stop", "ep1", "sess-1", "gen-7", "--yes", "--json"]
        assert await asyncio.to_thread(_read_fifo, fifo_path, 0.5) == b""

    _run_scenario(
        tmp_path,
        ["/stop worker"],
        {"list": LISTING, "stop": APPLIED_RECEIPT},
        check,
    )


def test_rejected_receipt_is_reported_as_a_failure(tmp_path):
    """A zero exit with a rejected receipt must not read as success."""

    async def check(fake, listener, calls_path, fifo_path):
        confirmation = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "Nothing has run yet" in text
        )
        code = confirmation.split("code: ")[1].split("\n")[0].strip()

        fake.push(f"/confirm {code}")

        receipt = await asyncio.to_thread(
            _wait_for_text, fake, lambda text: "/stop NOT done" in text
        )
        assert receipt, _all_sent_texts(fake)
        assert "target_not_found" in receipt
        assert "/stop done" not in receipt

    _run_scenario(
        tmp_path,
        ["/stop worker"],
        {"list": LISTING, "stop": REJECTED_RECEIPT},
        check,
    )
