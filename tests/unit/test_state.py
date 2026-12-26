'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the listener state and its bounded recent buffer.
'''

import state


def test_context_token_round_trip():
    shared = state.ListenerState()
    shared.remember_context("user-a", "token-1")
    assert shared.context_token_for("user-a") == "token-1"


def test_context_token_ignores_empty_values():
    shared = state.ListenerState()
    shared.remember_context("", "token-1")
    shared.remember_context("user-a", "")
    assert shared.context_token_for("user-a") == ""
    assert shared.context_token_for("") == ""


def test_recent_is_bounded():
    shared = state.ListenerState()
    for index in range(state.MAX_RECENT_MESSAGES + 50):
        shared.add_recent(
            state.RecentMessage(
                user_id="user-a",
                text=f"m{index}",
                kind="text",
                timestamp_ms=index,
            )
        )

    messages = shared.recent(state.MAX_RECENT_MESSAGES)
    assert len(messages) == state.MAX_RECENT_MESSAGES
    assert messages[-1]["text"] == f"m{state.MAX_RECENT_MESSAGES + 49}"
    assert messages[0]["text"] == "m50"


def test_recent_returns_newest_in_order():
    shared = state.ListenerState()
    for index in range(5):
        shared.add_recent(
            state.RecentMessage("user-a", f"m{index}", "text", index)
        )

    assert [m["text"] for m in shared.recent(2)] == ["m3", "m4"]


def test_recent_zero_limit_returns_nothing():
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "m0", "text", 0))
    assert shared.recent(0) == []


def test_login_state_transitions():
    shared = state.ListenerState()
    shared.set_logged_in("bot-1")
    snapshot = shared.snapshot()
    assert snapshot["logged_in"] is True
    assert snapshot["account_id"] == "bot-1"
    assert snapshot["last_error"] == ""

    shared.set_error("poll failed")
    assert shared.snapshot()["logged_in"] is True
    assert shared.snapshot()["last_error"] == "poll failed"

    shared.set_logged_out("session expired")
    snapshot = shared.snapshot()
    assert snapshot["logged_in"] is False
    assert snapshot["last_error"] == "session expired"


def test_pending_reply_is_consumed_once():
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    assert shared.take_pending_reply() == "user-a"
    assert shared.take_pending_reply() == ""


def test_pending_reply_ignores_empty_user():
    shared = state.ListenerState()
    shared.mark_pending_reply("")
    assert shared.take_pending_reply() == ""


def test_pending_reply_keeps_newest_user():
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    shared.mark_pending_reply("user-b")
    assert shared.take_pending_reply() == "user-b"


def test_context_tokens_are_bounded():
    shared = state.ListenerState()
    for index in range(state.MAX_CONTEXT_TOKENS + 50):
        shared.remember_context(f"user-{index}", f"token-{index}")

    assert len(shared._context_tokens) == state.MAX_CONTEXT_TOKENS
    assert shared.context_token_for("user-0") == ""
    assert shared.context_token_for(f"user-{state.MAX_CONTEXT_TOKENS + 49}") == (
        f"token-{state.MAX_CONTEXT_TOKENS + 49}"
    )


def test_context_token_lookup_refreshes_recency():
    shared = state.ListenerState()
    shared.remember_context("user-a", "token-a")
    for index in range(state.MAX_CONTEXT_TOKENS - 1):
        shared.remember_context(f"user-{index}", f"token-{index}")

    assert shared.context_token_for("user-a") == "token-a"
    shared.remember_context("user-new", "token-new")

    assert shared.context_token_for("user-a") == "token-a"
    assert shared.context_token_for("user-0") == ""


def test_peek_pending_reply_does_not_consume():
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")

    assert shared.peek_pending_reply() == "user-a"
    assert shared.peek_pending_reply() == "user-a"
    assert shared.take_pending_reply() == "user-a"
    assert shared.peek_pending_reply() == ""


def test_peek_pending_reply_is_empty_without_marker():
    shared = state.ListenerState()

    assert shared.peek_pending_reply() == ""


def test_snapshot_reports_whether_a_pending_reply_exists():
    """The marker has no other outlet, so its presence must be observable.

    Only presence is reported: the user id stays private, because a status read
    must not disclose who is talking to the bot.
    """
    shared = state.ListenerState()
    assert shared.snapshot()["has_pending_reply"] is False

    shared.mark_pending_reply("user-a")
    snapshot = shared.snapshot()
    assert snapshot["has_pending_reply"] is True
    assert "user-a" not in snapshot.values()

    shared.take_pending_reply()
    assert shared.snapshot()["has_pending_reply"] is False


def test_restore_pending_reply_puts_the_claim_back():
    """A claimed marker must be recoverable when the send fails.

    The claim is taken before the send, so without a restore a failed send
    leaves the conversation waiting with no marker, and the next hook in the
    same turn silently skips the answer.
    """
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")

    claimed = shared.take_pending_reply()
    assert claimed == "user-a"
    assert shared.peek_pending_reply() == ""

    shared.restore_pending_reply(claimed)
    assert shared.peek_pending_reply() == "user-a"
    assert shared.snapshot()["has_pending_reply"] is True


def test_restore_pending_reply_keeps_a_newer_inbound_message():
    """A message that arrived during the send is the one now waiting.

    Restoring into an occupied slot would overwrite the newer conversation and
    route the answer to the wrong person.
    """
    shared = state.ListenerState()
    shared.mark_pending_reply("user-a")
    claimed = shared.take_pending_reply()

    shared.mark_pending_reply("user-b")
    shared.restore_pending_reply(claimed)

    assert shared.peek_pending_reply() == "user-b"


def test_restore_pending_reply_ignores_empty_user():
    """Restoring nothing must not create a marker out of an empty claim."""
    shared = state.ListenerState()

    shared.restore_pending_reply("")

    assert shared.peek_pending_reply() == ""
    assert shared.snapshot()["has_pending_reply"] is False


def test_recent_default_stays_inbound_only():
    """The documented inbound read must keep its shape and its contents."""
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "in-1", "text", 1))
    shared.add_outbound(state.RecentMessage("user-a", "out-1", "text", 2))

    messages = shared.recent(10)

    assert messages == [
        {"user_id": "user-a", "text": "in-1", "kind": "text", "timestamp_ms": 1}
    ]


def test_recent_with_outbound_merges_both_directions_in_arrival_order():
    """Both directions must come back in one list, labelled, oldest first."""
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "in-1", "text", 1))
    shared.add_outbound(state.RecentMessage("user-a", "out-1", "text", 2))
    shared.add_recent(state.RecentMessage("user-a", "in-2", "text", 3))

    messages = shared.recent(10, include_outbound=True)

    assert [m["text"] for m in messages] == ["in-1", "out-1", "in-2"]
    assert [m["direction"] for m in messages] == ["in", "out", "in"]


def test_recent_with_outbound_orders_by_arrival_not_by_timestamp():
    """The two clocks differ, so arrival order decides the merged order."""
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "in-1", "text", 9_000))
    shared.add_outbound(state.RecentMessage("user-a", "out-1", "text", 1))

    messages = shared.recent(10, include_outbound=True)

    assert [m["text"] for m in messages] == ["in-1", "out-1"]


def test_outbound_buffer_is_bounded_and_does_not_evict_inbound():
    """A burst of outbound notices must not push inbound messages out."""
    shared = state.ListenerState()
    shared.add_recent(state.RecentMessage("user-a", "in-1", "text", 1))
    for index in range(state.MAX_RECENT_MESSAGES + 50):
        shared.add_outbound(
            state.RecentMessage("user-a", f"out-{index}", "text", index)
        )

    inbound = shared.recent(10)
    assert [m["text"] for m in inbound] == ["in-1"]

    merged = shared.recent(state.MAX_RECENT_MESSAGES, include_outbound=True)
    assert len(merged) == state.MAX_RECENT_MESSAGES
    assert merged[-1]["text"] == f"out-{state.MAX_RECENT_MESSAGES + 49}"


def test_recent_with_outbound_zero_limit_returns_nothing():
    """A zero limit must return nothing in either mode."""
    shared = state.ListenerState()
    shared.add_outbound(state.RecentMessage("user-a", "out-1", "text", 1))

    assert shared.recent(0, include_outbound=True) == []
