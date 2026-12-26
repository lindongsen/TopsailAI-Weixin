'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Serve the local bridge socket that the weixin tool module calls.

The tool module is stdlib-only and never talks to WeChat. It sends one JSON
line to this socket and reads one JSON line back. The listener owns the bot
token and the long-poll cursor, so the tool cannot corrupt either.

The socket is created with mode 0600 inside a 0700 directory: it can send
messages as the operator's WeChat bot, so another local user must not reach it.
'''

import asyncio
import hashlib
import json
import os
import socket
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any

from reply_cache import deliver_or_cache
from state import ListenerState

MAX_REQUEST_BYTES = 64 * 1024
MAX_TEXT_CHARS = 8000
MAX_MEDIA_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 64 * 1024 * 1024
MEDIA_KINDS = frozenset({"image", "video", "voice", "file"})
MEDIA_SUFFIXES = {
    "image": frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"}),
    "video": frozenset({".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}),
    "voice": frozenset(
        {".wav", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".amr"}
    ),
}

# One entry per agent that has delivered an answer. Bounded because an ai_team
# session can start an unbounded number of members, and an unbounded map would
# grow until the process is killed. Eviction only costs one duplicate check.
MAX_AGENT_DIGESTS = 200

# A mid-turn reply and the final answer both arrive as plain WeChat text, so
# without a marker the operator cannot tell an interim answer from the result.
# The marker follows the existing status convention: English, and a distinctive
# leading symbol. It is added after the length check, so the documented limit
# still measures the agent's own text.
REPLY_PREFIX = "💬 [Reply] "

SendText = Callable[[str, str], Awaitable[None]]
SendMedia = Callable[[str, str, str, bool], Awaitable[None]]

# Feeds one synthetic inbound message through the listener's own intake, so an
# injected message passes the same allowlist, command dispatch, short-message
# guard and queue as a message that arrived from WeChat. The listener supplies
# this callback; the bridge never reimplements those gates.
InjectInbound = Callable[[str, str, str], Awaitable[None]]

# Feeds one message into the running agent's injection queue through the
# standard `runtime btw` CLI path, without ever launching a process. The
# listener supplies this callback; the bridge never reimplements the target
# resolution or the launch decision. The optional second argument is the
# sender's session id, used by the CLI-agent layer to reject a self-to-self
# injection (sender == target) without relying on a manual exclude list.
InjectBtw = Callable[[str, "str | None"], Awaitable[bool]]


class BridgeServer:
    """Unix-socket server exposing send, recent and status to the tool."""

    def __init__(
        self,
        socket_path: str,
        state: ListenerState,
        send_text: SendText,
        send_media: SendMedia | None = None,
        outbound_media_dirs: tuple[str, ...] = (),
        media_max_bytes: int = MAX_MEDIA_BYTES,
        video_max_bytes: int = MAX_VIDEO_BYTES,
        inject_inbound: InjectInbound | None = None,
        inject_btw: InjectBtw | None = None,
        operator_user: str = "",
        exclude_session_ids: tuple[str, ...] = (),
    ) -> None:
        """Store the socket location, shared state and callbacks.

        Args:
            socket_path (str): Absolute path of the bridge socket.
            state (ListenerState): Shared listener state.
            send_text (SendText): Coroutine that sends text to one user.
            send_media (SendMedia | None): Coroutine that sends one validated
                local media file to a user.
            outbound_media_dirs (tuple[str, ...]): Resolved roots from which
                local media may be sent.
            media_max_bytes (int): Size cap for image, file, and voice.
            video_max_bytes (int): Separate bounded video size cap.
            inject_inbound (InjectInbound | None): Coroutine that feeds one
                synthetic inbound message through the listener's own intake.
                Optional so a test can build a server without a listener.
            inject_btw (InjectBtw | None): Coroutine that queues one message
                into the running agent's injection queue through the standard
                `runtime btw` CLI path, without ever launching a process.
                Optional so a test can build a server without a listener.
            operator_user (str): The single operator this bridge may address
                when no WeChat conversation is waiting. Empty disables the
                fallback, so a bridge with no configured operator keeps the
                original refuse-when-nothing-is-pending behaviour.
            exclude_session_ids (tuple[str, ...]): Session ids that must never
                receive an injected btw message. The bridge refuses such a
                request instead of delivering it, so a producer that loops
                back into its own session is stopped at the bridge instead of
                relying on the producer's own guard.
        """
        self._socket_path = socket_path
        self._state = state
        self._send_text = send_text
        self._send_media = send_media
        self._outbound_media_dirs = tuple(
            Path(directory).expanduser().resolve()
            for directory in outbound_media_dirs
        )
        self._media_max_bytes = media_max_bytes
        self._video_max_bytes = video_max_bytes
        self._inject_inbound = inject_inbound
        self._inject_btw = inject_btw
        self._operator_user = operator_user
        self._exclude_session_ids = frozenset(exclude_session_ids)
        self._server: asyncio.AbstractServer | None = None
        # Last delivered answer digest per agent, oldest first. It exists so one
        # agent cannot deliver the identical answer twice; it is not a rate
        # limit, and the human explicitly removed every window and count limit.
        self._last_agent_digest: dict[str, str] = {}

    async def start(self) -> None:
        """Bind the socket and start accepting connections.

        Raises:
            OSError: When the socket path cannot be bound.
        """
        directory = os.path.dirname(self._socket_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self._remove_stale_socket()

        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=self._socket_path,
        )
        os.chmod(self._socket_path, 0o600)

    def _remove_stale_socket(self) -> None:
        """Remove a leftover socket file, but never steal a live one.

        A socket file left behind by a crashed run is safe to remove. A socket
        that still answers belongs to a running listener: unlinking it would
        orphan that process, which keeps polling WeChat while its reply path
        silently dies. So a live socket is refused instead of replaced.

        Raises:
            OSError: When the path holds a live socket or a non-socket file.
        """
        try:
            mode = os.lstat(self._socket_path).st_mode
        except FileNotFoundError:
            return
        if not socket_is_socket(mode):
            raise OSError(
                f"{self._socket_path} exists and is not a socket; refusing to replace it"
            )
        if socket_is_live(self._socket_path):
            raise OSError(
                f"{self._socket_path} is served by a running listener; "
                "refusing to steal it"
            )
        os.unlink(self._socket_path)

    async def stop(self) -> None:
        """Stop accepting connections and remove the socket file."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        try:
            os.unlink(self._socket_path)
        except FileNotFoundError:
            pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Serve one request and close the connection.

        Args:
            reader (asyncio.StreamReader): Request stream.
            writer (asyncio.StreamWriter): Reply stream.
        """
        try:
            raw = await reader.readline()
        except ValueError:
            # The stream limit fired before a full line arrived, which means the
            # request is larger than the documented maximum. Report the same
            # error the size guard uses instead of leaking the reader's own
            # exception text.
            reply = {"ok": False, "error": "empty or oversized request"}
        else:
            try:
                reply = await self._dispatch(raw)
            except Exception as error:
                reply = {"ok": False, "error": f"{type(error).__name__}: {error}"}

        try:
            writer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            await writer.drain()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError):
                pass

    async def _dispatch(self, raw: bytes) -> dict[str, Any]:
        """Decode one request and route it to the matching action.

        Args:
            raw (bytes): One JSON request line.

        Returns:
            dict[str, Any]: The reply body.
        """
        if not raw or len(raw) > MAX_REQUEST_BYTES:
            return {"ok": False, "error": "empty or oversized request"}

        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            return {"ok": False, "error": f"invalid JSON request: {error}"}

        if not isinstance(request, dict):
            return {"ok": False, "error": "request must be a JSON object"}

        action = request.get("action")
        if action == "send":
            return await self._action_send(request)
        if action == "send_media":
            return await self._action_send_media(request)
        if action == "send_media_now":
            return await self._action_send_media_now(request)
        if action == "reply_pending":
            return await self._action_reply_pending(request)
        if action == "reply_agent":
            return await self._action_reply_agent(request)
        if action == "notify_pending":
            return await self._action_notify_pending(request)
        if action == "reply_now":
            return await self._action_reply_now(request)
        if action == "recent":
            return self._action_recent(request)
        if action == "inject_inbound":
            return await self._action_inject_inbound(request)
        if action == "inject_btw":
            return await self._action_inject_btw(request)
        if action == "status":
            return self._action_status()
        return {"ok": False, "error": f"unknown action: {action!r}"}

    async def _action_send(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send text to one user using the cached context token.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Success or a reason the send was refused.
        """
        user_id = request.get("to")
        text = request.get("text")

        if not isinstance(user_id, str) or not user_id.strip():
            return {"ok": False, "error": "parameter 'to' must be a non-empty string"}
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        user_id = user_id.strip()
        if not self._state.context_token_for(user_id):
            return {
                "ok": False,
                "error": (
                    f"no conversation with {user_id}; WeChat only allows a reply "
                    "after that user messages the bot"
                ),
            }

        try:
            await deliver_or_cache(self._state, self._send_text, user_id, text)
        except Exception as error:
            self._state.set_error(f"send failed: {type(error).__name__}: {error}")
            return {"ok": False, "error": f"send failed: {error}"}

        return {"ok": True}

    def _validate_media_path(self, media_path: str, kind: str) -> Path:
        """Resolve and authorize one outbound media source.

        Args:
            media_path (str): Absolute source path supplied by the tool.
            kind (str): One of image, video, voice, or file.

        Returns:
            Path: The resolved regular file.

        Raises:
            ValueError: When the source violates path, kind, or size policy.
        """
        path = Path(media_path).expanduser()
        if not path.is_absolute():
            raise ValueError("parameter 'media_path' must be an absolute path")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise ValueError("media file does not exist") from error
        if not resolved.is_file():
            raise ValueError("media path must name a regular file")
        if not self._outbound_media_dirs:
            raise ValueError("outbound media directories are not configured")
        if not any(
            resolved != root and resolved.is_relative_to(root)
            for root in self._outbound_media_dirs
        ):
            raise ValueError("media path is outside the approved directories")
        suffixes = MEDIA_SUFFIXES.get(kind)
        if suffixes is not None and resolved.suffix.lower() not in suffixes:
            allowed = ", ".join(sorted(suffixes))
            raise ValueError(f"{kind} media must use one of: {allowed}")
        try:
            size = resolved.stat().st_size
        except OSError as error:
            raise ValueError("media file could not be inspected") from error
        if size <= 0:
            raise ValueError("media file cannot be empty")
        limit = self._video_max_bytes if kind == "video" else self._media_max_bytes
        if size > limit:
            raise ValueError(f"{kind} media exceeds the {limit} byte cap")
        return resolved

    def _parse_media_request(
        self, request: dict[str, Any]
    ) -> tuple[tuple[str, str, bool] | None, dict[str, Any] | None]:
        """Validate the media parameters shared by both media actions.

        Both the recipient-bearing send and the recipient-less mid-turn send
        accept the same path, kind, and fallback arguments, so the rules live
        here once instead of being copied into each action.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            tuple: The validated (media_path, kind, fallback_as_file) triple and
                None, or None and the refusal reply when a parameter is invalid.
        """
        media_path = request.get("media_path")
        kind = request.get("kind")
        fallback_as_file = request.get("fallback_as_file", True)
        if not isinstance(media_path, str) or not media_path.strip():
            return None, {
                "ok": False,
                "error": "parameter 'media_path' must be a non-empty string",
            }
        if not isinstance(kind, str) or kind not in MEDIA_KINDS:
            return None, {
                "ok": False,
                "error": "parameter 'kind' must be image, video, voice, or file",
            }
        if not isinstance(fallback_as_file, bool):
            return None, {
                "ok": False,
                "error": "parameter 'fallback_as_file' must be a boolean",
            }
        if kind == "voice" and not fallback_as_file:
            return None, {
                "ok": False,
                "error": (
                    "native WeChat bot voice messages are not rendered; set "
                    "fallback_as_file=true to convert the audio to MP3 and send it as a file"
                ),
            }
        return (media_path.strip(), kind, fallback_as_file), None

    async def _action_send_media(self, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and send one image, video, voice message, or file."""
        user_id = request.get("to")
        if not isinstance(user_id, str) or not user_id.strip():
            return {"ok": False, "error": "parameter 'to' must be a non-empty string"}
        parsed, refusal = self._parse_media_request(request)
        if refusal is not None:
            return refusal
        media_path, kind, fallback_as_file = parsed
        user_id = user_id.strip()
        if not self._state.context_token_for(user_id):
            return {
                "ok": False,
                "error": (
                    f"no conversation with {user_id}; WeChat only allows a reply "
                    "after that user messages the bot"
                ),
            }
        if self._send_media is None:
            return {"ok": False, "error": "media sending is not configured"}
        try:
            path = self._validate_media_path(media_path, kind)
            await self._send_media(user_id, str(path), kind, fallback_as_file)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        except Exception as error:
            self._state.set_error(
                f"media send failed: {type(error).__name__}: {error}"
            )
            return {"ok": False, "error": f"media send failed: {error}"}
        return {"ok": True}

    async def _action_send_media_now(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send one media item to the waiting conversation, keeping the marker.

        The agent calls this through the media tool while a task is running. It
        carries no recipient: WeChat requires a per-conversation context token
        supplied by an inbound message, and the agent must not be able to
        message anyone else. The recipient is the conversation currently
        recorded as waiting, or the single configured operator when the turn
        was started from a channel that never reached WeChat, exactly as the
        mid-turn reply resolves it.

        The marker is peeked rather than consumed, so the final answer still
        has a recipient when the turn ends.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether the media was sent, and to whom.
        """
        parsed, refusal = self._parse_media_request(request)
        if refusal is not None:
            return refusal
        media_path, kind, fallback_as_file = parsed

        user_id = self._state.peek_pending_reply()
        if not user_id:
            # No WeChat conversation is waiting, so this turn was started from
            # another channel. The configured operator is the only recipient the
            # bridge may address without a marker; an empty value keeps the
            # refusal instead of guessing someone.
            user_id = self._operator_user
        if not user_id:
            return {"ok": True, "sent": False, "reason": "no pending weixin reply"}

        if not self._state.context_token_for(user_id):
            return {
                "ok": True,
                "sent": False,
                "reason": f"no context token for {user_id}",
            }

        if self._send_media is None:
            return {"ok": False, "error": "media sending is not configured"}
        try:
            path = self._validate_media_path(media_path, kind)
            await self._send_media(user_id, str(path), kind, fallback_as_file)
        except ValueError as error:
            return {"ok": False, "error": str(error)}
        except Exception as error:
            self._state.set_error(
                f"media send failed: {type(error).__name__}: {error}"
            )
            return {
                "ok": False,
                "error": f"media send failed: {error}",
                "to": user_id,
            }
        return {"ok": True, "sent": True, "to": user_id}

    async def _action_reply_pending(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send text to the conversation that is waiting for a reply.

        The reply hook runs after every final answer, so it must not guess a
        recipient. The listener records the conversation that just messaged the
        bot, and this action consumes that marker atomically. When nothing is
        pending the answer belongs to a turn that WeChat did not start, so it is
        deliberately not sent anywhere.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether a reply was sent, and to whom.
        """
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        user_id = self._state.take_pending_reply()
        if not user_id:
            return {"ok": True, "sent": False, "reason": "no pending weixin reply"}

        if not self._state.context_token_for(user_id):
            return {
                "ok": True,
                "sent": False,
                "reason": f"no context token for {user_id}",
            }

        try:
            await deliver_or_cache(self._state, self._send_text, user_id, text)
        except Exception as error:
            # The claim was taken before the send, so a failed send would drop
            # the answer: the next hook in the same turn finds no marker and
            # silently skips. In ai_team mode the Manager and every member share
            # one marker and one hook, so the first hook to finish claims it and
            # a transient platform failure there loses the answer for everyone.
            # Put the conversation back so the next hook can still deliver it.
            self._state.restore_pending_reply(user_id)
            self._state.set_error(f"reply failed: {type(error).__name__}: {error}")
            return {"ok": False, "error": f"reply failed: {error}", "to": user_id}

        return {"ok": True, "sent": True, "to": user_id}

    async def _action_reply_agent(self, request: dict[str, Any]) -> dict[str, Any]:
        """Deliver one agent's final answer without consuming the marker.

        Every agent in an ai_team session shares one pending-reply marker, and
        the consuming action lets the first agent to finish take the recipient
        away from every other agent. The manager has the longest turn, so it
        loses almost every time and its answer never reaches WeChat.

        This action therefore peeks the marker instead of consuming it: the
        recipient stays available for the next agent, so the manager and every
        member can each deliver their own answer. When no conversation is
        waiting the configured operator is addressed, which is the same
        recipient `reply_now` already falls back to, so a turn started from
        another channel still reaches the operator.

        The human explicitly removed every window and rate limit, so there is
        no time bound and no per-turn count. The only suppression is identical
        text from the same agent, which stops one agent from delivering the
        same answer twice and is not a rate limit.

        Args:
            request (dict[str, Any]): The decoded request. `text` is the answer
                and `agent_id` identifies the sender.

        Returns:
            dict[str, Any]: Whether the answer was sent, and to whom.
        """
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        agent_id = request.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id.strip():
            return {
                "ok": False,
                "error": "parameter 'agent_id' must be a non-empty string",
            }
        agent_id = agent_id.strip()

        user_id = self._state.peek_pending_reply() or self._operator_user
        if not user_id:
            return {"ok": True, "sent": False, "reason": "no pending weixin reply"}

        if not self._state.context_token_for(user_id):
            return {
                "ok": True,
                "sent": False,
                "reason": f"no context token for {user_id}",
            }

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if self._last_agent_digest.get(agent_id) == digest:
            return {
                "ok": True,
                "sent": False,
                "reason": f"duplicate answer from {agent_id}",
            }

        try:
            await deliver_or_cache(self._state, self._send_text, user_id, text)
        except Exception as error:
            # The marker was never consumed, so a failed send needs no restore:
            # the next agent, and a retry of this one, still find the recipient.
            self._state.set_error(f"reply failed: {type(error).__name__}: {error}")
            return {"ok": False, "error": f"reply failed: {error}", "to": user_id}

        self._remember_agent_digest(agent_id, digest)
        return {"ok": True, "sent": True, "to": user_id, "agent_id": agent_id}

    def _remember_agent_digest(self, agent_id: str, digest: str) -> None:
        """Record the last delivered answer digest for one agent.

        The map is bounded because an ai_team session can start an unbounded
        number of members over its lifetime, and an unbounded map would grow
        until the process is killed. Eviction only costs one duplicate check.

        Args:
            agent_id (str): The agent that just delivered.
            digest (str): Digest of the delivered text.
        """
        self._last_agent_digest.pop(agent_id, None)
        self._last_agent_digest[agent_id] = digest
        while len(self._last_agent_digest) > MAX_AGENT_DIGESTS:
            self._last_agent_digest.pop(next(iter(self._last_agent_digest)))

    async def _action_notify_pending(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send text to the waiting conversation without consuming the marker.

        The before-input hook fires when the agent is about to read a message,
        which is earlier than the final answer. It reports the prompt the agent
        is waiting for, so the operator can see in WeChat what the agent wants.
        The marker must survive this call: consuming it here would leave the
        answer hook with nothing to send to, and the answer would be lost.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether the notice was sent, and to whom.
        """
        return await self._send_to_pending(request, "notice")

    async def _action_reply_now(self, request: dict[str, Any]) -> dict[str, Any]:
        """Send text to the waiting conversation mid-turn, keeping the marker.

        The agent calls this through the weixin_chat-reply tool when the operator
        asks something while a task is still running. The reply has to reach the
        conversation immediately and the turn has to continue afterwards, so the
        marker is peeked rather than consumed: the final answer still needs a
        recipient, and consuming it here would drop that answer.

        This is the one action allowed to fall back to the configured operator
        when no conversation is waiting. The reason is that the operator can
        drive the agent from a channel that never reaches WeChat — the ai_team
        input path, a cluster delivery, a scheduler task — and in that case no
        inbound message exists, so no marker is ever set and the reply would be
        refused forever. The fallback is deliberately narrow:

        - it applies only here, never to the automatic hooks, because a hook
          runs on every turn and would message the operator about turns that
          have nothing to do with him;
        - it addresses the configured operator, never "whoever last messaged
          the bot", so it is a configured recipient rather than a guess;
        - it is disabled when no operator is configured, so an empty allowlist
          keeps the original refuse-when-nothing-is-pending behaviour.

        The reply is prefixed so the operator can tell an interim answer from the
        final result, which arrives unprefixed when the turn ends.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether the reply was sent, and to whom.
        """
        return await self._send_to_pending(
            request, "reply", REPLY_PREFIX, allow_operator_fallback=True
        )

    async def _send_to_pending(
        self,
        request: dict[str, Any],
        label: str,
        prefix: str = "",
        allow_operator_fallback: bool = False,
    ) -> dict[str, Any]:
        """Send text to the pending conversation without consuming the marker.

        Both the notice hook and the mid-turn reply tool address the same
        conversation and must both leave the marker intact, so they share one
        implementation and differ only in the name recorded on failure, in the
        optional prefix, and in whether the configured operator may be used when
        nothing is pending.

        The prefix is applied after the length check so the documented limit
        still measures the caller's own text, and so a prefixed message can
        never exceed the limit by the width of the prefix.

        Args:
            request (dict[str, Any]): The decoded request.
            label (str): Short name used in the recorded error, for example
                "notice" or "reply".
            prefix (str): Marker prepended to the delivered text, or empty.
            allow_operator_fallback (bool): Whether to address the configured
                operator when no conversation is waiting. Only the mid-turn
                reply sets this; the automatic hooks must not, because they run
                on every turn.

        Returns:
            dict[str, Any]: Whether the text was sent, and to whom.
        """
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        user_id = self._state.peek_pending_reply()
        if not user_id and allow_operator_fallback:
            # No WeChat conversation is waiting, so this turn was started from
            # another channel. The configured operator is the only recipient the
            # bridge may address without a marker; an empty value keeps the
            # original refusal instead of guessing someone.
            user_id = self._operator_user
        if not user_id:
            return {"ok": True, "sent": False, "reason": "no pending weixin reply"}

        if not self._state.context_token_for(user_id):
            return {
                "ok": True,
                "sent": False,
                "reason": f"no context token for {user_id}",
            }

        try:
            await deliver_or_cache(
                self._state, self._send_text, user_id, f"{prefix}{text}"
            )
        except Exception as error:
            self._state.set_error(f"{label} failed: {type(error).__name__}: {error}")
            return {"ok": False, "error": f"{label} failed: {error}", "to": user_id}

        return {"ok": True, "sent": True, "to": user_id}

    async def _action_inject_inbound(self, request: dict[str, Any]) -> dict[str, Any]:
        """Feed one synthetic message through the listener's inbound intake.

        This is the inbound counterpart of `send`: instead of pushing text out to
        WeChat, it pushes text in, so a local producer such as a scheduled task
        can reach the agent exactly the way the operator does. The message is
        handed to the listener's own intake rather than queued here, so it passes
        the same allowlist, command dispatch, short-message guard and queue-full
        check as a real message. Reimplementing those gates here would create a
        second, weaker path into the agent.

        The message is deliberately marked as injected in the log, so an operator
        reading the log can tell a synthetic message from one the human typed.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether the message was accepted, and by whom.
        """
        if self._inject_inbound is None:
            return {
                "ok": False,
                "error": "this listener was started without inbound injection",
            }

        user_id = request.get("user_id")
        text = request.get("text")
        kind = request.get("kind") or "text"

        if not isinstance(user_id, str) or not user_id.strip():
            return {"ok": False, "error": "parameter 'user_id' must be a non-empty string"}
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if not isinstance(kind, str) or not kind.strip():
            return {"ok": False, "error": "parameter 'kind' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        user_id = user_id.strip()
        kind = kind.strip()

        try:
            await self._inject_inbound(user_id, text, kind)
        except Exception as error:
            self._state.set_error(
                f"inbound injection failed: {type(error).__name__}: {error}"
            )
            return {"ok": False, "error": f"inbound injection failed: {error}"}

        return {"ok": True, "injected": True, "user_id": user_id}

    async def _action_inject_btw(self, request: dict[str, Any]) -> dict[str, Any]:
        """Queue one message into the running agent's injection queue.

        This is the non-launching counterpart of `inject_inbound`. The inbound
        action feeds the listener's intake, which starts an agent when none is
        running, because an inbound message must reach the operator's agent even
        after it has exited. A side injection has the opposite contract: its
        whole purpose is to feed a process that already exists, so this action
        refuses when no live process is recorded instead of starting one.

        The request may carry a `session_id` field identifying the producer's
        own session. When it matches an excluded session id, the bridge refuses
        the injection instead of delivering it, so a producer that loops back
        into its own session is stopped at the bridge instead of relying on the
        producer's own guard. A request without `session_id` is never filtered
        by this rule, keeping the action backward compatible.

        The message is handed to the listener's callback rather than queued
        here, so the target resolution, the launch decision and the `runtime
        btw` invocation stay in the CLI-agent layer that owns them. The bridge
        only validates the request and reports the outcome.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: Whether the message was queued.
        """
        if self._inject_btw is None:
            return {
                "ok": False,
                "error": "this listener was started without btw injection",
            }

        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            return {"ok": False, "error": "parameter 'text' must be a non-empty string"}
        if len(text) > MAX_TEXT_CHARS:
            return {
                "ok": False,
                "error": f"text is longer than {MAX_TEXT_CHARS} characters",
            }

        session_id = request.get("session_id")
        if (
            isinstance(session_id, str)
            and session_id
            and session_id in self._exclude_session_ids
        ):
            return {
                "ok": False,
                "error": f"session {session_id} is excluded from btw injection",
            }

        # Pass the sender's session_id to the CLI-agent layer so it can
        # compare sender vs target and reject a self-to-self injection
        # automatically, without relying on the manual exclude list above.
        sender_session_id = session_id if isinstance(session_id, str) and session_id else None

        try:
            queued = await self._inject_btw(text, sender_session_id)
        except Exception as error:
            self._state.set_error(
                f"btw injection failed: {type(error).__name__}: {error}"
            )
            return {"ok": False, "error": f"btw injection failed: {error}"}

        if not queued:
            return {
                "ok": True,
                "injected": False,
                "reason": "no live agent process to inject into",
            }
        return {"ok": True, "injected": True}

    def _action_recent(self, request: dict[str, Any]) -> dict[str, Any]:
        """Return the newest messages.

        The read is inbound-only by default. `include_outbound` merges the
        messages the bridge sent to WeChat into the same time-ordered list and
        labels every message with its direction, which is what the web channel
        asks for so the page mirrors the whole conversation.

        Args:
            request (dict[str, Any]): The decoded request.

        Returns:
            dict[str, Any]: The selected messages.
        """
        limit = request.get("limit", 10)
        if isinstance(limit, bool) or not isinstance(limit, int):
            return {"ok": False, "error": "parameter 'limit' must be an integer"}
        if limit < 1 or limit > 50:
            return {"ok": False, "error": "parameter 'limit' must be between 1 and 50"}
        include_outbound = request.get("include_outbound", False)
        if not isinstance(include_outbound, bool):
            return {
                "ok": False,
                "error": "parameter 'include_outbound' must be a boolean",
            }

        return {
            "ok": True,
            "messages": self._state.recent(limit, include_outbound),
        }

    def _action_status(self) -> dict[str, Any]:
        """Return the current login state.

        Returns:
            dict[str, Any]: Login state, account id, last error, and whether a
                pending reply marker exists.
        """
        return {"ok": True, **self._state.snapshot()}


def socket_is_socket(mode: int) -> bool:
    """Report whether a stat mode describes a Unix socket.

    Args:
        mode (int): The st_mode value from lstat.

    Returns:
        bool: True when the path is a socket.
    """
    import stat

    return stat.S_ISSOCK(mode)


def socket_is_live(path: str, timeout_s: float = 0.5) -> bool:
    """Report whether a Unix socket still has a process accepting on it.

    A socket file survives a crash, so its presence proves nothing. Connecting
    is the only reliable test: a live listener accepts, a dead one refuses.

    Args:
        path (str): Absolute path of the socket.
        timeout_s (float): Connect timeout in seconds.

    Returns:
        bool: True when a process accepted the connection.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(timeout_s)
    try:
        probe.connect(path)
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except OSError:
        # A timeout or an unexpected error means the socket did not answer, so
        # it is treated as stale rather than blocking startup forever.
        return False
    finally:
        probe.close()
