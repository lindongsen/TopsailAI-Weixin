'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the WeChat progress reporter.

The reporter is what makes the listener observable from WeChat: the operator
sees that a message arrived, that the agent was started, and whether the message
actually reached the agent. These tests pin the wording, the ordering, the
bounded queue, and the rule that a failed status message never breaks delivery.

Human's rule, 2026-12-17: the leading symbol must convey the actual status —
❌ for rejection/failure/error, ✅ for success/completion, 🔄 for in-progress,
ℹ️ for informational only.
'''

import asyncio

import pytest

from progress import (
    DEFAULT_RECEIPT_WINDOW_S,
    ERROR_PREFIX,
    MAX_PENDING_REPORTS,
    MAX_RECEIPT_KEYS,
    PROGRESS_PREFIX,
    RECEIPT_TEXTS,
    STATUS_PREFIX,
    SUCCESS_PREFIX,
    ProgressReporter,
    format_stage,
)


class RecordingLog:
    """Log sink that keeps every line so tests can assert on failures."""

    def __init__(self) -> None:
        self.lines = []

    def write(self, text: str) -> None:
        """Record one log line.

        Args:
            text (str): The line to record.
        """
        self.lines.append(text)

    def joined(self) -> str:
        """Return every recorded line as one string.

        Returns:
            str: All lines joined by newlines.
        """
        return "\n".join(self.lines)


class RecordingSender:
    """Send callback that records every delivered status message."""

    def __init__(self, fail_for=()) -> None:
        self.sent = []
        self._fail_for = set(fail_for)

    async def __call__(self, user_id: str, text: str) -> None:
        """Record one send, or raise for a text configured to fail.

        Args:
            user_id (str): The conversation the message was sent to.
            text (str): The message text.

        Raises:
            RuntimeError: When the text is configured to fail.
        """
        if text in self._fail_for:
            raise RuntimeError("simulated send failure")
        self.sent.append((user_id, text))


def test_format_stage_renders_the_operator_facing_wording():
    """The wording the operator sees in WeChat is pinned here."""
    assert format_stage("received") == "ℹ️ Message received."
    assert format_stage("delivered") == "✅ Message delivered to the agent."
    assert format_stage("agent_started", "4242") == "🔄 Agent launch submitted for 4242."
    assert (
        format_stage("deliver_failed", "no_reader: nobody is reading")
        == "❌ Message delivery failed: no_reader: nobody is reading"
    )


def test_format_stage_uses_a_fallback_for_an_unknown_event():
    """An unknown event still produces readable text instead of raising."""
    assert format_stage("something_new") == "ℹ️ Status update: something_new"
    assert format_stage("something_new", "why") == "ℹ️ Status update: something_new (why)"


def test_format_stage_reports_a_missing_detail_explicitly():
    """A template that needs a detail must not render an empty bracket."""
    assert format_stage("agent_start_failed") == "❌ Agent start failed: unknown reason"


def test_status_messages_carry_no_status_label():
    """The [Status] label was removed; the emoji and the body must remain."""
    for event in ("received", "delivered", "agent_started", "agent_start_failed"):
        text = format_stage(event, "4242")
        assert "[Status]" not in text, text
        # Every message must start with one of the four status symbols.
        assert text.startswith(("❌ ", "✅ ", "🔄 ", "ℹ️ ")), text
        assert len(text) > 3, text


def test_error_events_use_error_symbol():
    """Rejected/failed/error messages must use ❌, not ℹ️."""
    error_events = (
        "rejected",
        "queue_full",
        "agent_start_failed",
        "agent_died",
        "pipe_timeout",
        "deliver_failed",
        "ac_failed",
        "ac_timeout",
    )
    for event in error_events:
        text = format_stage(event, "detail")
        assert text.startswith(ERROR_PREFIX), f"{event} should use ❌: {text}"


def test_success_events_use_success_symbol():
    """Success/completion messages must use ✅."""
    success_events = ("delivered", "pipe_ready", "ac_completed")
    for event in success_events:
        text = format_stage(event, "detail")
        assert text.startswith(SUCCESS_PREFIX), f"{event} should use ✅: {text}"


def test_progress_events_use_progress_symbol():
    """In-progress/running messages must use 🔄."""
    progress_events = (
        "queued",
        "agent_starting",
        "agent_started",
        "agent_backoff",
        "pipe_waiting",
        "agent_busy",
        "ac_checking",
        "ac_submitted",
        "ac_created",
        "ac_awaiting_confirmation",
        "ac_interactive",
    )
    for event in progress_events:
        text = format_stage(event, "detail")
        assert text.startswith(PROGRESS_PREFIX), f"{event} should use 🔄: {text}"


def test_informational_events_use_info_symbol():
    """Informational-only messages must use ℹ️."""
    info_events = ("received", "ac_unknown")
    for event in info_events:
        text = format_stage(event, "detail")
        assert text.startswith(STATUS_PREFIX), f"{event} should use ℹ️: {text}"


def test_reporter_sends_queued_messages_in_order():
    """Status messages reach WeChat in the order the stages happened."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog(), receipt_window_s=0)

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("delivered"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == [
        ("user-a", "ℹ️ Message received."),
        ("user-a", "🔄 Starting the agent."),
        ("user-a", "✅ Message delivered to the agent."),
    ]


def test_reporter_skips_a_repeated_consecutive_message():
    """A busy agent must not produce a wall of identical status lines."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog())

    async def scenario():
        reporter.start()
        reporter.notify("user-a", "🔄 Agent is busy; the message remains queued.")
        reporter.notify("user-a", "🔄 Agent is busy; the message remains queued.")
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == [("user-a", "🔄 Agent is busy; the message remains queued.")]


def test_reporter_keeps_the_queue_bounded():
    """A flood of status messages must not grow memory without limit."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog())

    for index in range(MAX_PENDING_REPORTS + 25):
        reporter.notify("user-a", f"stage {index}")

    assert len(reporter._queue) == MAX_PENDING_REPORTS
    # The oldest lines are dropped, so the newest state stays visible.
    assert reporter._queue[-1] == ("user-a", f"stage {MAX_PENDING_REPORTS + 24}")


def test_reporter_survives_a_failed_status_message():
    """A failed status message is logged, never raised into the caller."""
    log = RecordingLog()
    sender = RecordingSender(fail_for={"✅ Message delivered to the agent."})
    reporter = ProgressReporter(sender, log, receipt_window_s=0)

    async def scenario():
        reporter.start()
        reporter.notify("user-a", "ℹ️ Message received.")
        reporter.notify("user-a", "✅ Message delivered to the agent.")
        reporter.notify("user-a", "🔄 Agent launch submitted for 1.")
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert ("user-a", "ℹ️ Message received.") in sender.sent
    assert ("user-a", "🔄 Agent launch submitted for 1.") in sender.sent
    assert "progress report to user-a failed" in log.joined()


def test_reporter_is_silent_when_disabled():
    """Disabling progress must not send anything at all."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog(), enabled=False)

    async def scenario():
        reporter.start()
        reporter.notify("user-a", "ℹ️ Message received.")
        await asyncio.sleep(0.1)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == []


def test_reporter_ignores_empty_target_or_text():
    """An empty conversation or text is never queued."""
    reporter = ProgressReporter(RecordingSender(), RecordingLog())

    reporter.notify("", "ℹ️ Message received.")
    reporter.notify("user-a", "")

    assert len(reporter._queue) == 0


def test_reporter_stops_sending_after_stop():
    """A stopped reporter must not accept new work."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog())

    async def scenario():
        reporter.start()
        await reporter.stop()
        reporter.notify("user-a", "ℹ️ Message received.")
        await asyncio.sleep(0.1)

    asyncio.run(scenario())

    assert sender.sent == []


def test_receipt_is_sent_once_inside_the_window():
    """A burst of messages must not repeat the same receipt."""
    sender = RecordingSender()
    now = [1000.0]
    reporter = ProgressReporter(
        sender, RecordingLog(), receipt_window_s=300.0, clock=lambda: now[0]
    )

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-a", format_stage("delivered"))
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("delivered"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    # A non-receipt line sits between the two receipts, so the pre-existing
    # consecutive-duplicate rule cannot mask the throttle: only the window can
    # drop the second receipt.
    assert sender.sent == [
        ("user-a", format_stage("received")),
        ("user-a", format_stage("agent_starting")),
        ("user-a", format_stage("delivered")),
        ("user-a", format_stage("agent_starting")),
    ]


def test_receipt_is_sent_again_after_the_window():
    """Once the window has passed, the receipt is sent again."""
    sender = RecordingSender()
    now = [1000.0]
    reporter = ProgressReporter(
        sender, RecordingLog(), receipt_window_s=300.0, clock=lambda: now[0]
    )

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("received"))
        await asyncio.sleep(0.1)
        now[0] += 301.0
        reporter.notify("user-a", format_stage("received"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == [
        ("user-a", format_stage("received")),
        ("user-a", format_stage("received")),
    ]


def test_other_status_lines_are_never_throttled():
    """Only the two receipts are throttled; every other line keeps its meaning."""
    sender = RecordingSender()
    now = [1000.0]
    reporter = ProgressReporter(
        sender, RecordingLog(), receipt_window_s=300.0, clock=lambda: now[0]
    )

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("delivered"))
        reporter.notify("user-a", format_stage("agent_starting"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == [
        ("user-a", format_stage("agent_starting")),
        ("user-a", format_stage("delivered")),
        ("user-a", format_stage("agent_starting")),
    ]

def test_zero_window_disables_the_throttle():
    """A window of zero sends every receipt, as before the throttle existed."""
    sender = RecordingSender()
    reporter = ProgressReporter(sender, RecordingLog(), receipt_window_s=0)

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("received"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    assert sender.sent == [
        ("user-a", format_stage("received")),
        ("user-a", format_stage("agent_starting")),
        ("user-a", format_stage("received")),
    ]



def test_throttle_is_per_conversation():
    """One conversation's burst must not silence another conversation."""
    sender = RecordingSender()
    now = [1000.0]
    reporter = ProgressReporter(
        sender, RecordingLog(), receipt_window_s=300.0, clock=lambda: now[0]
    )

    async def scenario():
        reporter.start()
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-a", format_stage("agent_starting"))
        reporter.notify("user-a", format_stage("received"))
        reporter.notify("user-b", format_stage("received"))
        await asyncio.sleep(0.2)
        await reporter.stop()

    asyncio.run(scenario())

    # The second user-a receipt is separated by another line, so only the
    # window can drop it; user-b's receipt proves the key includes the
    # conversation.
    assert sender.sent == [
        ("user-a", format_stage("received")),
        ("user-a", format_stage("agent_starting")),
        ("user-b", format_stage("received")),
    ]


def test_receipt_map_is_bounded():
    """Many conversations inside one window must not grow the map without limit."""
    reporter = ProgressReporter(
        RecordingSender(),
        RecordingLog(),
        receipt_window_s=300.0,
        clock=lambda: 1000.0,
    )

    for index in range(MAX_RECEIPT_KEYS + 25):
        reporter.notify(f"user-{index}", format_stage("received"))

    assert len(reporter._receipt_sent_at) == MAX_RECEIPT_KEYS


def test_control_receipt_throttle_is_wired_into_the_listener():
    """Control test: fails when the throttle is removed from the listener.

    The behaviour tests above construct the reporter directly, so they would
    still pass if the listener stopped passing the configured window. This test
    pins the wiring and the default, so removing the throttle fails the suite.
    """
    import os

    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    listener_path = os.path.join(project_dir, "listener", "weixin_listener.py")
    with open(listener_path, "r", encoding="utf-8") as handle:
        source = handle.read()

    assert "receipt_window_s=config.receipt_window_s" in source
    assert DEFAULT_RECEIPT_WINDOW_S == 300.0
    assert format_stage("received") in RECEIPT_TEXTS
    assert format_stage("delivered") in RECEIPT_TEXTS
