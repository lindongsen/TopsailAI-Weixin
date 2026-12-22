'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Report listener progress back into the WeChat conversation.

The operator cannot see the listener's terminal, so every stage of an inbound
message is echoed back to the conversation that sent it: the message arrived,
the agent was started, the message reached the agent, or the delivery failed.

Two rules keep this safe:

1. Reporting is best effort. A failed status message must never break delivery,
   so every send is wrapped and only logged.
2. Reporting never blocks the poll loop. Status messages go through their own
   bounded queue and a single sender task, so a slow WeChat call cannot stall
   the long poll, and a flood cannot grow memory without limit.
'''

import asyncio
import time
from collections import deque

MAX_PENDING_REPORTS = 50

# The two per-message receipts. The operator sends several messages in a row,
# so these two lines are the ones that flood the conversation; every other
# status line reports a distinct event and is never suppressed.
DEFAULT_RECEIPT_WINDOW_S = 300.0

# Leading symbols convey the actual status of each message.
# Human's rule, 2026-12-17: rejected/failed/error messages use ❌, not ℹ️.
ERROR_PREFIX = "❌ "
SUCCESS_PREFIX = "✅ "
PROGRESS_PREFIX = "🔄 "
STATUS_PREFIX = "ℹ️ "

# Event name -> leading symbol prefix. Events not listed here default to ℹ️.
EVENT_SYMBOL = {
    # Rejection / failure / error
    "rejected": ERROR_PREFIX,
    "queue_full": ERROR_PREFIX,
    "agent_start_failed": ERROR_PREFIX,
    "agent_died": ERROR_PREFIX,
    "pipe_timeout": ERROR_PREFIX,
    "deliver_failed": ERROR_PREFIX,
    "ac_failed": ERROR_PREFIX,
    "ac_timeout": ERROR_PREFIX,
    # Success / completion
    "delivered": SUCCESS_PREFIX,
    "pipe_ready": SUCCESS_PREFIX,
    "ac_completed": SUCCESS_PREFIX,
    # In-progress / running
    "queued": PROGRESS_PREFIX,
    "agent_starting": PROGRESS_PREFIX,
    "agent_started": PROGRESS_PREFIX,
    "agent_backoff": PROGRESS_PREFIX,
    "pipe_waiting": PROGRESS_PREFIX,
    "agent_busy": PROGRESS_PREFIX,
    "ac_checking": PROGRESS_PREFIX,
    "ac_submitted": PROGRESS_PREFIX,
    "ac_created": PROGRESS_PREFIX,
    "ac_awaiting_confirmation": PROGRESS_PREFIX,
    "ac_interactive": PROGRESS_PREFIX,
    # Informational only (received, ac_unknown, and unknown events)
}

# Event name -> English text shown in WeChat. {detail} is filled when the event
# carries a reason, a session identifier, or a byte count.
STAGE_TEXT = {
    "received": "Message received.",
    "rejected": "Message ignored because the sender is not allowlisted.",
    "queue_full": "Message dropped because the delivery queue is full.",
    "queued": "Message queued and waiting for the agent.",
    "agent_starting": "Starting the agent.",
    "agent_started": "Agent launch submitted for {detail}.",
    "agent_start_failed": "Agent start failed: {detail}",
    "agent_backoff": "Agent was started recently; retrying shortly.",
    "agent_died": "Agent exited; starting a replacement.",
    "pipe_waiting": "Waiting for the agent to become ready.",
    "pipe_ready": "Agent is ready.",
    "pipe_timeout": "Agent is not ready; the message remains queued.",
    "agent_busy": "Agent is busy; the message remains queued.",
    "delivered": "Message delivered to the agent.",
    "deliver_failed": "Message delivery failed: {detail}",
    # `/ac` drives a terminal the operator cannot see, so every step is echoed
    # back. Without these lines a slow command looks like a dropped message.
    "ac_checking": "Checking the Agent Cluster terminal.",
    "ac_submitted": "Command submitted to the Agent Cluster terminal.",
    "ac_created": "Agent Cluster terminal was not running; a new one was started.",
    "ac_completed": "Agent Cluster command completed.",
    "ac_failed": "Agent Cluster command failed: {detail}",
    "ac_timeout": (
        "Agent Cluster command did not finish in time; the terminal may still be "
        "running it."
    ),
    "ac_awaiting_confirmation": (
        "Agent Cluster terminal is waiting for a confirmation answer."
    ),
    "ac_interactive": "Agent Cluster terminal is inside an interactive step.",
    "ac_unknown": (
        "Agent Cluster terminal state is unknown; no replacement was started."
    ),
}


def format_stage(event: str, detail: str = "") -> str:
    """Render one marked English progress event for WeChat.

    The leading symbol conveys the actual status: ❌ for rejection/failure/error,
    ✅ for success/completion, 🔄 for in-progress, ℹ️ for informational only.

    Args:
        event (str): The event name emitted by the agent client or listener.
        detail (str): Optional reason, session identifier, or byte count.

    Returns:
        str: Marked English text, including a fallback for an unknown event.
    """
    prefix = EVENT_SYMBOL.get(event, STATUS_PREFIX)
    template = STAGE_TEXT.get(event)
    if template is None:
        body = f"Status update: {event}" + (f" ({detail})" if detail else "")
        return f"{prefix}{body}"
    if "{detail}" in template:
        template = template.replace("{detail}", detail or "unknown reason")
    return f"{prefix}{template}"


# The rendered texts of the two per-message receipts. They are matched by text
# because the reporter receives already-rendered lines; every other status line
# reports a distinct event and is never throttled.
RECEIPT_TEXTS = frozenset(
    (format_stage("received"), format_stage("delivered"))
)

# Hard bound on the throttle map, so a long-running listener cannot grow it
# without limit even if many conversations appear inside one window.
MAX_RECEIPT_KEYS = 200


class ProgressReporter:
    """Send bounded, ordered status messages to WeChat conversations."""

    def __init__(
        self,
        send,
        log,
        enabled: bool = True,
        receipt_window_s: float = DEFAULT_RECEIPT_WINDOW_S,
        clock=None,
    ) -> None:
        """Store the send callback and create the bounded queue.

        Args:
            send: Coroutine taking (user_id, text) that delivers one message.
            log: Bounded log sink exposing write(text).
            enabled (bool): When False, every report is dropped silently.
            receipt_window_s (float): Seconds during which a receipt already
                sent to a conversation is not sent again. Zero disables the
                throttle, so every receipt is sent as before.
            clock (callable, optional): Monotonic time source, injectable so a
                test can advance the window without sleeping.
        """
        self._send = send
        self._log = log
        self._enabled = enabled
        self._receipt_window_s = receipt_window_s
        self._clock = clock or time.monotonic
        self._receipt_sent_at = {}
        self._queue = deque()
        self._event = asyncio.Event()
        self._task = None
        self._stopped = False

    def start(self) -> None:
        """Start the single sender task."""
        if not self._enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop the sender task, dropping anything still queued."""
        self._stopped = True
        self._event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def notify(self, user_id: str, text: str) -> None:
        """Queue one status message without blocking the caller.

        A repeated message for the same conversation is skipped when it is
        already the newest queued item, so a busy agent does not produce a wall
        of identical lines. The two per-message receipts are additionally
        throttled: once one has been sent to a conversation, the same receipt
        is not sent again until the configured window has passed, so a burst of
        messages from the operator does not flood the chat.

        Args:
            user_id (str): The WeChat conversation to report to.
            text (str): The already-rendered status text.
        """
        if not self._enabled or self._stopped:
            return
        if not user_id or not text:
            return
        if self._queue and self._queue[-1] == (user_id, text):
            return
        if self._receipt_suppressed(user_id, text):
            return
        if len(self._queue) >= MAX_PENDING_REPORTS:
            # Dropping the oldest status line keeps the newest state visible
            # instead of letting the queue grow without bound.
            self._queue.popleft()
        self._queue.append((user_id, text))
        self._event.set()

    def _receipt_suppressed(self, user_id: str, text: str) -> bool:
        """Decide whether a receipt is inside its window and must be dropped.

        Only the two per-message receipts are throttled; every other status
        line reports a distinct event and is always queued. A window of zero
        disables the throttle, so every receipt is sent as before.

        Args:
            user_id (str): The WeChat conversation to report to.
            text (str): The already-rendered status text.

        Returns:
            bool: True when the receipt was sent inside the window and must be
            skipped; False when it should be queued (and its time recorded).
        """
        if self._receipt_window_s <= 0 or text not in RECEIPT_TEXTS:
            return False
        key = (user_id, text)
        now = self._clock()
        sent_at = self._receipt_sent_at.get(key)
        if sent_at is not None and now - sent_at < self._receipt_window_s:
            return True
        self._record_receipt(key, now)
        return False

    def _record_receipt(self, key, now: float) -> None:
        """Store the send time of one receipt, keeping the map bounded.

        Args:
            key (tuple): The (user_id, text) pair that identifies the receipt.
            now (float): The monotonic time the receipt was queued.
        """
        if len(self._receipt_sent_at) >= MAX_RECEIPT_KEYS and key not in self._receipt_sent_at:
            # Evict the oldest entry so a long-running listener cannot grow the
            # map without limit even if many conversations appear in one window.
            oldest = min(self._receipt_sent_at, key=self._receipt_sent_at.get)
            del self._receipt_sent_at[oldest]
        self._receipt_sent_at[key] = now

    async def _run(self) -> None:
        """Send queued status messages one at a time, in order."""
        while not self._stopped:
            if not self._queue:
                self._event.clear()
                try:
                    await asyncio.wait_for(self._event.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                continue

            user_id, text = self._queue.popleft()
            try:
                await self._send(user_id, text)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # A status message is a courtesy, never a delivery guarantee.
                self._log.write(
                    f"progress report to {user_id} failed: "
                    f"{type(error).__name__}: {error}"
                )
