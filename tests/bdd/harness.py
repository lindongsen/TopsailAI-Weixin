'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Drive the real listener against a fake iLink server with a mocked agent.

The BDD suite asserts user-visible behaviour, so it must exercise the real
listener, the real adapter, the real bridge socket and the real cluster
subprocess boundary. The one thing it must NOT do is launch a TopsailAI agent:
the agent is a separate product with its own lifecycle, and a scenario that
started one would be slow, flaky and dependent on a live model.

The agent is therefore injected as a fake supervisor. `Listener` already accepts
any object exposing `set_progress`, `deliver`, `stop` and `observe_status`, so
the substitution needs no production change and no test-only branch.

Everything else is real:

- a loopback HTTP server speaks the iLink protocol, so the adapter's request
  shape, cursor handling and error classification are exercised;
- the bridge socket is a real Unix socket, so the tool and hook contract is
  exercised;
- the cluster CLI is a real subprocess, so argv construction and the
  `shell=False` property are exercised rather than mocked away.
'''

import asyncio
import base64
import json
import os
import sys
import time

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for _relative in ("plugin_weixin", "listener", "hooks", "web"):
    _absolute = os.path.join(PROJECT_DIR, _relative)
    if _absolute not in sys.path:
        sys.path.insert(0, _absolute)

from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import config as listener_config
from rotating_log import RotatingLog
from weixin_listener import Listener

TOKEN = "bdd-bot-token"
ACCOUNT_ID = "bdd-bot@example.bot"
BOT_USER_ID = "bdd-bot-user@im.wechat"
HUMAN = "human@im.wechat"
STRANGER = "stranger@im.wechat"
CONTEXT_TOKEN = "ctx-human"

# A PNG header is enough for the store to name the file .png, and it proves the
# bytes that reached the agent are the decrypted plaintext rather than ciphertext.
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"bdd-image-body" * 8

CLUSTER_SCRIPT = '''#!/usr/bin/env python3
"""Canned Agent Cluster CLI used by the BDD suite."""

import json
import os
import sys
import time

base = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(base, "cluster-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\\n")

try:
    with open(os.path.join(base, "cluster-responses.json"), "r", encoding="utf-8") as handle:
        table = json.load(handle)
except OSError:
    table = {}

key = argv[0] if argv else ""
entry = table.get(key, {"code": 1, "out": "", "err": "no canned response for " + key})
delay = float(entry.get("sleep", 0.0))
if delay > 0:
    time.sleep(delay)
sys.stdout.write(entry.get("out", ""))
sys.stderr.write(entry.get("err", ""))
sys.exit(int(entry.get("code", 0)))
'''


def encrypt_media(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt media the way the iLink CDN does.

    Args:
        plaintext (bytes): The media bytes.
        key (bytes): The 16-byte AES key.

    Returns:
        bytes: AES-128-ECB ciphertext with PKCS7 padding.
    """
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def media_descriptor(key: bytes, reference: str = "bdd-media-ref") -> dict:
    """Build one CDNMedia descriptor for an inbound image or file.

    Args:
        key (bytes): The 16-byte AES key.
        reference (str): The encrypted query parameter.

    Returns:
        dict: The descriptor the adapter expects.
    """
    return {
        "encrypt_query_param": reference,
        "aes_key": base64.b64encode(key).decode("ascii"),
    }


def text_message(
    text: str,
    user: str = HUMAN,
    message_id: int = 1,
    message_type: int = 1,
    context_token: str = CONTEXT_TOKEN,
) -> dict:
    """Build one raw inbound text message.

    Args:
        text (str): The message text.
        user (str): The sender's WeChat user id.
        message_id (int): The message id.
        message_type (int): 1 for a user message, 2 for a bot echo.
        context_token (str): The reply token.

    Returns:
        dict: One entry of the getupdates msgs list.
    """
    return {
        "message_id": message_id,
        "from_user_id": user,
        "to_user_id": BOT_USER_ID,
        "client_id": f"client-{message_id}",
        "create_time_ms": 1700000000000 + message_id,
        "message_type": message_type,
        "message_state": 2,
        "context_token": context_token,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def message_with_items(
    items: list,
    user: str = HUMAN,
    message_id: int = 1,
    message_type: int = 1,
    context_token: str = CONTEXT_TOKEN,
) -> dict:
    """Build one raw inbound message from an explicit item list.

    Args:
        items (list): The raw item list.
        user (str): The sender's WeChat user id.
        message_id (int): The message id.
        message_type (int): 1 for a user message, 2 for a bot echo.
        context_token (str): The reply token.

    Returns:
        dict: One entry of the getupdates msgs list.
    """
    return {
        "message_id": message_id,
        "from_user_id": user,
        "to_user_id": BOT_USER_ID,
        "client_id": f"client-{message_id}",
        "create_time_ms": 1700000000000 + message_id,
        "message_type": message_type,
        "message_state": 2,
        "context_token": context_token,
        "item_list": items,
    }


def bare_pointer_quote(msg_id: str, comment: str = "can you see what I quoted?") -> dict:
    """Build the exact quote shape a real bot-authored quote carries.

    Args:
        msg_id (str): The quoted message id.
        comment (str): The operator's own comment.

    Returns:
        dict: One text item carrying a bare-pointer ref_msg.
    """
    return {
        "type": 1,
        "text_item": {"text": comment},
        "ref_msg": {
            "message_item": {
                "at_bot_username_list": [],
                "button_item_list": [],
                "create_time_ms": 1795655601000,
                "is_completed": True,
                "msg_id": msg_id,
                "type": 0,
                "update_time_ms": 1795655601000,
            }
        },
    }


class FakeIlink:
    """Minimal iLink Bot server: getupdates, sendmessage, getconfig, CDN."""

    def __init__(self) -> None:
        """Create an empty inbox and an empty send log."""
        self.sent = []
        # Only the sends the server accepted. `sent` records every attempt,
        # including the ones answered with a configured failure, so a scenario
        # that proves a retry delivered a cached reply must read this list.
        self.delivered = []
        self.polls = 0
        self.inbox = []
        self.media_payload = b""
        self.media_status = 200
        # A video scenario needs a different payload for the video and for its
        # thumbnail, so a payload can be selected by the encrypted reference.
        self.media_payloads = {}
        self.media_statuses = {}
        self.send_error = None

    async def get_updates(self, request: web.Request) -> web.Response:
        """Return every queued message once, then an empty batch."""
        self.polls += 1
        messages = self.inbox
        self.inbox = []
        return web.json_response(
            {"ret": 0, "get_updates_buf": f"cursor-{self.polls}", "msgs": messages}
        )

    async def send_message(self, request: web.Request) -> web.Response:
        """Record one outbound message, or return a configured failure."""
        body = await request.json()
        self.sent.append(body)
        if self.send_error is not None:
            return web.json_response(self.send_error)
        self.delivered.append(body)
        return web.json_response({"ret": 0})

    async def get_config(self, request: web.Request) -> web.Response:
        """Return a typing ticket."""
        return web.json_response({"ret": 0, "typing_ticket": "bdd-ticket"})

    async def send_typing(self, request: web.Request) -> web.Response:
        """Accept a typing indicator."""
        return web.json_response({"ret": 0})

    async def download(self, request: web.Request) -> web.Response:
        """Serve the encrypted media bytes for the requested reference.

        A per-reference payload lets one scenario serve a video and its
        thumbnail at the same time, so the fallback path can be proven.
        """
        reference = request.query.get("encrypted_query_param", "")
        payload = self.media_payloads.get(reference, self.media_payload)
        status = self.media_statuses.get(reference, self.media_status)
        return web.Response(body=payload, status=status)


class FakeAgent:
    """Stand-in for the TopsailAI agent client.

    The listener only depends on `set_progress`, `deliver`, `stop` and
    `observe_status`, so this fake plays the agent side without launching
    TopsailAI, without a FIFO and without a model.
    """

    def __init__(self) -> None:
        """Create an agent that has received nothing and stopped nothing."""
        self.delivered = []
        self.stopped = False
        self.progress = None
        self.deliver_result = True
        self.status_items = []
        self.status_session = ""
        self.status_detail = ""
        self.status_document = None
        self.status_document_error = ""
        # When set, deliver() waits on this event before returning, so a
        # scenario can hold one message in flight and observe the queue.
        self.gate = None
        self.entered = 0
        # The watcher's delivery path reads the bridge's own session id and
        # injects through the non-launching `deliver_btw` seam, so the fake
        # carries both. The id stays empty unless a scenario sets it, which is
        # the honest answer for a bridge that has launched nothing.
        self.session_id = ""
        self.btw_delivered = []

    @property
    def latest_session_id(self) -> str:
        """Return the session id this bridge recorded, or an empty string."""
        return self.session_id

    async def deliver_btw(self, text: str, sender_session_id: str | None = None) -> bool:
        """Record one side injection and report the configured outcome."""
        self.btw_delivered.append(text)
        return self.deliver_result

    def set_progress(self, progress) -> None:
        """Attach the listener's stage reporter."""
        self.progress = progress

    async def deliver(self, text: str) -> bool:
        """Record one delivered message and report the configured outcome."""
        self.entered += 1
        gate = self.gate
        if gate is not None:
            await gate.wait()
        self.delivered.append(text)
        # The real client reports the delivered stage after writing the
        # payload, so the fake does the same and the receipt path is exercised.
        if self.progress is not None:
            self.progress("delivered", str(len(text)))
        return self.deliver_result

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped = True

    async def observe_status(self) -> tuple:
        """Return the configured public-listing observation."""
        return (self.status_items, self.status_session, self.status_detail)

    async def observe_session_detail(self, session_id: str) -> tuple:
        """Return the configured stopped-session document.

        The listener asks for this only after the listing proved absence, so a
        scenario that never configures it exercises the absent path with no
        counters, which is the honest answer when the source reports nothing.
        """
        return (self.status_document, self.status_document_error)


class Harness:
    """One running listener with a fake iLink server and a mocked agent."""

    def __init__(self, tmp_path) -> None:
        """Prepare the state directory, the loop and the canned cluster CLI.

        Args:
            tmp_path (pathlib.Path): Per-scenario temporary directory.
        """
        self.tmp = tmp_path
        self.loop = asyncio.new_event_loop()
        self.fake = FakeIlink()
        self.agent = FakeAgent()
        self.listener = None
        self.task = None
        self.runner = None
        self.config = None
        self.log = None
        self.last_reply = None
        self._closed = False
        self._cluster_script = tmp_path / "cluster-cli"
        self._cluster_script.write_text(CLUSTER_SCRIPT, encoding="utf-8")
        self._cluster_script.chmod(0o755)
        self._cluster_responses = {}

    def run(self, coro):
        """Run one coroutine to completion on the scenario loop.

        Args:
            coro: The coroutine to run.

        Returns:
            The coroutine's result.
        """
        return self.loop.run_until_complete(coro)

    def hold_delivery(self) -> None:
        """Block the mocked agent inside deliver() until released."""
        self.agent.gate = asyncio.Event()

    def release_delivery(self) -> None:
        """Let a held deliver() call finish."""
        gate = self.agent.gate
        if gate is not None:
            gate.set()

    def start(
        self,
        allowed=(),
        progress_enabled: bool = True,
        queue_max: int = 100,
        media_max_age_s: float = 3600.0,
        cluster_timeout_s: float = 5.0,
        cluster_binary: str | None = None,
        confirm_ttl_s: float = 120.0,
        media_max_bytes: int = 20 * 1024 * 1024,
        video_max_bytes: int = 64 * 1024 * 1024,
        failover_env_path: str | None = None,
        receipt_window_s: float = 300.0,
        watcher_enabled: bool = False,
        watcher_interval_s: float = 2.0,
        watcher_recheck_delay_s: float = 0.0,
    ) -> None:
        """Start the fake server, write credentials and run the listener.

        Args:
            allowed (tuple): Allowlisted WeChat user ids; empty means everyone.
            progress_enabled (bool): Whether status reports are sent.
            queue_max (int): Maximum queued inbound messages.
            media_max_age_s (float): Age after which stored media is pruned.
            cluster_timeout_s (float): Seconds before a cluster call is killed.
            cluster_binary (str | None): Override the cluster CLI path, used to
                exercise the missing-binary path.
            confirm_ttl_s (float): Lifetime of a destructive confirmation code.
            media_max_bytes (int): Size cap for images, files and voice.
            video_max_bytes (int): Size cap for video.
            failover_env_path (str | None): Override the failover env file the
                `/who` command reads the role from.
            receipt_window_s (float): Seconds during which the two per-message
                receipts are sent at most once per conversation.
            watcher_enabled (bool): Whether the resident cluster state watcher
                polls. Off by default, because a scenario that is not about the
                watcher must not have its cluster CLI called behind its back.
            watcher_interval_s (float): Seconds between watcher polls.
            watcher_recheck_delay_s (float): Seconds the watcher waits before
                confirming a `waiting_input` transition. Zero delivers without a
                re-read, which is the default so no scenario waits 30 seconds.
        """
        self.run(
            self._start(
                allowed,
                progress_enabled,
                queue_max,
                media_max_age_s,
                cluster_timeout_s,
                cluster_binary,
                confirm_ttl_s,
                media_max_bytes,
                video_max_bytes,
                failover_env_path,
                receipt_window_s,
                watcher_enabled,
                watcher_interval_s,
                watcher_recheck_delay_s,
            )
        )

    async def _start(
        self,
        allowed,
        progress_enabled: bool,
        queue_max: int,
        media_max_age_s: float,
        cluster_timeout_s: float,
        cluster_binary: str | None,
        confirm_ttl_s: float,
        media_max_bytes: int,
        video_max_bytes: int,
        failover_env_path: str | None,
        receipt_window_s: float,
        watcher_enabled: bool,
        watcher_interval_s: float,
        watcher_recheck_delay_s: float,
    ) -> None:
        """Perform the asynchronous part of startup."""
        self.runner = web.AppRunner(self._build_app())
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        self._write_credentials(base_url)

        self.config = listener_config.ListenerConfig(
            state_dir=str(self.tmp),
            socket_path=str(self.tmp / "bridge.sock"),
            token_path=str(self.tmp / "credentials.json"),
            pipe_wait_s=3.0,
            log_path=str(self.tmp / "listener.log"),
            log_max_bytes=1024 * 1024,
            log_backups=2,
            allowed_users=tuple(allowed),
            base_url=base_url,
            media_dir=str(self.tmp / "media"),
            media_max_age_s=media_max_age_s,
            media_max_bytes=media_max_bytes,
            video_max_bytes=video_max_bytes,
            message_index_path=str(self.tmp / "messages.json"),
            session_history_path=str(self.tmp / "sessions.json"),
            cdn_base_url=base_url,
            cluster_cli_path=str(cluster_binary or self._cluster_script),
            cluster_timeout_s=cluster_timeout_s,
            cluster_confirm_ttl_s=confirm_ttl_s,
            watcher_enabled=watcher_enabled,
            watcher_interval_s=watcher_interval_s,
            watcher_recheck_delay_s=watcher_recheck_delay_s,
            failover_env_path=failover_env_path or str(self.tmp / "failover.env"),
            progress_enabled=progress_enabled,
            receipt_window_s=receipt_window_s,
            queue_max=queue_max,
        )
        self.log = RotatingLog(
            self.config.log_path,
            self.config.log_max_bytes,
            self.config.log_backups,
        )
        self.listener = Listener(self.config, self.log, self.agent)
        self.task = asyncio.create_task(self.listener.run())
        await self._await_login()

    def _build_app(self) -> web.Application:
        """Build the fake iLink application."""
        app = web.Application()
        app.router.add_post("/ilink/bot/getupdates", self.fake.get_updates)
        app.router.add_post("/ilink/bot/sendmessage", self.fake.send_message)
        app.router.add_post("/ilink/bot/getconfig", self.fake.get_config)
        app.router.add_post("/ilink/bot/sendtyping", self.fake.send_typing)
        app.router.add_get("/download", self.fake.download)
        return app

    def _write_credentials(self, base_url: str) -> None:
        """Write the stored bot token the adapter loads at login."""
        path = self.tmp / "credentials.json"
        payload = {
            "token": TOKEN,
            "baseUrl": base_url,
            "accountId": ACCOUNT_ID,
            "userId": BOT_USER_ID,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)

    async def _await_login(self, timeout_s: float = 5.0) -> None:
        """Wait until the listener reports a successful login."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.listener._state.snapshot()["logged_in"]:
                return
            await asyncio.sleep(0.02)
        raise AssertionError(
            "the listener never logged in; log follows:\n" + self.log_text()
        )

    def wait_until(self, predicate, description: str, timeout_s: float = 5.0) -> None:
        """Poll a predicate on the scenario loop until it holds.

        Args:
            predicate (callable): Returns True when the condition is met.
            description (str): What was being awaited, used in the failure.
            timeout_s (float): Maximum seconds to wait.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return
            self.run(asyncio.sleep(0.02))
        raise AssertionError(f"timed out waiting for {description}")

    def send_raw(self, raw: dict) -> None:
        """Queue one raw message for the next poll.

        Args:
            raw (dict): One entry of the getupdates msgs list.
        """
        self.fake.inbox.append(raw)

    def bridge(self, payload: dict) -> dict:
        """Send one request to the real bridge socket and return its reply.

        Args:
            payload (dict): The request body, including an "action" key.

        Returns:
            dict: The decoded reply.
        """
        self.last_reply = self.run(self._bridge(payload))
        return self.last_reply

    async def _bridge(self, payload: dict) -> dict:
        """Perform one bridge socket round trip."""
        reader, writer = await asyncio.open_unix_connection(self.config.socket_path)
        try:
            writer.write(json.dumps(payload).encode("utf-8") + b"\n")
            await writer.drain()
            raw = await reader.readline()
        finally:
            writer.close()
            await writer.wait_closed()
        return json.loads(raw.decode("utf-8"))

    def bridge_raw(self, raw: bytes) -> dict:
        """Send raw bytes to the bridge socket and return its reply.

        Used to exercise framing failures that a JSON payload cannot express.

        Args:
            raw (bytes): The exact bytes to write, without a trailing newline.

        Returns:
            dict: The decoded reply.
        """
        self.last_reply = self.run(self._bridge_raw(raw))
        return self.last_reply

    async def _bridge_raw(self, raw: bytes) -> dict:
        """Perform one bridge round trip with caller-supplied bytes."""
        reader, writer = await asyncio.open_unix_connection(self.config.socket_path)
        try:
            writer.write(raw + b"\n")
            await writer.drain()
            line = await reader.readline()
        finally:
            writer.close()
            await writer.wait_closed()
        return json.loads(line.decode("utf-8"))

    def sent_texts(self) -> list:
        """Return every text the fake server received, in send order.

        Returns:
            list: The text of each sent message.
        """
        return self._texts_of(self.fake.sent)

    def delivered_texts(self) -> list:
        """Return the texts the fake server accepted, in send order.

        `sent_texts` includes attempts the server answered with a configured
        failure, so a scenario that proves a retry delivered a cached reply
        must read this list instead.

        Returns:
            list: The text of each accepted message.
        """
        return self._texts_of(self.fake.delivered)

    @staticmethod
    def _texts_of(bodies: list) -> list:
        """Extract the text of each outbound message body, in order.

        Args:
            bodies (list): Raw sendmessage request bodies.

        Returns:
            list: The text of each message that carried a text item.
        """
        texts = []
        for body in bodies:
            for item in (body.get("msg") or {}).get("item_list") or []:
                text = (item.get("text_item") or {}).get("text")
                if isinstance(text, str):
                    texts.append(text)
                    break
        return texts

    def log_text(self) -> str:
        """Return the listener log content.

        Returns:
            str: The log file content, or an empty string when absent.
        """
        try:
            return (self.tmp / "listener.log").read_text(encoding="utf-8")
        except OSError:
            return ""

    def set_cluster_response(
        self,
        subcommand: str,
        code: int = 0,
        out: str = "",
        err: str = "",
        sleep: float = 0.0,
    ) -> None:
        """Configure the canned answer for one cluster subcommand.

        Args:
            subcommand (str): The first argv element, for example "list".
            code (int): The exit code.
            out (str): Standard output.
            err (str): Standard error.
            sleep (float): Seconds the canned CLI waits before answering, used
                to exercise the timeout path deterministically.
        """
        self._cluster_responses[subcommand] = {
            "code": code,
            "out": out,
            "err": err,
            "sleep": sleep,
        }
        (self.tmp / "cluster-responses.json").write_text(
            json.dumps(self._cluster_responses), encoding="utf-8"
        )

    def cluster_calls(self) -> list:
        """Return every cluster invocation's argv, in call order.

        Returns:
            list: One argv list per invocation.
        """
        path = self.tmp / "cluster-calls.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return [json.loads(line) for line in lines if line.strip()]

    def stop_listener(self, stop_agent: bool = False) -> None:
        """Ask the listener to finish and wait for it to exit.

        Args:
            stop_agent (bool): Whether this exit is an explicit stop.
        """
        self.listener.request_stop(stop_agent)
        try:
            self.run(self.task)
        except asyncio.CancelledError:
            pass
        self.task = None

    def close(self) -> None:
        """Cancel the listener, clean up the server and close the loop."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.listener is not None:
                self.listener.request_stop(False)
            if self.task is not None:
                self.task.cancel()
                try:
                    self.loop.run_until_complete(self.task)
                except (asyncio.CancelledError, Exception):
                    pass
                self.task = None
            if self.runner is not None:
                self.loop.run_until_complete(self.runner.cleanup())
                self.runner = None
        finally:
            self.loop.close()
