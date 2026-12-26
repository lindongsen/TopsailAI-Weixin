'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Hold replies that a transient send failure would otherwise lose.

The WeChat platform intermittently fails a reply with `prepare failed`. The
bridge already reports that failure to the caller, but the message itself was
dropped: the hook exits, the turn ends, and the operator never sees the answer.
The failure is transient, so the answer is still worth sending once the channel
answers again.

This cache is a bounded FIFO of (user id, text) pairs. A failed reply is
appended; the oldest entry is dropped when the bound is exceeded, because the
newest answer is the one the operator is actually waiting for. Delivery is
oldest first: the next reply attempt retries the cache before sending its own
text, so a newer answer can never overtake an older one. A send failure stops
the flush, because the channel is down; an entry whose conversation has no
context token is kept and skipped rather than blocking every other
conversation.

A reply that is delivered by a retry must not be delivered a second time. The
flush removes an entry once its text is delivered, and a reply whose text was
already cached is not sent again after the flush carried it.

Two further duplicate paths exist because the bridge serves one asyncio task per
connection and the listener shares the same cache:

- a retry that arrives after the flush already carried the text sees an empty
  cache, so the cache keeps a bounded record of recently flushed texts for a
  short window and refuses to send one again;
- a reply that arrives while a flush is sending the same text, or two callers
  that send the same text at once, would both pass the cache check. A text is
  therefore claimed before it is sent and released afterwards, so a second
  caller sees it in flight and does not send it.

The window bounds the flushed record so it cannot grow without limit; zero
disables the record and restores the post-flush duplicate.

The cache is in memory only, deliberately. A reply is a transport retry buffer,
not durable state: a restart after the channel recovered would replay an answer
whose conversation has already moved on, and the pending-reply marker and the
per-agent digest suppression already cover the same-turn retry. Bounded memory
plus that rule keeps a restart from producing duplicate or stale answers.
'''

import time
from collections import OrderedDict, deque

from hint_messages import is_hint_message

DEFAULT_MAX_ENTRIES = 100
# Seconds during which a text delivered by a flush is not sent again. The
# default covers a retry that arrives minutes after the flush carried the text;
# zero disables the record.
DEFAULT_DEDUPE_WINDOW_S = 300.0
# Bound of the flushed record, so a burst of distinct texts inside one window
# cannot grow it without limit. The oldest entry is dropped beyond it.
MAX_FLUSHED_RECORDS = 200


class ReplyCache:
    """Bounded FIFO of replies that failed to send, oldest first."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        dedupe_window_s: float = DEFAULT_DEDUPE_WINDOW_S,
        clock=None,
    ) -> None:
        """Create an empty cache with the given bound.

        Args:
            max_entries (int): Maximum number of retained replies; a
                non-positive value falls back to the default so an invalid
                configuration can never make the cache unbounded.
            dedupe_window_s (float): Seconds during which a text delivered by a
                flush is not sent again. Zero disables the record; a negative
                value falls back to the default.
            clock (callable, optional): Monotonic time source, injectable so a
                test can advance the window without sleeping.
        """
        self._max_entries = (
            max_entries if max_entries > 0 else DEFAULT_MAX_ENTRIES
        )
        self._entries: deque = deque()
        self._dropped = 0
        # One flush at a time. Both the bridge and the listener retry cached
        # replies after a successful send, and they share one cache, so the
        # guard belongs here: two overlapping flushes would deliver the same
        # entry twice.
        self._flushing = False
        self._dedupe_window_s = (
            dedupe_window_s if dedupe_window_s >= 0 else DEFAULT_DEDUPE_WINDOW_S
        )
        self._clock = clock or time.monotonic
        # Texts currently being sent, so a second caller that sends the same
        # text at the same time does not send it again.
        self._in_flight: set = set()
        # Texts a flush delivered, oldest first, with the time of delivery.
        self._flushed: OrderedDict = OrderedDict()

    def add(self, user_id: str, text: str) -> int:
        """Append one failed reply, dropping the oldest entry when full.

        An identical (user id, text) pair already cached is not queued twice:
        the same failed message reported twice is one message to resend.

        A hint or notification message is not cached at all: a status line, a
        tool-call notice, a summary notice, or an input-needed notice reports a
        stage rather than an answer, and replaying it after the channel recovers
        would only re-deliver stale noise. Only body content is kept.

        Args:
            user_id (str): The WeChat user the reply was addressed to.
            text (str): The reply text that could not be sent.

        Returns:
            int: How many oldest entries were dropped to make room; zero when
                the reply fit, was invalid, was a hint message, or was already
                cached.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            return 0
        if not isinstance(text, str) or not text.strip():
            return 0
        if is_hint_message(text):
            return 0
        if (user_id, text) in self._entries:
            return 0
        self._entries.append((user_id, text))
        dropped = 0
        while len(self._entries) > self._max_entries:
            self._entries.popleft()
            dropped += 1
        self._dropped += dropped
        return dropped

    def note_delivered(self, user_id: str, text: str) -> bool:
        """Drop a cached entry whose text was just delivered by a retry.

        A retry of the same reply proves the channel works and carries the same
        text, so leaving the entry cached would make the flush send it a second
        time.

        Args:
            user_id (str): The WeChat user the reply was addressed to.
            text (str): The reply text that was just delivered.

        Returns:
            bool: True when a matching cached entry was removed.
        """
        if not isinstance(user_id, str) or not isinstance(text, str):
            return False
        remaining = [
            entry for entry in self._entries if entry != (user_id, text)
        ]
        removed = len(remaining) != len(self._entries)
        if removed:
            self._entries = deque(remaining)
        return removed

    def claim(self, user_id: str, text: str) -> bool:
        """Reserve one text for sending, or report that it is already handled.

        The bridge serves one asyncio task per connection and the listener
        shares the same cache, so two callers can send the same text at the
        same time. A text is claimed before the send and released afterwards,
        so the second caller sees it in flight and does not send it again. A
        text a flush delivered inside the dedupe window is refused too, because
        the retry that arrives after the flush would otherwise send it twice.

        Args:
            user_id (str): The WeChat user the reply is addressed to.
            text (str): The reply text.

        Returns:
            bool: True when the caller now owns the send; False when the text
                is already in flight or was delivered by a flush inside the
                dedupe window.
        """
        key = (user_id, text)
        if key in self._in_flight:
            return False
        if self.was_flushed(user_id, text):
            return False
        self._in_flight.add(key)
        return True

    def release(self, user_id: str, text: str) -> None:
        """Release a claim taken by `claim`.

        Args:
            user_id (str): The WeChat user the reply is addressed to.
            text (str): The reply text.
        """
        self._in_flight.discard((user_id, text))

    def note_flushed(self, user_id: str, text: str) -> None:
        """Record that a flush delivered one text, for the dedupe window.

        The record is bounded and time-limited: an entry older than the window
        is dropped on the next access, and the oldest entry is dropped when the
        bound is exceeded, so a burst of distinct texts cannot grow it without
        limit. A window of zero disables the record.

        Args:
            user_id (str): The WeChat user the reply was addressed to.
            text (str): The reply text that was just delivered.
        """
        if self._dedupe_window_s <= 0:
            return
        key = (user_id, text)
        self._prune_flushed()
        self._flushed.pop(key, None)
        self._flushed[key] = self._clock()
        while len(self._flushed) > MAX_FLUSHED_RECORDS:
            self._flushed.popitem(last=False)

    def was_flushed(self, user_id: str, text: str) -> bool:
        """Report whether a flush delivered this text inside the window.

        Args:
            user_id (str): The WeChat user the reply was addressed to.
            text (str): The reply text.

        Returns:
            bool: True when the text was delivered by a flush and the dedupe
                window has not expired.
        """
        if self._dedupe_window_s <= 0:
            return False
        self._prune_flushed()
        return (user_id, text) in self._flushed

    def _prune_flushed(self) -> None:
        """Drop flushed records whose dedupe window has expired."""
        if not self._flushed:
            return
        now = self._clock()
        while self._flushed:
            key, delivered_at = next(iter(self._flushed.items()))
            if now - delivered_at < self._dedupe_window_s:
                break
            self._flushed.popitem(last=False)

    def first(self) -> tuple[str, str] | None:
        """Return the oldest cached reply without removing it.

        Returns:
            tuple[str, str] | None: The (user id, text) pair, or None when the
                cache is empty.
        """
        if not self._entries:
            return None
        return self._entries[0]

    def pop_first(self) -> tuple[str, str] | None:
        """Remove and return the oldest cached reply.

        Returns:
            tuple[str, str] | None: The (user id, text) pair, or None when the
                cache is empty.
        """
        if not self._entries:
            return None
        return self._entries.popleft()

    def entries(self) -> list[tuple[str, str]]:
        """Return the cached replies, oldest first.

        Returns:
            list[tuple[str, str]]: A snapshot, so a caller cannot mutate the
                cache through it.
        """
        return list(self._entries)

    def count(self) -> int:
        """Return how many replies are cached.

        Returns:
            int: The number of retained replies.
        """
        return len(self._entries)

    def dropped(self) -> int:
        """Return how many replies have been dropped by the bound so far.

        Returns:
            int: Cumulative number of dropped oldest entries.
        """
        return self._dropped

    def is_flushing(self) -> bool:
        """Report whether a flush is currently running.

        Returns:
            bool: True while one caller is retrying cached replies.
        """
        return self._flushing


async def flush_pending_replies(cache, send, has_token) -> int:
    """Retry cached replies in order until one fails or the cache is empty.

    Delivery is oldest first. An entry whose conversation has no context token
    cannot be reached, so it is kept and skipped rather than blocking every
    other conversation. A send failure stops the flush: the channel is down, so
    the remaining entries stay in order for the next attempt.

    The flush is skipped while another flush is running, because the bridge and
    the listener both trigger one and they share one cache. Each entry is
    claimed before it is sent, so a reply that arrives while the flush is
    sending the same text cannot send it a second time, and a delivered entry
    is recorded as flushed so a retry that arrives afterwards is suppressed.

    Args:
        cache (ReplyCache): The shared failed-reply cache.
        send: Coroutine that sends one text to one user; raises on failure.
        has_token: Callable returning whether a conversation has a context
            token. A conversation without one cannot be reached, so its entry
            is retained and skipped.

    Returns:
        int: How many cached replies were delivered.
    """
    if cache.is_flushing():
        return 0
    cache._flushing = True
    delivered = 0
    try:
        for user_id, text in cache.entries():
            if not has_token(user_id):
                continue
            # A concurrent caller may have delivered this entry and removed it
            # while the flush was sending an earlier one, so the snapshot is
            # re-checked before the send: sending it again would duplicate it.
            if (user_id, text) not in cache.entries():
                continue
            if not cache.claim(user_id, text):
                continue
            try:
                await send(user_id, text)
            except Exception:
                cache.release(user_id, text)
                break
            cache.note_delivered(user_id, text)
            cache.note_flushed(user_id, text)
            cache.release(user_id, text)
            delivered += 1
    finally:
        cache._flushing = False
    return delivered


async def deliver_or_cache(state, send, user_id: str, text: str) -> None:
    """Send one reply, caching it on failure and retrying the cache first.

    A failed send is kept in the bounded cache instead of being lost, so a
    later attempt can still deliver it. The next reply attempt is the recovery
    trigger: the cached replies are retried first, oldest first, so a newer
    answer can never overtake an older one.

    A reply whose text is already cached is not sent a second time when the
    flush has just delivered it: the retry already carried that text. The same
    claim covers a reply that arrives while a flush is sending the same text and
    two callers that send the same text at once, so only one of them sends it.

    Args:
        state (ListenerState): Shared state holding the cache and the context
            tokens.
        send: Coroutine that sends one text to one user; raises on failure.
        user_id (str): The WeChat user the reply was addressed to.
        text (str): The reply text.

    Raises:
        Exception: The send failure, re-raised so the caller still reports it.
    """
    cache = state.reply_cache()
    await flush_pending_replies(
        cache,
        send,
        lambda uid: bool(state.context_token_for(uid)),
    )
    if not cache.claim(user_id, text):
        return
    try:
        await send(user_id, text)
    except Exception:
        state.cache_failed_reply(user_id, text)
        cache.release(user_id, text)
        raise
    state.note_reply_delivered(user_id, text)
    cache.release(user_id, text)
