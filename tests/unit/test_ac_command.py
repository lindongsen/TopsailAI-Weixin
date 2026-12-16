'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Unit tests for the `/ac` seam and its dispatch branch.

Three properties are asserted here because each one silently destroys the
feature when it breaks:

1. The raw tail survives parsing. `/ac` forwards operator text to a REPL, so
   collapsing whitespace or re-splitting it would change the command that runs.
2. One command at a time. A REPL reads the next line as the answer to whatever
   it is doing, so overlapping commands would corrupt each other.
3. A failure never renders as empty success. A command that never ran must not
   look like a command that ran and produced nothing.

The terminal driver is replaced by a recorder, so these tests prove what the
bridge would do without needing tmux or a live cluster.
'''

import asyncio

import pytest

import slash_commands
from ac_command import AcCommandService
from ac_terminal import (
    AcResult,
    TERMINAL_AWAITING_CONFIRMATION,
    TERMINAL_INTERACTIVE,
    TERMINAL_READY,
    TERMINAL_UNKNOWN,
)
from command_dispatch import CommandDispatcher
from confirmations import ConfirmationStore

SENDER = "human-user@im.wechat"
NOW = 1_795_582_800_000


def _dispatcher(terminal_provider=None):
    """Build a dispatcher with the cluster CLI replaced by a recorder.

    Args:
        terminal_provider: Optional coroutine taking (sender, raw_tail).

    Returns:
        CommandDispatcher: A dispatcher that never touches a live cluster.
    """
    return CommandDispatcher(
        binary_path="/opt/agent-cluster/bin/agent-cluster-cli",
        timeout_s=5.0,
        confirmations=ConfirmationStore(ttl_ms=5000),
        status_provider=None,
        sessions_provider=None,
        ttl_s=5.0,
        terminal_provider=terminal_provider,
    )


def _service(notify=None, log=None):
    """Build a service whose driver is never resolved.

    Args:
        notify: Optional callable taking (sender, event, detail).
        log: Optional log sink.

    Returns:
        AcCommandService: A service bound to placeholder boundary values.
    """
    return AcCommandService(
        cli_name="topsailai2",
        tmux_name="tmux",
        socket_path="/tmp/ac-test.sock",
        state_path="/tmp/ac-test.json",
        timeout_s=1.0,
        max_output_chars=100,
        history_limit=100,
        notify=notify,
        log=log,
    )


def test_ac_is_registered_as_a_terminal_command():
    """`/ac` must be a raw-tail terminal command, not an argv command."""
    spec = slash_commands.REGISTRY["ac"]
    assert spec.kind == slash_commands.KIND_TERMINAL
    assert spec.keeps_raw_tail is True
    assert spec.build_argv is None


def test_raw_tail_preserves_internal_whitespace():
    """Only the separator is removed, so the REPL receives the typed text."""
    parsed = slash_commands.parse_command("/ac ! ls -la  /tmp")
    assert parsed.raw_tail == "! ls -la  /tmp"


def test_raw_tail_keeps_stop_arguments():
    """`stop` must reach the REPL with its arguments intact."""
    parsed = slash_commands.parse_command("/ac   stop  wa-1")
    assert parsed.raw_tail == "stop  wa-1"


def test_raw_tail_is_empty_for_other_commands():
    """A non-terminal command must not populate the raw tail."""
    assert slash_commands.parse_command("/list").raw_tail == ""


def test_terminal_dispatch_forwards_sender_and_tail():
    """The provider receives the sender and the exact raw tail."""
    seen = []

    async def provider(sender, raw_tail):
        seen.append((sender, raw_tail))
        return "stub output"

    reply = asyncio.run(
        _dispatcher(provider).handle(SENDER, "/ac ! ls -la  /tmp", NOW)
    )
    assert reply == "stub output"
    assert seen == [(SENDER, "! ls -la  /tmp")]


def test_missing_provider_answers_explicitly():
    """Without a driver the operator is told, never left with silence."""
    reply = asyncio.run(_dispatcher().handle(SENDER, "/ac list", NOW))
    assert "no terminal driver" in reply


def test_commands_are_serialised():
    """A second command must not start before the first one finishes."""
    order = []

    async def provider(sender, raw_tail):
        order.append(f"start:{raw_tail}")
        await asyncio.sleep(0.05)
        order.append(f"end:{raw_tail}")
        return raw_tail

    service = _service()
    service._build = lambda: _StubTerminal(order)

    async def run_both():
        return await asyncio.gather(
            service.run(SENDER, "first"),
            service.run(SENDER, "second"),
        )

    asyncio.run(run_both())
    assert order == [
        "start:first",
        "end:first",
        "start:second",
        "end:second",
    ]


class _StubTerminal:
    """Record one command and return a successful result."""

    def __init__(self, order):
        """Store the shared ordering recorder.

        Args:
            order (list): Append-only record of command boundaries.
        """
        self._order = order

    def run(self, raw_tail):
        """Record the command and report success.

        Args:
            raw_tail (str): The operator text.

        Returns:
            AcResult: A successful result carrying the tail as output.
        """
        self._order.append(f"start:{raw_tail}")
        self._order.append(f"end:{raw_tail}")
        return AcResult(ok=True, output=raw_tail)


def _outcome_events(result):
    """Collect the events reported for one outcome.

    Args:
        result (AcResult): The outcome to report.

    Returns:
        list: Event names in reporting order.
    """
    events = []
    service = _service(notify=lambda sender, event, detail="": events.append(event))
    service._report_outcome(SENDER, result)
    return events


def test_created_is_reported():
    """A recreated terminal is announced, because the operator cannot see it."""
    assert "ac_created" in _outcome_events(AcResult(ok=True, created=True))


def test_timeout_is_reported_and_stops_further_claims():
    """A timeout means the REPL may still be working, so nothing else is claimed."""
    events = _outcome_events(AcResult(ok=False, timed_out=True, error="slow"))
    assert events == ["ac_timeout"]


def test_awaiting_confirmation_is_reported():
    """A confirmation prompt must be surfaced, not consumed silently."""
    events = _outcome_events(
        AcResult(ok=False, terminal_state=TERMINAL_AWAITING_CONFIRMATION)
    )
    assert events == ["ac_awaiting_confirmation"]


def test_interactive_is_reported():
    """An interactive step is reported so the next command is not pasted into it."""
    events = _outcome_events(AcResult(ok=False, terminal_state=TERMINAL_INTERACTIVE))
    assert events == ["ac_interactive"]


def test_unknown_state_is_reported():
    """An unobservable terminal is reported as unknown, never as absent."""
    events = _outcome_events(AcResult(ok=False, terminal_state=TERMINAL_UNKNOWN))
    assert events == ["ac_unknown"]


def test_success_is_reported():
    """A completed command is reported as completed."""
    events = _outcome_events(AcResult(ok=True, terminal_state=TERMINAL_READY))
    assert events == ["ac_completed"]


def test_failure_is_reported_with_its_reason():
    """A failure carries its reason into the status line."""
    details = []
    service = _service(
        notify=lambda sender, event, detail="": details.append((event, detail))
    )
    service._report_outcome(SENDER, AcResult(ok=False, error="pane gone"))
    assert details == [("ac_failed", "pane gone")]


def test_failure_renders_as_failure():
    """A failed command must never render as an empty successful reply."""
    rendered = _service()._render(AcResult(ok=False, error="pane gone"))
    assert rendered == "/ac failed: pane gone"


def test_empty_output_is_stated_explicitly():
    """A successful command with no visible text says so instead of replying blank."""
    assert _service()._render(AcResult(ok=True, output="   ")) == (
        "/ac returned no output."
    )


def test_successful_output_is_returned_trimmed():
    """Visible text is returned without the terminal's trailing blank lines."""
    assert _service()._render(AcResult(ok=True, output="  hello\n\n")) == "hello"


def test_reporting_failure_does_not_break_the_command():
    """A broken status channel must not turn a completed command into a failure."""

    def broken_notify(sender, event, detail=""):
        raise RuntimeError("wechat down")

    service = _service(notify=broken_notify)
    service._report(SENDER, "ac_checking")
