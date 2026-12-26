'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Run the weixin listener: long-poll WeChat and feed a TopsailAI session.

This process is the single owner of the bot token and of the getupdates cursor.
The weixin tool module talks to it over a local Unix socket, so the tool never
holds the token and two processes never compete for the same cursor.

Inbound flow:
    WeChat -> getupdates long poll -> allowlist filter -> session FIFO -> agent

Outbound flow:
    agent -> weixin_tool-send tool -> bridge socket -> sendmessage -> WeChat

A tool is a capability the model chooses to call; it cannot wake the agent when
a message arrives. That is why inbound delivery is this separate process.

Session expiry (-14) cannot be repaired without a human scanning a QR code, so
it is surfaced as an operator action instead of an infinite retry loop.
'''

import argparse
import asyncio
import os
import signal
import sys
import time
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ac_command import AcCommandService
from agent_status import build_status_report
from agent_status_render import render_status
from bridge_server import BridgeServer
from cluster_state_watcher import ClusterStateWatcher
from command_dispatch import CommandDispatcher
from command_errors import CommandError, parse_json_document
from confirmations import ConfirmationStore
from config import ListenerConfig, load_config
from context_store import ContextStore
from host_identity import host_facts, render_who
from host_load import collect_load, render_load
from inbound_validation import (
    REASON_BLOCKED_TEXT,
    is_single_special_character,
    rejection_reason,
    reply_for_reason,
)
from instance_lock import InstanceLock
from message_index import MessageIndex
from progress import ProgressReporter, format_stage
from reply_cache import ReplyCache, deliver_or_cache, flush_pending_replies
from rotating_log import RotatingLog
from session_history import SessionHistory
from slash_commands import run_cluster_command
from state import ListenerState, RecentMessage
from state_hooks import StateHookRunner
from topsailai_cli_agent import CliAgentConfig, TopsailAICliAgent
from weixin_adapter import InboundMessage, SessionExpired, WeixinAdapter
from weixin_media import MediaStore

RETRY_MIN_S = 1.0
RETRY_MAX_S = 30.0
QUEUE_RETRY_S = 2.0
# Filesystem mtime granularity can be a whole second, so a marker written just
# after this process started may appear slightly older than it. A marker is only
# treated as belonging to an earlier run when it predates this one by more than
# this tolerance, which keeps a legitimate stop from being discarded.
STOP_MARKER_TOLERANCE_S = 2.0


def _now_ms() -> int:
    """Return the current wall-clock time in epoch milliseconds.

    Returns:
        int: Milliseconds since the Unix epoch.
    """
    return int(time.time() * 1000)


def _format_ms(value: int) -> str:
    """Render an epoch-millisecond timestamp for a chat reply.

    Args:
        value (int): Milliseconds since the Unix epoch.

    Returns:
        str: Local time in `YYYY-MM-DDTHH:MM:SS` form.
    """
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value / 1000))



class Listener:
    """Owns the WeChat connection, the bridge socket and inbound delivery."""

    def __init__(
        self,
        config: ListenerConfig,
        log: RotatingLog,
        supervisor: TopsailAICliAgent | None = None,
    ) -> None:
        """Store configuration and create the shared state.

        Args:
            config (ListenerConfig): Resolved listener configuration.
            log (RotatingLog): Bounded log sink.
            supervisor (TopsailAICliAgent, optional): Injected agent client.
                Any object exposing set_progress, deliver and stop is accepted,
                so tests can substitute a fake without touching the CLI.
        """
        self._config = config
        self._log = log
        # The token store is built before the state so the state can mirror
        # every write into it. It is created here rather than at login because
        # the file is read once, at construction, and a restart must restore
        # the tokens before the first reply is attempted.
        self._context_store = ContextStore(
            path=config.context_tokens_path,
            log=log.write,
            max_entries=config.context_tokens_max,
            enabled=config.context_tokens_enabled,
        )
        self._state = ListenerState(
            _token_store=self._context_store,
            _reply_cache=ReplyCache(
                max_entries=config.failed_reply_max,
                dedupe_window_s=config.reply_dedupe_window_s,
            ),
        )
        self._state.restore_context(self._context_store.tokens())
        self._adapter = WeixinAdapter(
            token_path=config.token_path,
            base_url=config.base_url or None,
            media_store=MediaStore(
                directory=config.media_dir,
                cdn_base_url=config.cdn_base_url,
                max_age_s=config.media_max_age_s,
                timeout_s=config.media_timeout_s,
                log=log.write,
                max_bytes=config.media_max_bytes,
                video_max_bytes=config.video_max_bytes,
            ),
            cdn_base_url=config.cdn_base_url,
            media_timeout_s=config.media_timeout_s,
            message_index=MessageIndex(
                path=config.message_index_path,
                log=log.write,
                max_entries=config.message_index_max,
            ),
            log=log.write,
        )
        self._bridge = BridgeServer(
            socket_path=config.socket_path,
            state=self._state,
            send_text=self._send_text,
            send_media=self._send_media,
            outbound_media_dirs=config.outbound_media_dirs,
            media_max_bytes=config.media_max_bytes,
            video_max_bytes=config.video_max_bytes,
            inject_inbound=self._inject_inbound,
            inject_btw=self._inject_btw,
            operator_user=config.operator_user,
            exclude_session_ids=config.bridge_exclude_session_ids,
        )
        self._stopped = asyncio.Event()
        # Set only when the exit is an explicit stop. A restart leaves it False
        # so the agent, and the session the operator is talking to, survives.
        self._stop_agent = False
        # The moment this process started. A stop marker written before it
        # belongs to an earlier run and must never stop this run's agent.
        self._started_at = time.time()
        self._progress = ProgressReporter(
            send=self._send_text,
            log=log,
            enabled=config.progress_enabled,
            receipt_window_s=config.receipt_window_s,
        )
        # History is created before the agent so the agent can record every
        # launch it adopts. It is kept on the listener as well, because `/sessions`
        # must read the same store the agent writes.
        self._session_history = SessionHistory(
            path=config.session_history_path,
            log=log,
            max_entries=config.session_history_max,
        )
        self._supervisor = supervisor or TopsailAICliAgent(
            CliAgentConfig(
                workspace=config.workspace,
                target_path=config.agent_target_path,
                ready_timeout_s=config.pipe_wait_s,
                command_timeout_s=config.cli_timeout_s,
                restart_backoff_s=config.restart_backoff_s,
                graceful_wait_s=config.graceful_wait_s,
            ),
            log,
            progress=self._report_stage,
            history=self._session_history,
        )
        # Attach the callback after construction so an injected supervisor is
        # reported on exactly like the default one. Without this an injected
        # supervisor keeps progress=None and silently emits nothing.
        self._supervisor.set_progress(self._report_stage)
        # One confirmation store per listener process, so a code minted for one
        # conversation can never be confirmed from another.
        self._confirmations = ConfirmationStore(
            ttl_ms=int(config.cluster_confirm_ttl_s * 1000)
        )
        # `/ac` drives one persistent Agent Cluster terminal. The service owns
        # the serialisation lock and the resolved command paths, so the
        # dispatcher only forwards the raw tail and never imports the driver.
        self._ac_service = AcCommandService(
            cli_name=config.ac_cli_name,
            tmux_name=config.ac_tmux_name,
            socket_path=config.ac_socket_path,
            state_path=config.ac_state_path,
            timeout_s=config.ac_timeout_s,
            max_output_chars=config.ac_output_max_chars,
            history_limit=config.ac_history_limit,
            notify=self._report_ac_stage,
            log=log,
        )
        self._dispatcher = CommandDispatcher(
            binary_path=config.cluster_cli_path,
            timeout_s=config.cluster_timeout_s,
            confirmations=self._confirmations,
            status_provider=self._status_text,
            sessions_provider=self._sessions_text,
            who_provider=self._who_text,
            load_provider=self._load_text,
            ttl_s=config.cluster_confirm_ttl_s,
            terminal_provider=self._ac_service.run,
        )
        # The resident session-state watcher. It polls the same public listing
        # the foreground `watch --trigger` command reads and reports a
        # configured transition through this listener's own delivery path, so
        # no second socket, service or systemd unit is introduced. The own
        # session id is resolved at report time, because the CLI-agent layer
        # records it after the listener starts.
        #
        # A reaction script is bound to a transition by the directory it sits
        # in, so adding one is a new file under the hooks root rather than an
        # edit here. The runner is injected, so the watcher stays free of
        # subprocess knowledge and a test can observe the dispatch.
        self._state_hooks = StateHookRunner(
            root=config.watcher_hooks_dir,
            timeout_s=config.watcher_hook_timeout_s,
            budget_s=config.watcher_hook_budget_s,
            enabled=config.watcher_hooks_enabled,
            log=log.write,
        )
        self._watcher = ClusterStateWatcher(
            read_list=self._read_cluster_list,
            deliver=self._deliver_cluster_report,
            transitions=config.watcher_transitions,
            interval_s=config.watcher_interval_s,
            state_path=config.watcher_state_path,
            log=log.write,
            run_hooks=self._state_hooks.run,
            recheck_delay_s=config.watcher_recheck_delay_s,
        )
        self._pending = deque()
        self._pending_event = asyncio.Event()
        self._queue_max = config.queue_max
        self._worker = None
        self._delivering_user = ""

    async def _status_text(self) -> str:
        """Render the state of the agent this listener itself launched.

        The session comes from the bridge's own record, which `MEMORY.md` makes
        the exclusive lifecycle authority, so `/status` never describes a
        session this bridge did not launch. A failed or malformed observation is
        reported as unknown, never as absent, because a failed query is not
        evidence that no agent is running.

        The listing is the only liveness authority, so the second observation is
        made only after the listing has already proved absence. A stopped
        session has no listing row at all, and its persisted counters survive
        only in `session info`, so that call enriches the absent answer without
        ever deciding it.

        Returns:
            str: The `/status` reply text.
        """
        items, session_id, detail = await self._supervisor.observe_status()
        report = build_status_report(items, session_id, _now_ms(), detail=detail)
        if report.is_absent:
            document, detail_error = await self._supervisor.observe_session_detail(
                session_id
            )
            report = build_status_report(
                items,
                session_id,
                _now_ms(),
                detail_document=document,
                detail_error=detail_error,
            )
        return render_status(report)

    async def _sessions_text(self) -> str:
        """Render the recent sessions this bridge launched.

        The history is the bridge's own record, so `/sessions` never claims a
        session this bridge did not launch. It survives the deletion of
        `agent.target.json`, which is why the operator can still see a session
        after it has stopped.

        Returns:
            str: The `/sessions` reply text.
        """
        records = self._session_history.records()
        if not records:
            return "No agent session has been launched by this bridge yet."
        lines = [f"Recent agent sessions ({len(records)}):"]
        for index, record in enumerate(records, start=1):
            parts = [f"{index}. {record.session_id}"]
            if record.session_name:
                parts.append(f"name={record.session_name}")
            if record.pid is not None:
                parts.append(f"pid={record.pid}")
            if record.recorded_at_ms:
                parts.append(f"at={_format_ms(record.recorded_at_ms)}")
            lines.append(" ".join(parts))
        return "\n".join(lines)

    async def _who_text(self) -> str:
        """Render which machine this bridge runs on and which role it holds.

        The role is read from the failover component's own configuration, so
        this bridge never keeps a second answer to which host serves WeChat.
        A missing or unreadable file is reported as not reported, never as the
        primary role.

        Returns:
            str: The `/who` reply text.
        """
        facts = host_facts(self._config.failover_env_path)
        return render_who(facts)

    async def _load_text(self) -> str:
        """Render the load of the machine this bridge runs on.

        The probe is bounded by the configured budget, so a stalled kernel read
        cannot hold the conversation. A reading the kernel did not report is
        named in the reply, never rendered as zero.

        Returns:
            str: The `/load` reply text.
        """
        facts = collect_load(self._config.load_timeout_s)
        return render_load(facts)

    def _report_stage(self, event: str, detail: str = "") -> None:
        """Queue one supervisor stage for the conversation being served.

        The supervisor reports stages synchronously from inside delivery, so
        this only enqueues text; the reporter's own task performs the network
        call. That keeps the poll loop and the delivery worker off the WeChat
        request path.

        Args:
            event (str): The stage name emitted by the supervisor.
            detail (str): Optional reason, pid, or byte count.
        """
        user_id = self._delivering_user
        if not user_id:
            return
        self._progress.notify(user_id, format_stage(event, detail))

    def _report_ac_stage(self, sender: str, event: str, detail: str = "") -> None:
        """Queue one `/ac` stage for the conversation that sent the command.

        `/ac` is handled in the poll loop, where `_delivering_user` is empty, so
        the sender is passed explicitly instead of read from delivery state.
        Like every other status line this only enqueues text, keeping the WeChat
        request off the poll loop.

        Args:
            sender (str): The WeChat user id that sent the command.
            event (str): The stage name emitted by the terminal service.
            detail (str): Optional reason or identifier.
        """
        if not sender:
            return
        self._progress.notify(sender, format_stage(event, detail))

    async def run(self) -> None:
        """Take the instance lock, claim the socket, then log in and poll.

        The lock is taken first because the socket file alone cannot prove that
        no listener is running: a socket can be unlinked while its owner keeps
        polling, so a second instance would bind a fresh socket and both would
        compete for the same getupdates cursor.

        The connect marker is read here and only here. A listener that must not
        talk to WeChat still serves the bridge socket, the inbound intake and the
        agent delivery, so the agent-facing half keeps working while the
        WeChat-facing half stays closed.
        """
        lock = InstanceLock(self._config.lock_path)
        lock.acquire()
        self._log.write(f"instance lock held on {lock.path}")

        try:
            await self._bridge.start()
            self._log.write(f"bridge listening on {self._config.socket_path}")
            self._progress.start()
            # The switch is honoured here: a disabled watcher must not poll at
            # all, because a poll that still runs would report transitions the
            # operator asked not to receive.
            if self._config.watcher_enabled:
                self._watcher.start()
            else:
                self._log.write("cluster state watcher disabled by configuration")
            self._worker = asyncio.create_task(self._deliver_forever())
            try:
                if self.connect_enabled():
                    await self._login()
                    await self._poll_forever()
                else:
                    await self._stay_disconnected()
            finally:
                await self._stop_worker()
                await self._watcher.stop()
                await self._progress.stop()
                await self._bridge.stop()
                self._release_agent()
        finally:
            lock.release()
            self._log.write("listener stopped")

    def connect_enabled(self) -> bool:
        """Report whether this run may talk to external WeChat.

        The marker is a file, not a mode: its presence means "do not connect"
        and its absence means "connect". The switch turns the whole check off,
        so a deployment that never uses the marker keeps its current behaviour.

        A marker that cannot be read is reported and treated as "connect". A
        broken file must not silently disable the bot, and the operator can see
        the reason in the log.

        Returns:
            bool: True when this run may log in and poll WeChat.
        """
        if not self._config.connect_marker_enabled:
            return True
        path = self._config.resolved_connect_marker_path
        try:
            os.stat(path)
        except FileNotFoundError:
            return True
        except OSError as error:
            self._log.write(
                f"could not read connect marker {path}: {error}; connecting anyway"
            )
            return True
        return False

    async def _stay_disconnected(self) -> None:
        """Serve the agent-facing half while the WeChat connection stays closed.

        The bridge socket, the inbound intake and the agent delivery are already
        running, so this only waits for a stop request. Logging in or polling
        here would evict the primary session and start a second poller, which is
        exactly what the marker exists to prevent.
        """
        self._log.write(
            f"connect marker {self._config.resolved_connect_marker_path} is present; "
            "not logging in and not polling WeChat"
        )
        await self._stopped.wait()

    async def _stop_worker(self) -> None:
        """Cancel the delivery worker and wait for it to finish."""
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass

    async def _deliver_forever(self) -> None:
        """Deliver queued messages one at a time, in arrival order.

        A single worker serialises delivery, so two messages never interleave on
        the same FIFO. A deque is used instead of asyncio.Queue because a
        deferred message must go back to the FRONT: appending it to the end
        would let a newer message overtake it and reorder the conversation.

        Each queued item carries the conversation that sent it, so every stage
        the supervisor reports can be echoed back to the right person.
        """
        while not self._stopped.is_set():
            if not self._pending:
                self._pending_event.clear()
                try:
                    await asyncio.wait_for(self._pending_event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                continue

            user_id, text = self._pending.popleft()
            self._delivering_user = user_id
            delivered = False
            try:
                delivered = await self._supervisor.deliver(text)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._log.write(
                    f"delivery raised {type(error).__name__}: {error}"
                )
                self._progress.notify(
                    user_id, format_stage("deliver_failed", f"{type(error).__name__}: {error}")
                )
            finally:
                self._delivering_user = ""

            if delivered:
                continue

            self._state.set_error("message queued; agent not ready")
            self._log.write(
                f"delivery deferred; {len(self._pending)} message(s) still queued"
            )
            await self._sleep(QUEUE_RETRY_S)
            if self._stopped.is_set():
                return
            # Retry the same message before any newer one, so order is kept.
            self._pending.appendleft((user_id, text))
            self._pending_event.set()

    async def _login(self) -> None:
        """Log in by QR scan or a stored token, and record the outcome."""
        try:
            credentials = await self._adapter.login()
        except Exception as error:
            self._state.set_logged_out(f"login failed: {error}")
            self._log.write(f"login failed: {type(error).__name__}: {error}")
            raise

        self._state.set_logged_in(credentials.account_id)
        self._log.write(
            f"logged in as {credentials.account_id} (user {credentials.user_id})"
        )

    async def _poll_forever(self) -> None:
        """Long-poll WeChat, delivering each accepted message to the session."""
        cursor = ""
        delay = RETRY_MIN_S

        while not self._stopped.is_set():
            try:
                result = await self._adapter.poll(cursor)
            except SessionExpired as error:
                await self._handle_session_expired(error)
                cursor = ""
                delay = RETRY_MIN_S
                continue
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._state.set_error(f"poll failed: {type(error).__name__}: {error}")
                self._log.write(f"poll failed: {type(error).__name__}: {error}")
                await self._sleep(delay)
                delay = min(delay * 2, RETRY_MAX_S)
                continue

            cursor = result.cursor
            delay = RETRY_MIN_S

            for message in result.messages:
                try:
                    await self._handle_inbound(message)
                except Exception as error:
                    self._state.set_error(
                        f"inbound handling failed: {type(error).__name__}: {error}"
                    )
                    self._log.write(
                        f"inbound handling failed for {message.user_id}: "
                        f"{type(error).__name__}: {error}"
                    )

    async def _handle_session_expired(self, error: Exception) -> None:
        """Record an expired session and wait for a human to scan a QR code.

        The token cannot be refreshed programmatically, so retrying in a tight
        loop would only burn CPU and hammer the server. The listener clears the
        dead token, reports the condition, and waits for a restart after the
        operator completes a fresh QR login.

        Args:
            error (Exception): The expiry error reported by the adapter.
        """
        self._state.set_logged_out("session expired; a fresh QR login is required")
        self._log.write(f"session expired: {error}")
        try:
            await self._adapter.clear_credentials()
        except Exception as clear_error:
            self._log.write(f"could not clear expired token: {clear_error}")

        self._log.write(
            "waiting for operator action: restart the listener to scan a new QR code"
        )
        await self._sleep(RETRY_MAX_S)

    async def _inject_inbound(self, user_id: str, text: str, kind: str) -> None:
        """Feed one synthetic message through the normal inbound intake.

        A local producer such as a scheduled task needs to reach the agent the
        way the operator does, but it has no WeChat conversation to poll. This
        method builds the same `InboundMessage` the adapter would produce and
        hands it to `_handle_inbound`, so the message passes the identical
        allowlist, command dispatch, short-message guard and queue checks. The
        only difference from a real message is the empty context token: a
        synthetic message carries no token of its own, so it never overwrites the
        token cached from the operator's last real message. That is what lets an
        answer still reach WeChat when the operator has messaged the bot recently,
        and it is why an injected message alone cannot create a new conversation.

        Args:
            user_id (str): The WeChat user id the message is attributed to.
            text (str): The message text.
            kind (str): The message kind, for example "text".
        """
        message = InboundMessage(
            user_id=user_id,
            text=text,
            kind=kind,
            timestamp_ms=_now_ms(),
            context_token="",
        )
        self._log.write(f"injecting synthetic inbound message from {user_id}")
        await self._handle_inbound(message)

    async def _inject_btw(self, text: str, sender_session_id: str | None = None) -> bool:
        """Queue one message into the running agent's injection queue.

        This is the non-launching counterpart of `_inject_inbound`. The inbound
        path feeds the listener's intake, which starts an agent when none is
        running, because an inbound message must reach the operator's agent even
        after it has exited. A side injection has the opposite contract: its
        whole purpose is to feed a process that already exists, so this method
        delegates to the CLI agent's non-launching delivery and reports a
        refusal when no live process is recorded.

        The target resolution, the launch decision and the `runtime btw`
        invocation all stay in the CLI-agent layer that owns them. This method
        only adapts the bridge callback signature to the agent method.

        Args:
            text (str): The message text to inject.
            sender_session_id (str | None): The session id of the agent that
                produced this injection request. Passed to the CLI-agent layer
                so it can compare sender vs target and reject a self-to-self
                injection automatically.

        Returns:
            bool: True only when the CLI confirms the message was queued.
        """
        self._log.write("injecting btw message into the running agent")
        return await self._supervisor.deliver_btw(text, sender_session_id)

    async def _read_cluster_list(self) -> list:
        """Read the Agent Cluster session listing for the watcher.

        The listing is a projection of what the Endpoint last collected, so a
        failed query is reported as an empty list plus a log line rather than an
        exception: the watcher keeps its baseline on an empty listing, so one
        failed poll cannot turn into a burst of false transitions.

        Returns:
            list: The session rows, or an empty list when the query failed.
        """
        result = await asyncio.to_thread(
            run_cluster_command,
            ["list", "--json"],
            self._config.cluster_cli_path,
            self._config.cluster_timeout_s,
            self._config.ac_output_max_chars,
            False,
        )
        if not result.ok:
            self._log.write(f"cluster listing query failed: {result.error}")
            return []
        try:
            document = parse_json_document(result.output)
        except CommandError as error:
            self._log.write(f"cluster listing is not valid JSON: {error}")
            return []
        if not isinstance(document, list):
            self._log.write("cluster listing is not a list of sessions")
            return []
        return [row for row in document if isinstance(row, dict)]

    async def _deliver_cluster_report(self, text: str) -> bool:
        """Deliver one watcher report through the listener's own delivery path.

        The report is injected into the session this listener serves, which is
        the same non-launching `runtime btw` path the bridge uses. The own
        session id is recorded on the watcher so a report about that session is
        skipped before it reaches the delivery path, which would reject it.

        Args:
            text (str): The report text.

        Returns:
            bool: True only when a live process received the report.
        """
        self._watcher.own_session_id = self._supervisor.latest_session_id
        return await self._inject_btw(text)

    async def _handle_inbound(self, message: InboundMessage) -> None:
        """Filter, record and enqueue one inbound message.

        The message is queued rather than written here, so the poll loop never
        blocks on an agent that is starting or busy, and a message that arrives
        during an agent restart is not lost.

        The conversation is acknowledged immediately, before any agent work
        starts, so the operator knows the message arrived even when the agent
        takes a long time to answer.

        Args:
            message (InboundMessage): The normalised inbound message.
        """
        if not self._is_allowed(message.user_id):
            self._log.write(f"dropped message from non-allowlisted user {message.user_id}")
            self._progress.notify(message.user_id, format_stage("rejected"))
            return

        # A lone punctuation or symbol is an accidental keystroke, not a command.
        # This check must precede dispatch so a stray `、` is silently ignored
        # instead of answered as a malformed command. A lone `/` is excluded by
        # the predicate, because the dispatcher owns the command prefix and
        # answers a bare `/` with its own error. The allowlist still runs first
        # so a stranger cannot use the classification as an account-discovery
        # signal.
        if self._config.short_message_guard and is_single_special_character(
            message.text, message.kind
        ):
            self._log.write(
                f"ignored single special character from {message.user_id}: "
                f"length={len(message.text.strip())} kind={message.kind}"
            )
            # The ignored message sends nothing of its own, but it still proves
            # the conversation is reachable, so it is a recovery trigger for the
            # failed-reply cache: a reply stranded by a transient send failure is
            # retried here instead of waiting for the next real reply attempt.
            await self._flush_cached_replies(message.user_id)
            return

        # The context token is cached before dispatch because a command reply is
        # sent over the same conversation and needs it.
        self._state.remember_context(message.user_id, message.context_token)

        # Dispatch sits after the allowlist check and before agent delivery. The
        # order is a security property: if it ran first, any stranger who found
        # the bot could run `/stop` against a live session.
        reply = await self._dispatcher.handle(
            message.user_id, message.text, _now_ms()
        )
        if reply is not None:
            await self._answer_command(message, reply)
            return

        # A remaining message that is only one character or one word is almost
        # always an accidental send, and a configured text such as `cd` is a shell
        # command typed into the wrong window. Both are refused here instead of
        # costing a full agent turn. This check follows dispatch so real commands
        # and a pending confirmation code keep their existing behavior. It also
        # follows the allowlist, so a stranger never receives a refusal reply.
        if self._config.short_message_guard:
            reason = rejection_reason(
                message.text, message.kind, self._config.blocked_texts
            )
            if reason is not None:
                await self._reject_message(message, reason)
                return

        self._state.add_recent(
            RecentMessage(
                user_id=message.user_id,
                text=message.text,
                kind=message.kind,
                timestamp_ms=message.timestamp_ms,
            )
        )

        if len(self._pending) >= self._queue_max:
            self._state.set_error("delivery queue full; message dropped")
            self._log.write(
                f"delivery queue full ({self._queue_max}); "
                f"message from {message.user_id} dropped"
            )
            self._progress.notify(message.user_id, format_stage("queue_full"))
            return

        self._pending.append((message.user_id, message.text))
        self._pending_event.set()
        self._state.mark_pending_reply(message.user_id)
        self._log.write(
            f"queued message from {message.user_id}; {len(self._pending)} pending"
        )
        self._progress.notify(message.user_id, format_stage("received"))

    async def _flush_cached_replies(self, user_id: str) -> None:
        """Retry the failed-reply cache without sending a reply of its own.

        A message the bridge ignores still proves the conversation is reachable,
        so it is a recovery trigger for the cache: a reply stranded by a
        transient send failure is retried here instead of waiting for the next
        real reply attempt. The flush is the existing one, so its rules hold:
        oldest first, an entry whose conversation has no cached context token is
        kept and skipped, a send failure stops the flush and keeps the remaining
        entries in order, and a delivered entry is removed. A send failure is
        therefore never raised into the poll loop; it is logged here so a
        channel that is still down stays visible.

        Args:
            user_id (str): The WeChat user whose message triggered the flush.
        """
        cache = self._state.reply_cache()
        delivered = await flush_pending_replies(
            cache,
            self._send_text,
            lambda uid: bool(self._state.context_token_for(uid)),
        )
        if delivered:
            self._log.write(
                f"flushed {delivered} cached replies after ignoring a message "
                f"from {user_id}"
            )
            return
        remaining = cache.count()
        if remaining:
            self._log.write(
                f"cached replies still pending after ignoring a message from "
                f"{user_id}: {remaining} cached"
            )

    async def _answer_command(self, message: InboundMessage, reply: str) -> None:
        """Send a command reply and keep it out of the agent path.

        A handled command has no agent turn, so it must not leave a pending
        reply marker behind: that marker exists to route the agent's final
        answer, and a stale one would misroute the next answer. It also emits no
        progress notice, because the command result is the answer.

        Args:
            message (InboundMessage): The inbound message that carried the command.
            reply (str): The reply text produced by the dispatcher.
        """
        self._state.add_recent(
            RecentMessage(
                user_id=message.user_id,
                text=message.text,
                kind=message.kind,
                timestamp_ms=message.timestamp_ms,
            )
        )
        self._log.write(
            f"answered command from {message.user_id}: {message.text.split()[0]}"
        )
        try:
            await deliver_or_cache(
                self._state, self._send_text, message.user_id, reply
            )
        except Exception as error:
            # A failed reply must not abort the poll loop; the operator simply
            # sees nothing, so the failure is recorded for diagnosis.
            self._state.set_error(f"command reply failed: {type(error).__name__}: {error}")
            self._log.write(
                f"command reply failed for {message.user_id}: "
                f"{type(error).__name__}: {error}"
            )

    async def _reject_message(self, message: InboundMessage, reason: str) -> None:
        """Refuse a message the bridge will not deliver.

        The message is never recorded as recent and never enqueued, so it cannot
        reach the agent and cannot leave a pending reply marker behind. The
        rejection reply goes through the same send path as a command reply, so
        it uses the cached context token and the existing error handling.

        The reply names the real reason: a blocked text is not short, so telling
        the operator it was too short would be untrue.

        The log records the user id, the length, and the classification, never
        the text itself: a stray character may still be part of something
        private, and the length is enough to diagnose the rejection.

        Args:
            message (InboundMessage): The inbound message that was refused.
            reason (str): The classification produced by the predicate.
        """
        label = "blocked text" if reason == REASON_BLOCKED_TEXT else "short message"
        self._log.write(
            f"rejected {label} from {message.user_id}: "
            f"reason={reason} length={len(message.text.strip())} "
            f"kind={message.kind}"
        )
        try:
            await deliver_or_cache(
                self._state,
                self._send_text,
                message.user_id,
                reply_for_reason(
                    reason,
                    self._config.short_message_reply,
                    self._config.blocked_text_reply,
                ),
            )
        except Exception as error:
            # A failed rejection reply must not abort the poll loop; the message
            # is already refused, so the failure is recorded for diagnosis.
            self._state.set_error(
                f"rejection reply failed: {type(error).__name__}: {error}"
            )
            self._log.write(
                f"rejection reply failed for {message.user_id}: "
                f"{type(error).__name__}: {error}"
            )

    def _is_allowed(self, user_id: str) -> bool:
        """Report whether a user passes the allowlist.

        Args:
            user_id (str): The WeChat user id.

        Returns:
            bool: True when the allowlist is empty or contains the user.
        """
        allowed = self._config.allowed_users
        return not allowed or user_id in allowed

    async def _send_text(self, user_id: str, text: str) -> None:
        """Send text to one conversation using its cached context token.

        The message is recorded for the recent-message read only after the
        adapter accepted it, so a refused or failed send never appears on the
        web page. Every outbound text path goes through here, including the
        bridge's own sends, so this is the single place that records them.

        Args:
            user_id (str): The WeChat user id.
            text (str): The message text.

        Raises:
            RuntimeError: When the connect marker closed the WeChat connection,
                or when no context token is cached for the conversation.
        """
        self._require_wechat_connection()
        context_token = self._state.context_token_for(user_id)
        if not context_token:
            raise RuntimeError(
                f"no context token for {user_id}; that user must message the bot first"
            )
        await self._adapter.send_text(user_id, context_token, text)
        self._state.add_outbound(
            RecentMessage(
                user_id=user_id,
                text=text,
                kind="text",
                timestamp_ms=_now_ms(),
            )
        )

    def _require_wechat_connection(self) -> None:
        """Refuse an outbound send while the connect marker is present.

        The refusal names the real cause. Without it the caller would see the
        generic "no context token" error and conclude the conversation was never
        seen, while the actual reason is that this run never connected to WeChat.

        Raises:
            RuntimeError: When this run is not allowed to talk to WeChat.
        """
        if not self.connect_enabled():
            raise RuntimeError(
                "WeChat connection is disabled by the connect marker "
                f"{self._config.resolved_connect_marker_path}"
            )

    async def _send_media(
        self,
        user_id: str,
        media_path: str,
        kind: str,
        fallback_as_file: bool,
    ) -> None:
        """Send one validated local media file with the cached context token.

        The record is written after the adapter accepted the file, so a refused
        or failed send never appears on the web page. The text is the same
        placeholder an inbound media message carries, so the page renders both
        directions the same way.
        """
        self._require_wechat_connection()
        context_token = self._state.context_token_for(user_id)
        if not context_token:
            raise RuntimeError(
                f"no context token for {user_id}; that user must message the bot first"
            )
        if kind == "voice":
            if not fallback_as_file:
                raise ValueError("native WeChat bot voice messages are unsupported")
            await self._adapter.send_voice_as_file(
                user_id, context_token, media_path
            )
            self._record_outbound_media(user_id, kind)
            return
        senders = {
            "image": self._adapter.send_image,
            "video": self._adapter.send_video,
            "file": self._adapter.send_file,
        }
        sender = senders.get(kind)
        if sender is None:
            raise ValueError(f"unsupported media kind: {kind}")
        try:
            await sender(user_id, context_token, media_path)
        except SessionExpired:
            raise
        except Exception:
            if not fallback_as_file or kind == "file":
                raise
            await self._adapter.send_file(user_id, context_token, media_path)
        self._record_outbound_media(user_id, kind)

    def _record_outbound_media(self, user_id: str, kind: str) -> None:
        """Keep one sent media message for the recent-message read.

        Args:
            user_id (str): The WeChat user the file was sent to.
            kind (str): The media kind that was sent.
        """
        self._state.add_outbound(
            RecentMessage(
                user_id=user_id,
                text=f"[{kind} message]",
                kind=kind,
                timestamp_ms=_now_ms(),
            )
        )

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake immediately when a stop is requested.

        Args:
            seconds (float): Maximum time to wait.
        """
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def request_stop(self, stop_agent: bool = False) -> None:
        """Ask the poll loop to finish after the current iteration.

        Args:
            stop_agent (bool): Whether this exit should also stop the agent.
                A restart passes False so the session the operator is talking to
                survives; an explicit stop passes True.
        """
        if stop_agent:
            self._stop_agent = True
        self._stopped.set()

    def _consume_stop_marker(self) -> bool:
        """Report whether this run was explicitly stopped, and consume the marker.

        The marker is removed as soon as it is read, so a leftover file cannot
        silently stop the agent on a later restart. A marker that cannot be
        removed is still honoured: the operator asked for a stop, and leaving
        the agent running would contradict that request.

        A marker older than this process is discarded instead of honoured. That
        case is real: systemd escalates to SIGKILL when the listener misses
        `TimeoutStopSec`, and `scripts/stop.sh` also writes the marker when the
        service is already down. Either way the marker outlives the run that
        should have consumed it, and honouring it later would stop the agent of
        a run the operator never asked to stop.

        Returns:
            bool: True when this run was explicitly stopped.
        """
        path = self._config.stop_marker_path
        try:
            written_at = os.stat(path).st_mtime
        except FileNotFoundError:
            return False
        except OSError as error:
            self._log.write(f"could not read stop marker {path}: {error}")
            return False

        if written_at < self._started_at - STOP_MARKER_TOLERANCE_S:
            self._log.write(
                f"discarding stale stop marker {path}: written "
                f"{self._started_at - written_at:.0f}s before this run started"
            )
            self._discard_marker(path)
            return False

        self._discard_marker(path)
        self._log.write(f"consumed explicit stop marker {path}")
        return True

    def _discard_marker(self, path: str) -> None:
        """Remove a stop marker, reporting a failure instead of raising.

        Args:
            path (str): Absolute path of the marker to remove.
        """
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError as error:
            self._log.write(f"could not remove stop marker {path}: {error}")

    def _should_stop_agent(self) -> bool:
        """Decide whether this exit must stop the agent.

        systemd sends the same SIGTERM for `systemctl restart` and
        `systemctl stop`, so the signal cannot answer this question. The default
        is therefore to preserve the agent: a restart is the common case, and
        the agent holds the session the operator is talking to. Only an explicit
        intent stops it, either SIGINT from a human at a terminal or the marker
        written by `scripts/stop.sh`.

        Returns:
            bool: True when the agent must be stopped.
        """
        if self._stop_agent:
            self._log.write("stopping agent: an explicit stop was requested")
            return True
        if self._consume_stop_marker():
            self._log.write("stopping agent: an explicit stop marker was present")
            return True
        self._log.write(
            "preserving agent: this exit is a restart, not an explicit stop"
        )
        return False

    def _release_agent(self) -> None:
        """Stop the agent only when this exit is an explicit stop.

        This is the single place that decides the agent's fate on shutdown, so
        the wiring is testable without running the poll loop. A restart keeps
        the agent, because it holds the session the operator is talking to, and
        the next start adopts that live process from the target record.
        """
        if self._should_stop_agent():
            self._supervisor.stop()


def _install_signal_handlers(listener: Listener, loop: asyncio.AbstractEventLoop) -> None:
    """Stop the listener cleanly on SIGINT and SIGTERM.

    The two signals carry different intent. SIGINT is a human at a terminal
    pressing Ctrl-C, which is an explicit stop, so the agent is stopped too.
    SIGTERM is what systemd sends for both `restart` and `stop`, so it cannot
    express intent; it therefore preserves the agent, and an explicit stop
    arrives as the marker written by `scripts/stop.sh`.

    Args:
        listener (Listener): The listener to stop.
        loop (asyncio.AbstractEventLoop): The running loop.
    """
    intents = {"SIGINT": True, "SIGTERM": False}
    for signal_name, stop_agent in intents.items():
        signal_number = getattr(signal, signal_name, None)
        if signal_number is None:
            continue
        try:
            loop.add_signal_handler(
                signal_number,
                listener.request_stop,
                stop_agent,
            )
        except (NotImplementedError, RuntimeError):
            continue


def main() -> int:
    """Run the listener until it is stopped.

    Returns:
        int: Process exit code.
    """
    parser = argparse.ArgumentParser(
        description="Run the WeChat iLink bot listener for TopsailAI."
    )
    parser.add_argument(
        "--login-only",
        action="store_true",
        help="Log in by QR scan, print the bot identity, then exit.",
    )
    parser.add_argument(
        "--force-login",
        action="store_true",
        help="Ignore a stored token and request a fresh QR code.",
    )
    arguments = parser.parse_args()

    config = load_config()
    log = RotatingLog(config.log_path, config.log_max_bytes, config.log_backups)

    if arguments.login_only:
        return asyncio.run(_login_only(config, log, arguments.force_login))

    listener = Listener(config, log)

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        _install_signal_handlers(listener, loop)
        await listener.run()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        log.write(f"listener crashed: {type(error).__name__}: {error}")
        sys.stderr.write(f"[weixin-listener] crashed: {error}\n")
        return 1
    return 0


async def _login_only(config: ListenerConfig, log: RotatingLog, force: bool) -> int:
    """Perform a QR login and print the resulting bot identity.

    Args:
        config (ListenerConfig): Resolved configuration.
        log (RotatingLog): Bounded log sink.
        force (bool): Ignore a stored token.

    Returns:
        int: Process exit code.
    """
    adapter = WeixinAdapter(
        token_path=config.token_path,
        base_url=config.base_url or None,
    )
    try:
        credentials = await adapter.login(force=force)
    except Exception as error:
        log.write(f"login failed: {type(error).__name__}: {error}")
        sys.stderr.write(f"[weixin-listener] login failed: {error}\n")
        return 1

    log.write(f"logged in as {credentials.account_id}")
    print(f"account_id: {credentials.account_id}")
    print(f"user_id: {credentials.user_id}")
    print(f"token_path: {config.token_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
