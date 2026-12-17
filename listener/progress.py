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
from collections import deque

MAX_PENDING_REPORTS = 50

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


class ProgressReporter:
    """Send bounded, ordered status messages to WeChat conversations."""

    def __init__(self, send, log, enabled: bool = True) -> None:
        """Store the send callback and create the bounded queue.

        Args:
            send: Coroutine taking (user_id, text) that delivers one message.
            log: Bounded log sink exposing write(text).
            enabled (bool): When False, every report is dropped silently.
        """
        self._send = send
        self._log = log
        self._enabled = enabled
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
        of identical lines.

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
        if len(self._queue) >= MAX_PENDING_REPORTS:
            # Dropping the oldest status line keeps the newest state visible
            # instead of letting the queue grow without bound.
            self._queue.popleft()
        self._queue.append((user_id, text))
        self._event.set()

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
