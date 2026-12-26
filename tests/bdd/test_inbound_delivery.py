'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for inbound delivery.

Every step drives the real listener through the harness. The agent is mocked, so
no TopsailAI process is launched.
'''

import asyncio

from pytest_bdd import given, parsers, scenarios, then, when

from harness import (
    HUMAN,
    STRANGER,
    text_message,
)

scenarios("inbound_delivery.feature")

# Any of the four status symbols marks a status message.
STATUS_MARKERS = ("❌ ", "✅ ", "🔄 ", "ℹ️ ")


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge with no allowlist restriction."""
    harness.start()


@given("the bridge is running with an allowlist of the operator")
def bridge_running_allowlisted(harness):
    """Start the bridge allowing only the operator."""
    harness.start(allowed=(HUMAN,))


@given("the bridge is running with a queue of 1")
def bridge_running_small_queue(harness):
    """Start the bridge with a one-message delivery queue."""
    harness.start(queue_max=1)


@given("the bridge is running without progress reporting")
def bridge_running_no_progress(harness):
    """Start the bridge with status reporting disabled."""
    harness.start(progress_enabled=False)


@given("the agent is holding the first message")
def agent_holds(harness):
    """Block the mocked agent so the queue can be observed while busy."""
    harness.hold_delivery()


@when('the operator sends the text "hello there"')
def operator_sends_hello(harness):
    """Deliver one plain text message from the operator."""
    harness.send_raw(text_message("hello there", user=HUMAN))


@when('the operator sends the text "first line\\nsecond line"')
def operator_sends_multiline(harness):
    """Deliver one multi-line message from the operator."""
    harness.send_raw(text_message("first line\nsecond line", user=HUMAN))


@when(parsers.parse('the operator sends the text "{text}"'))
def operator_sends_text(harness, text):
    """Deliver caller-selected text from the operator.

    Args:
        harness (Harness): The running listener harness.
        text (str): The text from the scenario.
    """
    harness.send_raw(text_message(text, user=HUMAN))


@when('a stranger sends the text "let me in"')
def stranger_sends(harness):
    """Deliver one message from a user outside the allowlist."""
    harness.send_raw(text_message("let me in", user=STRANGER))


@when('the bot echoes the text "my own answer"')
def bot_echoes(harness):
    """Deliver one message authored by the bot itself."""
    harness.send_raw(
        text_message("my own answer", user=HUMAN, message_type=2, message_id=9)
    )


@when('the operator sends the queued text "first message please"')
def operator_sends_first(harness):
    """Deliver the first message, which the agent takes and holds."""
    harness.send_raw(text_message("first message please", user=HUMAN, message_id=1))
    harness.wait_until(
        lambda: harness.agent.entered >= 1, "the agent to take the first message"
    )


@when('the operator sends the queued text "second message please"')
def operator_sends_second(harness):
    """Deliver a second message, which fills the one-slot queue."""
    harness.send_raw(text_message("second message please", user=HUMAN, message_id=2))
    harness.wait_until(
        lambda: "queued message" in harness.log_text(),
        "the second message to be queued",
    )


@when('the operator sends the queued text "third message please"')
def operator_sends_third(harness):
    """Deliver a third message, which must be dropped."""
    harness.send_raw(text_message("third message please", user=HUMAN, message_id=3))
    harness.wait_until(
        lambda: "delivery queue full" in harness.log_text(),
        "the queue-full log line",
    )


@then('the agent receives exactly "hello there"')
def agent_receives_hello(harness):
    """Assert the agent received the message unchanged."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    assert harness.agent.delivered == ["hello there"]


@then('the agent receives exactly "first line\\nsecond line"')
def agent_receives_multiline(harness):
    """Assert the agent received the message with its line break intact."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    assert harness.agent.delivered == ["first line\nsecond line"]


@then(parsers.parse('the agent receives exactly "{text}"'))
def agent_receives_text(harness, text):
    """Assert the agent received caller-selected text unchanged.

    Args:
        harness (Harness): The running listener harness.
        text (str): The expected message.
    """
    harness.wait_until(
        lambda: harness.agent.delivered == [text],
        f"the agent receiving {text!r}",
    )


@then("no message is sent to the operator")
def no_message_sent(harness):
    """Assert silent ignore produced no WeChat reply or receipt."""
    harness.run(_settle())
    assert harness.sent_texts() == []


@then("the log records that a single special character was ignored")
def log_records_single_special_character(harness):
    """Assert the listener recorded the silent classification."""
    harness.wait_until(
        lambda: "ignored single special character" in harness.log_text(),
        "the single-special-character log line",
    )


@then("a refusal message is sent to the operator")
def refusal_message_sent(harness):
    """Assert the existing short-message guard handled a CJK ideograph."""
    harness.wait_until(
        lambda: any(text.startswith("❌ ") for text in harness.sent_texts()),
        "a refusal message",
    )


@then("the agent receives nothing")
def agent_receives_nothing(harness):
    """Assert nothing reached the agent."""
    harness.wait_until(
        lambda: harness.fake.polls >= 1, "the bridge to poll for messages"
    )
    harness.run(_settle())
    assert harness.agent.delivered == []


@then("the log records that the message was dropped")
def log_records_drop(harness):
    """Assert the drop is explained in the log."""
    harness.wait_until(
        lambda: "non-allowlisted" in harness.log_text(),
        "the non-allowlisted log line",
    )


@then("the log records that the delivery queue was full")
def log_records_queue_full(harness):
    """Assert the queue-full condition is explained in the log."""
    assert "delivery queue full" in harness.log_text()

@then('the agent never receives "third message please"')
def agent_never_receives_third(harness):
    """Assert the dropped message never reached the agent."""
    harness.release_delivery()
    harness.run(_settle())
    assert "third message please" not in harness.agent.delivered


@then("a status message is sent to the operator")
def status_sent(harness):
    """Assert at least one status message reached WeChat."""
    harness.wait_until(
        lambda: any(
            text.startswith(STATUS_MARKERS) for text in harness.sent_texts()
        ),
        "a status message",
    )


@then("every status message carries the status marker")
def status_marker_present(harness):
    """Assert every status line is marked, so it is distinguishable."""
    statuses = [
        text for text in harness.sent_texts() if text.startswith(STATUS_MARKERS)
    ]
    assert statuses, "no status message was sent"
    for text in statuses:
        assert text.startswith(STATUS_MARKERS)


@then("no status message is sent")
def no_status_sent(harness):
    """Assert progress reporting stayed silent."""
    harness.run(_settle())
    assert not [
        text for text in harness.sent_texts() if text.startswith(STATUS_MARKERS)
    ]


async def _settle():
    """Give the listener a few poll cycles to finish handling a message."""
    for _ in range(20):
        await asyncio.sleep(0.02)


@when("the operator sends two messages in a row")
def operator_sends_two_in_a_row(harness):
    """Deliver two plain text messages back to back from the operator.

    The second message is sent after the first one was delivered, so the two
    receipts are not adjacent in the queue. That keeps the pre-existing
    consecutive-duplicate rule from masking the throttle: only the window can
    suppress the second receipt.
    """
    harness.send_raw(text_message("first message", user=HUMAN, message_id=1))
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the first message"
    )
    harness.send_raw(text_message("second message", user=HUMAN, message_id=2))


@then("the agent receives both messages")
def agent_receives_both(harness):
    """Assert both messages reached the agent despite the throttled receipts."""
    harness.wait_until(
        lambda: len(harness.agent.delivered) >= 2,
        "the agent to receive both messages",
    )
    assert harness.agent.delivered == ["first message", "second message"]


@then("the two per-message receipts are sent once")
def receipts_sent_once(harness):
    """Assert each receipt reached WeChat exactly once for the burst."""
    harness.run(_settle())
    texts = harness.sent_texts()
    assert texts.count("ℹ️ Message received.") == 1, texts
    assert texts.count("✅ Message delivered to the agent.") == 1, texts


@given("the operator has just sent a message")
def operator_has_just_sent(harness):
    """Deliver one operator message so a reply target and token exist."""
    harness.send_raw(text_message("what is the status?", user=HUMAN))
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )


@given("the platform is failing every send")
def platform_fails_every_send(harness):
    """Make the fake iLink server reject every sendmessage call."""
    harness.fake.send_error = {"ret": -1, "errmsg": "prepare failed"}


@when('the agent sends the final answer "here is the result"')
def agent_sends_final_answer(harness):
    """Call reply_pending while the platform rejects sends, so it is cached."""
    harness.bridge({"action": "reply_pending", "text": "here is the result"})
    assert harness.last_reply["ok"] is False


@when("the platform accepts sends again")
def platform_accepts_sends(harness):
    """Let the fake iLink server accept sendmessage calls again."""
    harness.fake.send_error = None


@then('the cached reply "here is the result" is delivered to the operator')
def cached_reply_delivered(harness):
    """Assert the ignored message retried the cache and delivered the reply."""
    harness.wait_until(
        lambda: "here is the result" in harness.delivered_texts(),
        "the cached reply to reach WeChat",
    )


@then("the ignored message starts no agent turn")
def ignored_message_starts_no_agent_turn(harness):
    """Assert the lone special character never reached the agent."""
    harness.run(_settle())
    assert harness.agent.delivered == ["what is the status?"]
