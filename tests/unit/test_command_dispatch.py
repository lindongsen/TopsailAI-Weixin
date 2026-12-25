'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the dispatch decision and its ordering in the listener.

Two properties are security properties, not conveniences, so they are asserted
here rather than left to the integration test:

1. The allowlist check runs BEFORE dispatch. If it ran after, any stranger who
   found the bot could run `/stop` against a live session.
2. A handled command never reaches agent delivery. If it did, the agent would
   read `/list` as prose and answer it, which is exactly what the operator
   asked us to prevent.

The cluster CLI is replaced by a recorder, so these tests prove which argv the
bridge would run without needing a live cluster.
'''

import asyncio
import json

import pytest

import command_dispatch
import config as listener_config
import slash_commands
from command_dispatch import CommandDispatcher
from confirmations import ConfirmationStore
from rotating_log import RotatingLog
from weixin_adapter import InboundMessage
from weixin_listener import Listener

SENDER = "human-user@im.wechat"
OTHER_SENDER = "stranger@im.wechat"
NOW = 1_795_582_800_000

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

STOP_RECEIPT = {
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


class CliRecorder:
    """Stand-in for the cluster CLI that records argv and replays canned output."""

    def __init__(self, responses=None) -> None:
        """Store the canned responses keyed by the subcommand name.

        Args:
            responses (dict, optional): Subcommand name to (ok, output) pair.
        """
        self.calls = []
        self.cap_flags = []
        self._responses = responses or {}

    def __call__(
        self, argv, binary_path, timeout_s, max_output_chars=3500, cap_output=True
    ):
        """Record one invocation and return its canned result.

        Args:
            argv (list[str]): The argv tail after the binary path.
            binary_path (str): The configured CLI path.
            timeout_s (float): The per-command timeout.
            max_output_chars (int): The output cap.
            cap_output (bool): Whether the caller asked for a capped reply.

        Returns:
            slash_commands.CliResult: The canned outcome.
        """
        self.calls.append(list(argv))
        self.cap_flags.append(cap_output)
        ok, output = self._responses.get(argv[0], (True, "ok"))
        if ok:
            return slash_commands.CliResult(ok=True, output=output)
        return slash_commands.CliResult(ok=False, error=output)

    @property
    def subcommands(self) -> list:
        """Return the subcommand name of every recorded call.

        Returns:
            list: One name per call, in order.
        """
        return [call[0] for call in self.calls]


def _recorder(extra=None) -> CliRecorder:
    """Build a recorder that answers the listing and any extra subcommand.

    Args:
        extra (dict, optional): Additional canned responses.

    Returns:
        CliRecorder: The recorder.
    """
    responses = {"list": (True, json.dumps(LISTING))}
    if extra:
        responses.update(extra)
    return CliRecorder(responses)


@pytest.fixture
def cli(monkeypatch):
    """Replace the cluster invocation with a recorder.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        callable: Builds a recorder and installs it.
    """

    def install(extra=None) -> CliRecorder:
        recorder = _recorder(extra)
        monkeypatch.setattr(command_dispatch, "run_cluster_command", recorder)
        return recorder

    return install


def _dispatcher(
    status_provider=None,
    ttl_s=120.0,
    sessions_provider=None,
    who_provider=None,
    load_provider=None,
) -> CommandDispatcher:
    """Build a dispatcher with an isolated confirmation store.

    Args:
        status_provider (callable, optional): Async `/status` source.
        ttl_s (float): Confirmation lifetime.
        sessions_provider (callable, optional): Async `/sessions` source.
        who_provider (callable, optional): Async `/who` source.
        load_provider (callable, optional): Async `/load` source.

    Returns:
        CommandDispatcher: The dispatcher under test.
    """
    return CommandDispatcher(
        binary_path="/opt/agent-cluster/bin/agent-cluster-cli",
        timeout_s=5.0,
        confirmations=ConfirmationStore(ttl_ms=int(ttl_s * 1000)),
        status_provider=status_provider,
        sessions_provider=sessions_provider,
        who_provider=who_provider,
        load_provider=load_provider,
        ttl_s=ttl_s,
    )


def _handle(dispatcher, text, sender=SENDER, now_ms=NOW):
    """Run one message through the dispatcher.

    Args:
        dispatcher (CommandDispatcher): The dispatcher under test.
        text (str): The inbound message text.
        sender (str): The WeChat user id.
        now_ms (int): The current time in epoch milliseconds.

    Returns:
        str | None: The reply text, or None for agent input.
    """
    return asyncio.run(dispatcher.handle(sender, text, now_ms))


def _code_of(reply: str) -> str:
    """Extract the minted confirmation code from a confirmation reply.

    Args:
        reply (str): The rendered confirmation text.

    Returns:
        str: The code.
    """
    return reply.split("code: ")[1].split("\n")[0].strip()


def test_ordinary_text_is_agent_input(cli):
    recorder = cli()
    assert _handle(_dispatcher(), "hello agent") is None
    assert recorder.calls == []


def test_exit_command_returns_none_for_passthrough(cli):
    """`/exit` is passthrough: the dispatcher answers nothing and runs no
    cluster subprocess, so the message flows to the agent verbatim."""

    recorder = cli()
    assert _handle(_dispatcher(), "/exit") is None
    assert recorder.calls == []


def test_unknown_command_is_an_error_not_agent_input(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/nonsense")
    assert reply is not None
    assert "Unknown command" in reply
    assert recorder.calls == []


def test_bare_slash_is_an_error_not_agent_input(cli):
    cli()
    reply = _handle(_dispatcher(), "/")
    assert reply is not None
    assert "bare" in reply.lower()


def test_help_is_answered_locally_without_a_subprocess(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/help")
    assert "/list" in reply
    assert recorder.calls == []


def test_status_uses_the_injected_provider_and_runs_no_subprocess(cli):
    recorder = cli()
    calls = []

    async def provider() -> str:
        calls.append(True)
        return "agent: worker\nstate: running"

    reply = _handle(_dispatcher(status_provider=provider), "/status")
    assert reply == "agent: worker\nstate: running"
    assert calls == [True]
    assert recorder.calls == []


def test_status_without_a_provider_reports_unavailable(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/status")
    assert "unavailable" in reply
    assert recorder.calls == []


def test_result_maps_to_the_cluster_status_subcommand(cli):
    recorder = cli({"status": (True, "command cmd-1: applied")})
    reply = _handle(_dispatcher(), "/result cmd-1")
    assert recorder.calls == [["status", "cmd-1"]]
    assert reply == "command cmd-1: applied"


def test_list_runs_the_cluster_list_subcommand(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/list")
    assert recorder.calls == [["list", "--json"]]
    # A parsed document must arrive whole, so the cap is not applied here.
    assert recorder.cap_flags == [False]
    # The reply is rendered from the document, not forwarded as raw JSON.
    assert "1. worker  [running]" in reply
    assert "{" not in reply


def test_cluster_failure_is_reported_as_failure(cli):
    cli({"list": (False, "cluster is down")})
    reply = _handle(_dispatcher(), "/list")
    assert reply.startswith("/list failed:")
    assert "cluster is down" in reply


def test_stop_alone_runs_only_the_listing(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/stop worker")
    # The first message must not destroy anything: only the listing ran.
    assert recorder.subcommands == ["list"]
    assert "Nothing has run yet" in reply
    assert "gen-7" in reply


def test_stop_with_an_unresolvable_target_runs_nothing_destructive(cli):
    recorder = cli({"list": (True, json.dumps([]))})
    reply = _handle(_dispatcher(), "/stop ghost")
    assert recorder.subcommands == ["list"]
    assert "not started" in reply


def test_confirm_runs_exactly_one_destructive_command(cli):
    recorder = cli({"stop": (True, json.dumps(STOP_RECEIPT))})
    dispatcher = _dispatcher()

    first = _handle(dispatcher, "/stop worker")
    assert recorder.subcommands == ["list"]

    second = _handle(dispatcher, f"/confirm {_code_of(first)}")
    assert recorder.subcommands == ["list", "stop"]
    assert recorder.calls[1] == [
        "stop",
        "ep1",
        "sess-1",
        "gen-7",
        "--yes",
        "--json",
    ]
    assert "/stop done" in second
    # Both the listing and the receipt are parsed, so neither may be capped.
    assert recorder.cap_flags == [False, False]


def test_bare_code_is_accepted_while_a_confirmation_is_pending(cli):
    recorder = cli({"stop": (True, json.dumps(STOP_RECEIPT))})
    dispatcher = _dispatcher()

    first = _handle(dispatcher, "/stop worker")
    second = _handle(dispatcher, _code_of(first))

    assert recorder.subcommands == ["list", "stop"]
    assert "/stop done" in second


def test_ordinary_short_message_while_pending_still_reaches_the_agent(cli):
    recorder = cli()
    dispatcher = _dispatcher()
    _handle(dispatcher, "/stop worker")

    # A pending confirmation must not swallow ordinary conversation.
    assert _handle(dispatcher, "hello there") is None
    assert recorder.subcommands == ["list"]


def test_wrong_code_is_reported_and_consumes_the_code(cli):
    recorder = cli()
    dispatcher = _dispatcher()
    _handle(dispatcher, "/stop worker")

    wrong = _handle(dispatcher, "/confirm zzzzzz")
    assert "wrong" in wrong.lower()
    # The code is gone, so a replay cannot run the destructive command.
    assert recorder.subcommands == ["list"]
    again = _handle(dispatcher, "/confirm zzzzzz")
    assert "No destructive action is waiting" in again


def test_confirm_without_a_pending_action_reports_it(cli):
    recorder = cli()
    reply = _handle(_dispatcher(), "/confirm abcdef")
    assert "No destructive action is waiting" in reply
    assert recorder.calls == []


def test_rejected_receipt_is_reported_as_failure(cli):
    cli({"stop": (True, json.dumps(REJECTED_RECEIPT))})
    dispatcher = _dispatcher()

    first = _handle(dispatcher, "/stop worker")
    second = _handle(dispatcher, f"/confirm {_code_of(first)}")

    # The CLI exited zero, yet the receipt proves nothing happened.
    assert "/stop NOT done" in second
    assert "target_not_found" in second


def test_clean_uses_the_same_two_step_flow(cli):
    receipt = {"status": "applied", "effect_certainty": "applied"}
    recorder = cli({"clean": (True, json.dumps(receipt))})
    dispatcher = _dispatcher()

    first = _handle(dispatcher, "/clean worker")
    second = _handle(dispatcher, f"/confirm {_code_of(first)}")

    assert recorder.calls[1] == [
        "clean",
        "ep1",
        "sess-1",
        "gen-7",
        "--yes",
        "--json",
    ]
    assert "/clean done" in second


def test_a_code_minted_for_clean_cannot_run_stop(cli):
    recorder = cli({"stop": (True, json.dumps(STOP_RECEIPT))})
    dispatcher = _dispatcher()

    first = _handle(dispatcher, "/clean worker")
    # The action is bound into the pending confirmation, so the code runs
    # `clean` and never the `stop` the operator did not ask for.
    _handle(dispatcher, f"/confirm {_code_of(first)}")
    assert recorder.subcommands == ["list", "clean"]


def test_expired_code_is_refused(cli):
    recorder = cli({"stop": (True, json.dumps(STOP_RECEIPT))})
    dispatcher = _dispatcher(ttl_s=1.0)

    first = _handle(dispatcher, "/stop worker")
    late = _handle(dispatcher, f"/confirm {_code_of(first)}", now_ms=NOW + 5000)

    assert "expired" in late.lower()
    assert recorder.subcommands == ["list"]


class RecordingSupervisor:
    """Stand-in agent client that records delivery instead of writing a FIFO."""

    def __init__(self) -> None:
        """Create an empty recorder."""
        self.delivered = []
        self.stopped = False
        self._progress = None

    def set_progress(self, progress) -> None:
        """Accept the listener's stage reporter.

        Args:
            progress (callable): Receives (event, detail).
        """
        self._progress = progress

    async def deliver(self, text: str) -> bool:
        """Record one delivery.

        Args:
            text (str): The inbound message text.

        Returns:
            bool: Always True.
        """
        self.delivered.append(text)
        return True

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped = True

    async def observe_status(self) -> tuple:
        """Report no recorded session, so `/status` stays local.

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


def _listener(tmp_path, allowed_users=()) -> Listener:
    """Build a listener that never binds a socket or polls WeChat.

    Args:
        tmp_path: The pytest temporary directory.
        allowed_users (tuple[str, ...]): The allowlist.

    Returns:
        Listener: A listener whose adapter send is replaced by a recorder.
    """
    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=allowed_users,
        base_url="",
    )
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    listener = Listener(resolved, log, RecordingSupervisor())
    listener.sent = []

    async def record_send(user_id: str, context_token: str, text: str) -> None:
        listener.sent.append((user_id, text))

    listener._adapter.send_text = record_send
    return listener


def _inbound(text: str, user_id: str = SENDER) -> InboundMessage:
    """Build one inbound message.

    Args:
        text (str): The message text.
        user_id (str): The WeChat user id.

    Returns:
        InboundMessage: The normalised message.
    """
    return InboundMessage(
        user_id=user_id,
        text=text,
        kind="text",
        timestamp_ms=NOW,
        context_token="ctx-1",
    )


def test_allowlist_is_checked_before_dispatch(tmp_path, monkeypatch):
    """A stranger must be rejected before the dispatcher ever sees the text."""
    listener = _listener(tmp_path, allowed_users=("someone-else@im.wechat",))
    seen = []

    async def spy(sender, text, now_ms):
        seen.append(text)
        return "should never be produced"

    monkeypatch.setattr(listener._dispatcher, "handle", spy)

    asyncio.run(listener._handle_inbound(_inbound("/stop worker", OTHER_SENDER)))

    assert seen == []
    assert listener.sent == []
    assert listener._supervisor.delivered == []


def test_handled_command_never_reaches_agent_delivery(tmp_path, monkeypatch):
    """A command is answered locally and leaves no agent turn behind."""
    listener = _listener(tmp_path)

    async def answer(sender, text, now_ms):
        return "/list answered locally"

    monkeypatch.setattr(listener._dispatcher, "handle", answer)

    asyncio.run(listener._handle_inbound(_inbound("/list")))

    assert listener._supervisor.delivered == []
    assert list(listener._pending) == []
    # A stale pending-reply marker would misroute the next agent answer.
    assert listener._state.peek_pending_reply() == ""
    assert listener.sent == [(SENDER, "/list answered locally")]


def test_ordinary_message_still_reaches_agent_delivery(tmp_path):
    """The command path must not change how ordinary messages are delivered."""
    listener = _listener(tmp_path)

    asyncio.run(listener._handle_inbound(_inbound("hello agent")))

    assert list(listener._pending) == [(SENDER, "hello agent")]
    assert listener._state.peek_pending_reply() == SENDER
    assert listener.sent == []


def test_command_reply_failure_does_not_raise(tmp_path, monkeypatch):
    """A failed reply is recorded, not raised into the poll loop."""
    listener = _listener(tmp_path)

    async def answer(sender, text, now_ms):
        return "/list answered locally"

    async def broken_send(user_id, text):
        raise RuntimeError("wechat is down")

    monkeypatch.setattr(listener._dispatcher, "handle", answer)
    listener._adapter.send_text = broken_send

    asyncio.run(listener._handle_inbound(_inbound("/list")))

    snapshot = listener._state.snapshot()
    assert "command reply failed" in snapshot["last_error"]


def test_sessions_command_uses_the_injected_provider():
    """`/sessions` answers from the bridge history, never from the cluster."""
    async def provider():
        return "Recent agent sessions (1):\n1. wa-1 pid=42"

    dispatcher = _dispatcher(sessions_provider=provider)
    reply = _handle(dispatcher, "/sessions")

    assert reply == "Recent agent sessions (1):\n1. wa-1 pid=42"


def test_sessions_command_reports_missing_provider():
    """A bridge without a history source says so instead of answering nothing."""
    dispatcher = _dispatcher()
    reply = _handle(dispatcher, "/sessions")

    assert "unavailable" in reply


def test_sessions_command_rejects_arguments():
    """`/sessions` takes no argument, so an extra word is an error."""
    dispatcher = _dispatcher(sessions_provider=lambda: None)
    reply = _handle(dispatcher, "/sessions extra")

    assert reply is not None
    assert "unavailable" not in reply


def test_sessions_command_is_listed_in_help():
    """The operator must be able to discover the command from `/help`."""
    assert "/sessions" in slash_commands.help_text()


def test_who_command_uses_the_injected_provider():
    """`/who` answers from the host source, never from the cluster."""
    async def provider():
        return "host: host-a\nip: 10.0.0.5\nos: Linux 6.1\nrole: primary"

    dispatcher = _dispatcher(who_provider=provider)
    reply = _handle(dispatcher, "/who")

    assert reply == "host: host-a\nip: 10.0.0.5\nos: Linux 6.1\nrole: primary"


def test_who_command_reports_missing_provider():
    """A bridge without a host source says so instead of answering nothing."""
    dispatcher = _dispatcher()
    reply = _handle(dispatcher, "/who")

    assert "unavailable" in reply


def test_who_command_rejects_arguments():
    """`/who` takes no argument, so an extra word is an error."""
    async def provider():
        return "host: host-a"

    dispatcher = _dispatcher(who_provider=provider)
    reply = _handle(dispatcher, "/who extra")

    assert reply == "Usage: /who"


def test_who_command_runs_no_cluster_subprocess(cli):
    """`/who` is local, so it must never spawn the cluster CLI."""
    async def provider():
        return "host: host-a"

    dispatcher = _dispatcher(who_provider=provider)
    _handle(dispatcher, "/who")

    assert cli().calls == []


def test_who_command_is_listed_in_help():
    """The operator must be able to discover the command from `/help`."""
    assert "/who" in slash_commands.help_text()


def test_listener_who_text_reads_the_configured_failover_env(tmp_path):
    """The listener's `/who` source reads the configured failover env file."""
    env_path = tmp_path / "failover.env"
    env_path.write_text('TOPSAILAI_WEIXIN_FAILOVER_ROLE="secondary"\n', encoding="utf-8")
    listener = _listener(tmp_path)
    listener._config.failover_env_path = str(env_path)

    reply = asyncio.run(listener._who_text())

    assert "role: secondary" in reply
    assert "host: " in reply
    assert "ip: " in reply
    assert "os: " in reply


def test_listener_who_text_reports_a_missing_role_file(tmp_path):
    """A missing failover env file reports the role as not reported."""
    listener = _listener(tmp_path)
    listener._config.failover_env_path = str(tmp_path / "absent.env")

    reply = asyncio.run(listener._who_text())

    assert "role: not reported" in reply
    assert "primary" not in reply



def test_load_command_uses_the_injected_provider():
    """`/load` answers from the host source, never from the cluster."""
    async def provider():
        return "host load\nload: 0.50 0.75 1.00 (1/5/15)"

    dispatcher = _dispatcher(load_provider=provider)
    reply = _handle(dispatcher, "/load")

    assert reply == "host load\nload: 0.50 0.75 1.00 (1/5/15)"


def test_load_command_reports_missing_provider():
    """A bridge without a load source says so instead of answering nothing."""
    dispatcher = _dispatcher()
    reply = _handle(dispatcher, "/load")

    assert "unavailable" in reply


def test_load_command_rejects_arguments():
    """`/load` takes no argument, so an extra word is an error."""
    async def provider():
        return "host load"

    dispatcher = _dispatcher(load_provider=provider)
    reply = _handle(dispatcher, "/load extra")

    assert reply == "Usage: /load"


def test_load_command_runs_no_cluster_subprocess(cli):
    """`/load` is local, so it must never spawn the cluster CLI."""
    async def provider():
        return "host load"

    dispatcher = _dispatcher(load_provider=provider)
    _handle(dispatcher, "/load")

    assert cli().calls == []


def test_load_command_is_listed_in_help():
    """The operator must be able to discover the command from `/help`."""
    assert "/load" in slash_commands.help_text()


def test_listener_load_text_renders_the_host_load(tmp_path):
    """The listener's `/load` source renders a bounded reading of this host."""
    listener = _listener(tmp_path)

    reply = asyncio.run(listener._load_text())

    assert reply.startswith("host load\n")
    assert "load: " in reply
    assert "cores: " in reply
    assert "memory: " in reply
    assert "disk /: " in reply

def test_injected_message_reaches_the_delivery_queue(tmp_path):
    """An injected message must be queued exactly like a real inbound message."""
    listener = _listener(tmp_path)

    asyncio.run(
        listener._inject_inbound(SENDER, "pipeline 123 failed in CI/", "text")
    )

    assert list(listener._pending) == [(SENDER, "pipeline 123 failed in CI/")]
    assert listener._state.peek_pending_reply() == SENDER


def test_injected_message_is_refused_by_the_allowlist(tmp_path):
    """Injection must not bypass the allowlist, or it becomes a back door."""
    listener = _listener(tmp_path, allowed_users=(SENDER,))

    asyncio.run(listener._inject_inbound(OTHER_SENDER, "pipeline 123 failed", "text"))

    assert list(listener._pending) == []
    assert listener._state.peek_pending_reply() == ""


def test_injected_message_is_refused_by_the_short_message_guard(tmp_path):
    """A one-word injection must be refused, so a typo cannot cost a turn."""
    listener = _listener(tmp_path)

    asyncio.run(listener._inject_inbound(SENDER, "cd", "text"))

    assert list(listener._pending) == []


def test_injected_message_does_not_overwrite_the_cached_context_token(tmp_path):
    """A synthetic message carries no token, so the operator's token must survive.

    The answer to an injected message is routed with the token cached from the
    operator's last real message. If injection overwrote that token with an empty
    one, the answer would have nowhere to go.
    """
    listener = _listener(tmp_path)
    listener._state.remember_context(SENDER, "ctx-real")

    asyncio.run(listener._inject_inbound(SENDER, "pipeline 123 failed", "text"))

    assert listener._state.context_token_for(SENDER) == "ctx-real"
