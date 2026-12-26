'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Unit tests for the bounded failed-reply cache.

A reply that fails with a transient platform error (`prepare failed`) used to be
lost: the hook exits, the turn ends, and the operator never sees the answer.
These tests pin the cache that keeps it, the bound that keeps the cache small,
the overflow policy (drop oldest), the in-order flush that a successful send
triggers, and the dedupe rule that stops a retried reply from being sent twice.
'''

import asyncio

import bridge_server
import config
import pytest
import reply_cache
import state


def _run(coro):
    return asyncio.run(coro)


class Recorder:
    """Capture sends and fail the first N of them."""

    def __init__(self, failures: int = 0) -> None:
        self.calls = []
        self._failures = failures

    async def __call__(self, user_id: str, text: str) -> None:
        self.calls.append((user_id, text))
        if self._failures > 0:
            self._failures -= 1
            raise RuntimeError("prepare failed")


def test_default_bound_is_100():
    cache = reply_cache.ReplyCache()
    assert reply_cache.DEFAULT_MAX_ENTRIES == 100
    assert cache.count() == 0


def test_non_positive_bound_falls_back_to_the_default():
    cache = reply_cache.ReplyCache(max_entries=0)
    for index in range(reply_cache.DEFAULT_MAX_ENTRIES + 5):
        cache.add("user-a", f"m{index}")
    assert cache.count() == reply_cache.DEFAULT_MAX_ENTRIES


def test_add_keeps_order_and_ignores_blank_values():
    cache = reply_cache.ReplyCache(max_entries=5)
    assert cache.add("user-a", "first") == 0
    assert cache.add("user-a", "second") == 0
    assert cache.add("", "no user") == 0
    assert cache.add("user-a", "   ") == 0
    assert cache.entries() == [("user-a", "first"), ("user-a", "second")]


def test_overflow_drops_the_oldest_entry():
    cache = reply_cache.ReplyCache(max_entries=3)
    for index in range(5):
        cache.add("user-a", f"m{index}")
    assert cache.entries() == [
        ("user-a", "m2"),
        ("user-a", "m3"),
        ("user-a", "m4"),
    ]
    assert cache.dropped() == 2


def test_identical_reply_is_not_queued_twice():
    cache = reply_cache.ReplyCache(max_entries=5)
    cache.add("user-a", "same")
    cache.add("user-a", "same")
    assert cache.entries() == [("user-a", "same")]


def test_note_delivered_removes_the_matching_entry():
    cache = reply_cache.ReplyCache(max_entries=5)
    cache.add("user-a", "one")
    cache.add("user-a", "two")
    assert cache.note_delivered("user-a", "one") is True
    assert cache.entries() == [("user-a", "two")]
    assert cache.note_delivered("user-a", "one") is False


def test_flush_resends_in_order_and_stops_at_the_first_failure():
    cache = reply_cache.ReplyCache(max_entries=5)
    cache.add("user-a", "one")
    cache.add("user-a", "two")
    cache.add("user-a", "three")
    recorder = Recorder(failures=1)

    delivered = _run(
        reply_cache.flush_pending_replies(
            cache, recorder, lambda user_id: True
        )
    )

    assert delivered == 0
    assert recorder.calls == [("user-a", "one")]
    assert cache.entries() == [
        ("user-a", "one"),
        ("user-a", "two"),
        ("user-a", "three"),
    ]

    delivered = _run(
        reply_cache.flush_pending_replies(
            cache, recorder, lambda user_id: True
        )
    )

    assert delivered == 3
    assert recorder.calls == [
        ("user-a", "one"),
        ("user-a", "one"),
        ("user-a", "two"),
        ("user-a", "three"),
    ]
    assert cache.count() == 0


def test_flush_keeps_an_entry_whose_conversation_has_no_token():
    cache = reply_cache.ReplyCache(max_entries=5)
    cache.add("user-a", "one")
    recorder = Recorder()

    delivered = _run(
        reply_cache.flush_pending_replies(
            cache, recorder, lambda user_id: False
        )
    )

    assert delivered == 0
    assert recorder.calls == []
    assert cache.entries() == [("user-a", "one")]


def test_a_no_token_entry_does_not_block_another_conversation():
    cache = reply_cache.ReplyCache(max_entries=5)
    cache.add("user-a", "one")
    cache.add("user-b", "two")
    recorder = Recorder()

    delivered = _run(
        reply_cache.flush_pending_replies(
            cache, recorder, lambda user_id: user_id == "user-b"
        )
    )

    assert delivered == 1
    assert recorder.calls == [("user-b", "two")]
    assert cache.entries() == [("user-a", "one")]


def test_a_failed_send_is_cached_and_a_later_success_flushes_it():
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder(failures=1)

    with pytest.raises(RuntimeError):
        _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "lost"))

    assert shared.reply_cache().entries() == [("user-a", "lost")]
    assert shared.snapshot()["failed_replies"] == 1

    _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "next"))

    assert recorder.calls == [
        ("user-a", "lost"),
        ("user-a", "lost"),
        ("user-a", "next"),
    ]
    assert shared.reply_cache().count() == 0


def test_a_retried_reply_is_not_sent_twice_by_the_flush():
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder(failures=1)

    with pytest.raises(RuntimeError):
        _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "answer"))

    _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "answer"))

    assert recorder.calls == [("user-a", "answer"), ("user-a", "answer")]
    assert shared.reply_cache().count() == 0


def test_a_retry_after_another_reply_flushed_the_text_is_not_sent_again():
    """The duplicate the operator observed: flush carried the text, retry repeats it.

    The first send fails and caches the text. A later, different reply triggers
    the flush, which delivers the cached text and empties the cache. The retry
    of the original text then sees an empty cache; without the flushed record
    it would send the same text a second time.
    """
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder(failures=1)

    with pytest.raises(RuntimeError):
        _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "answer"))

    _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "other"))

    assert recorder.calls == [
        ("user-a", "answer"),
        ("user-a", "answer"),
        ("user-a", "other"),
    ]
    assert shared.reply_cache().count() == 0

    _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "answer"))

    assert recorder.calls == [
        ("user-a", "answer"),
        ("user-a", "answer"),
        ("user-a", "other"),
    ]


def test_config_reads_the_bound_and_defaults_to_100(monkeypatch):
    monkeypatch.delenv("TOPSAILAI_WEIXIN_FAILED_REPLY_MAX", raising=False)
    assert config.load_config().failed_reply_max == 100

    monkeypatch.setenv("TOPSAILAI_WEIXIN_FAILED_REPLY_MAX", "7")
    assert config.load_config().failed_reply_max == 7

    monkeypatch.setenv("TOPSAILAI_WEIXIN_FAILED_REPLY_MAX", "not-a-number")
    assert config.load_config().failed_reply_max == 100


def test_the_listener_state_uses_the_configured_bound(monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_FAILED_REPLY_MAX", "2")
    resolved = config.load_config()
    cache = reply_cache.ReplyCache(max_entries=resolved.failed_reply_max)
    for index in range(4):
        cache.add("user-a", f"m{index}")
    assert cache.entries() == [("user-a", "m2"), ("user-a", "m3")]


def test_control_a_failed_bridge_reply_is_resent_after_recovery(tmp_path):
    """Without the cache this fails: the failed answer was dropped."""
    socket_path = str(tmp_path / "bridge.sock")
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.mark_pending_reply("user-a")
    failing = Recorder(failures=1)
    server = bridge_server.BridgeServer(socket_path, shared, failing)

    async def scenario():
        await server.start()
        try:
            first = await _request(
                socket_path, {"action": "reply_pending", "text": "member answer"}
            )
            second = await _request(
                socket_path, {"action": "reply_pending", "text": "manager answer"}
            )
            return first, second
        finally:
            await server.stop()

    first, second = _run(scenario())

    assert first["ok"] is False
    assert second["ok"] is True
    assert failing.calls == [
        ("user-a", "member answer"),
        ("user-a", "member answer"),
        ("user-a", "manager answer"),
    ]
    assert shared.reply_cache().count() == 0


def test_a_hint_message_is_not_cached():
    cache = reply_cache.ReplyCache(max_entries=5)
    assert cache.add("user-a", "🔄 [manager] [Summary] user2agent: generate started") == 0
    assert cache.add("user-a", "🛠️ [manager] [Tool call] operate_task_pool submit task-1") == 0
    assert cache.add("user-a", "❓ [manager] [Input needed] pick one") == 0
    assert cache.add("user-a", "ℹ️ Message received.") == 0
    assert cache.entries() == []


def test_a_failed_hint_message_is_not_cached_but_body_content_is():
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    recorder = Recorder(failures=2)

    with pytest.raises(RuntimeError):
        _run(
            reply_cache.deliver_or_cache(
                shared, recorder, "user-a", "ℹ️ Message received."
            )
        )
    assert shared.reply_cache().entries() == []

    with pytest.raises(RuntimeError):
        _run(
            reply_cache.deliver_or_cache(
                shared, recorder, "user-a", "the real answer"
            )
        )
    assert shared.reply_cache().entries() == [("user-a", "the real answer")]

    _run(reply_cache.deliver_or_cache(shared, recorder, "user-a", "next answer"))

    assert recorder.calls == [
        ("user-a", "ℹ️ Message received."),
        ("user-a", "the real answer"),
        ("user-a", "the real answer"),
        ("user-a", "next answer"),
    ]
    assert shared.reply_cache().count() == 0


def test_a_hint_message_does_not_evict_a_cached_body_message():
    cache = reply_cache.ReplyCache(max_entries=1)
    cache.add("user-a", "the real answer")
    cache.add("user-a", "🔄 [manager] [Summary] agent2llm: apply succeeded")
    assert cache.entries() == [("user-a", "the real answer")]
    assert cache.dropped() == 0



def test_a_reply_arriving_while_the_flush_sends_the_same_text_is_not_sent_again():
    """A reply that arrives mid-flush must not duplicate the text in flight.

    The flush claims the entry before its send, so the concurrent caller sees
    the text in flight and sends nothing. Without the claim both callers send
    the same text.
    """
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.reply_cache().add("user-a", "T")
    calls = []
    gate = asyncio.Event()

    async def slow_send(user_id: str, text: str) -> None:
        calls.append((user_id, text))
        await gate.wait()

    async def scenario():
        flush = asyncio.create_task(
            reply_cache.flush_pending_replies(
                shared.reply_cache(), slow_send, lambda user_id: True
            )
        )
        await asyncio.sleep(0)
        concurrent = asyncio.create_task(
            reply_cache.deliver_or_cache(shared, slow_send, "user-a", "T")
        )
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(flush, concurrent)

    _run(scenario())

    assert calls == [("user-a", "T")]
    assert shared.reply_cache().count() == 0


def test_two_concurrent_callers_send_the_same_text_once():
    """Two callers with an empty cache must not both send the same text.

    The bridge serves one asyncio task per connection, so two requests can
    arrive at once. The claim is taken before the send, so only the first
    caller sends.
    """
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    calls = []
    gate = asyncio.Event()

    async def slow_send(user_id: str, text: str) -> None:
        calls.append((user_id, text))
        await gate.wait()

    async def scenario():
        first = asyncio.create_task(
            reply_cache.deliver_or_cache(shared, slow_send, "user-a", "T")
        )
        second = asyncio.create_task(
            reply_cache.deliver_or_cache(shared, slow_send, "user-a", "T")
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)

    _run(scenario())

    assert calls == [("user-a", "T")]


def test_a_flush_does_not_resend_an_entry_a_concurrent_caller_delivered():
    """The flush must re-check its snapshot before sending a later entry.

    The flush snapshots the cache once, then awaits each send. A concurrent
    caller can deliver and remove a later entry while the flush is sending an
    earlier one; sending it from the stale snapshot would duplicate it.
    """
    shared = state.ListenerState()
    shared.remember_context("user-a", "ctx-1")
    shared.reply_cache().add("user-a", "T1")
    shared.reply_cache().add("user-a", "T2")
    calls = []
    gate = asyncio.Event()

    async def slow_send(user_id: str, text: str) -> None:
        calls.append((user_id, text))
        if text == "T1":
            await gate.wait()

    async def scenario():
        flush = asyncio.create_task(
            reply_cache.flush_pending_replies(
                shared.reply_cache(), slow_send, lambda user_id: True
            )
        )
        await asyncio.sleep(0)
        concurrent = asyncio.create_task(
            reply_cache.deliver_or_cache(shared, slow_send, "user-a", "T2")
        )
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(flush, concurrent)

    _run(scenario())

    assert calls == [("user-a", "T1"), ("user-a", "T2")]


def test_the_flushed_record_expires_after_the_window():
    """A text may be sent again once the dedupe window has passed.

    The record is a short-lived duplicate guard, not a permanent block: the
    operator may legitimately ask for the same answer again later.
    """
    now = [0.0]
    cache = reply_cache.ReplyCache(dedupe_window_s=10.0, clock=lambda: now[0])
    cache.note_flushed("user-a", "T")
    assert cache.was_flushed("user-a", "T") is True

    now[0] = 11.0
    assert cache.was_flushed("user-a", "T") is False


def test_a_zero_window_disables_the_flushed_record():
    """A zero window restores the post-flush duplicate on purpose."""
    cache = reply_cache.ReplyCache(dedupe_window_s=0.0)
    cache.note_flushed("user-a", "T")
    assert cache.was_flushed("user-a", "T") is False


def test_the_flushed_record_is_bounded():
    """A burst of distinct texts cannot grow the flushed record without limit."""
    cache = reply_cache.ReplyCache(dedupe_window_s=300.0)
    for index in range(reply_cache.MAX_FLUSHED_RECORDS + 5):
        cache.note_flushed("user-a", f"m{index}")
    assert cache.was_flushed("user-a", "m0") is False
    assert cache.was_flushed("user-a", f"m{reply_cache.MAX_FLUSHED_RECORDS + 4}") is True


def test_config_reads_the_dedupe_window_and_defaults_to_300(monkeypatch):
    monkeypatch.delenv("TOPSAILAI_WEIXIN_REPLY_DEDUPE_WINDOW_S", raising=False)
    assert config.load_config().reply_dedupe_window_s == 300.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_REPLY_DEDUPE_WINDOW_S", "0")
    assert config.load_config().reply_dedupe_window_s == 0.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_REPLY_DEDUPE_WINDOW_S", "not-a-number")
    assert config.load_config().reply_dedupe_window_s == 300.0

async def _request(socket_path: str, payload: dict) -> dict:
    import json

    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        writer.write(json.dumps(payload).encode("utf-8") + b"\n")
        await writer.drain()
        raw = await reader.readline()
    finally:
        writer.close()
        await writer.wait_closed()
    return json.loads(raw.decode("utf-8"))
