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

The cache is in memory only, deliberately. A reply is a transport retry buffer,
not durable state: a restart after the channel recovered would replay an answer
whose conversation has already moved on, and the pending-reply marker and the
per-agent digest suppression already cover the same-turn retry. Bounded memory
plus that rule keeps a restart from producing duplicate or stale answers.
'''

from collections import deque

from hint_messages import is_hint_message

DEFAULT_MAX_ENTRIES = 100


class ReplyCache:
    """Bounded FIFO of replies that failed to send, oldest first."""

    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Create an empty cache with the given bound.

        Args:
            max_entries (int): Maximum number of retained replies; a
                non-positive value falls back to the default so an invalid
                configuration can never make the cache unbounded.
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
    the listener both trigger one and they share one cache.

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
            try:
                await send(user_id, text)
            except Exception:
                break
            cache.note_delivered(user_id, text)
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
    flush has just delivered it: the retry already carried that text.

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
    already_cached = (user_id, text) in cache.entries()
    await flush_pending_replies(
        cache,
        send,
        lambda uid: bool(state.context_token_for(uid)),
    )
    if already_cached and (user_id, text) not in cache.entries():
        return
    try:
        await send(user_id, text)
    except Exception:
        state.cache_failed_reply(user_id, text)
        raise
    state.note_reply_delivered(user_id, text)
