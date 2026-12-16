"""
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for outbound reply.

Every step drives the real bridge socket. The agent is mocked, so the reply
actions are exercised exactly as the real agent client would call them.
"""

from pytest_bdd import given, scenarios, then, when

from harness import HUMAN, text_message

scenarios("outbound_reply.feature")

REPLY_PREFIX = "\U0001f4ac [Reply] "
MAX_REQUEST_BYTES = 64 * 1024


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge with no allowlist restriction."""
    harness.start()


@given("the operator has just sent a message")
def operator_sent(harness):
    """Deliver one operator message so a reply target and token exist."""
    harness.send_raw(text_message("what is the status?", user=HUMAN))
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )


@when("a message arrives without a context token")
def message_without_token(harness):
    """Send a user message that carries no reply token."""
    harness.send_raw(text_message("what is the status?", user=HUMAN, context_token=""))
    harness.wait_until(
        lambda: "missing context token" in harness.log_text(),
        "the skipped message to be recorded",
    )


@when('the agent sends the final answer "here is the result"')
def agent_sends_final(harness):
    """Call reply_pending, the action the answer hook uses."""
    harness.bridge({"action": "reply_pending", "text": "here is the result"})


@when('the agent sends the final answer "unprompted"')
def agent_sends_unprompted(harness):
    """Call reply_pending when no conversation is waiting."""
    harness.bridge({"action": "reply_pending", "text": "unprompted"})


@when('the agent sends a mid-turn reply "still working on it"')
def agent_sends_midturn(harness):
    """Call reply_now, the action the mid-turn reply tool uses."""
    harness.bridge({"action": "reply_now", "text": "still working on it"})


@when('the agent sends a notice "waiting for your input"')
def agent_sends_notice(harness):
    """Call notify_pending, the action the before-input hook uses."""
    harness.bridge({"action": "notify_pending", "text": "waiting for your input"})


@when('the bridge receives the action "teleport"')
def bridge_unknown_action(harness):
    """Send an action the bridge does not implement."""
    harness.bridge({"action": "teleport"})


@when("the bridge receives malformed JSON")
def bridge_malformed(harness):
    """Send bytes that are not JSON."""
    harness.bridge_raw(b"{not json")


@when("the bridge receives a request larger than the limit")
def bridge_oversized(harness):
    """Send a request body beyond the documented limit."""
    harness.bridge_raw(b"x" * (MAX_REQUEST_BYTES + 1))


@when("the agent sends text to an empty recipient")
def agent_sends_empty_recipient(harness):
    """Call send with an empty recipient."""
    harness.bridge({"action": "send", "to": "", "text": "hello"})


@when("the agent sends an empty final answer")
def agent_sends_empty_text(harness):
    """Call reply_pending with empty text."""
    harness.bridge({"action": "reply_pending", "text": ""})


@then("the answer is sent to the operator")
def answer_sent(harness):
    """Assert the answer reached WeChat."""
    harness.wait_until(
        lambda: "here is the result" in harness.sent_texts(),
        "the answer to reach WeChat",
    )
    assert harness.last_reply["ok"] is True
    assert harness.last_reply["sent"] is True
    assert harness.last_reply["to"] == HUMAN


@then("the answer carries the conversation context token")
def answer_has_token(harness):
    """Assert the outbound message reused the inbound conversation token.

    The token belongs to the message envelope, not to the request body, so it
    is read from ``msg`` exactly where the adapter writes it.
    """
    bodies = [
        body
        for body in harness.fake.sent
        if "here is the result"
        in [
            (item.get("text_item") or {}).get("text", "")
            for item in (body.get("msg") or {}).get("item_list") or []
        ]
    ]
    assert bodies, "the answer was not sent"
    assert (bodies[0].get("msg") or {}).get("context_token") == "ctx-human"


@then("the second answer reports that nothing was sent")
def second_answer_not_sent(harness):
    """Assert the marker was consumed, so a repeat sends nothing."""
    assert harness.last_reply["ok"] is True
    assert harness.last_reply["sent"] is False
    assert harness.sent_texts().count("here is the result") == 1


@then("the answer reports that nothing was sent")
def answer_not_sent(harness):
    """Assert the bridge declined to send."""
    assert harness.last_reply["ok"] is True
    assert harness.last_reply["sent"] is False


@then("the reason is that no reply is pending")
def reason_no_pending(harness):
    """Assert the refusal names the absent marker."""
    assert harness.last_reply["reason"] == "no pending weixin reply"


@then("the message is not delivered to the agent")
def message_not_delivered(harness):
    """Assert a tokenless message never reaches the agent."""
    assert harness.agent.delivered == []


@then("the log records that the message was skipped for a missing context token")
def log_records_skip(harness):
    """Assert the drop is traceable instead of silent."""
    log = harness.log_text()
    assert "skipped inbound message: missing context token" in log
    assert "message_id=1" in log


@then('the operator receives the marked reply "still working on it"')
def operator_receives_midturn(harness):
    """Assert the mid-turn reply is prefixed so it is distinguishable."""
    harness.wait_until(
        lambda: REPLY_PREFIX + "still working on it" in harness.sent_texts(),
        "the mid-turn reply to reach WeChat",
    )


@then('the operator receives "waiting for your input"')
def operator_receives_notice(harness):
    """Assert the notice is sent without a prefix."""
    harness.wait_until(
        lambda: "waiting for your input" in harness.sent_texts(),
        "the notice to reach WeChat",
    )
    assert REPLY_PREFIX + "waiting for your input" not in harness.sent_texts()


@then("the final answer still reaches the operator")
def final_answer_still_reaches(harness):
    """Assert the marker survived, so the final answer still has a recipient."""
    harness.bridge({"action": "reply_pending", "text": "final answer"})
    assert harness.last_reply["sent"] is True
    harness.wait_until(
        lambda: "final answer" in harness.sent_texts(),
        "the final answer to reach WeChat",
    )


@then("the bridge reports an error naming the unknown action")
def error_unknown_action(harness):
    """Assert the reply names the action that was not implemented."""
    assert harness.last_reply["ok"] is False
    assert "unknown action" in harness.last_reply["error"]
    assert "teleport" in harness.last_reply["error"]


@then("the bridge reports that the request was not valid JSON")
def error_invalid_json(harness):
    """Assert the framing failure is reported as invalid JSON."""
    assert harness.last_reply["ok"] is False
    assert "invalid JSON request" in harness.last_reply["error"]


@then("the bridge reports that the request was empty or oversized")
def error_oversized(harness):
    """Assert the size guard fires before parsing."""
    assert harness.last_reply["ok"] is False
    assert harness.last_reply["error"] == "empty or oversized request"


@then("the bridge reports that the recipient must not be empty")
def error_empty_recipient(harness):
    """Assert the recipient guard names the parameter."""
    assert harness.last_reply["ok"] is False
    assert "'to'" in harness.last_reply["error"]
    assert "non-empty" in harness.last_reply["error"]


@then("the bridge reports that the text must not be empty")
def error_empty_text(harness):
    """Assert the text guard names the parameter."""
    assert harness.last_reply["ok"] is False
    assert "'text'" in harness.last_reply["error"]
    assert "non-empty" in harness.last_reply["error"]
