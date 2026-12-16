'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for quote resolution.

These steps prove the behaviour the operator reported: a quote of a message the
bot itself sent arrives as a bare pointer carrying only a msg_id, so the body can
only come from the bridge's own record. The real payload captured from
`listener.log` is used as the canonical fixture, so the scenario that fails is
the same one the operator saw.
'''

import asyncio
import base64
import json

from pytest_bdd import given, parsers, scenarios, then, when

from harness import (
    HUMAN,
    bare_pointer_quote,
    message_with_items,
    text_message,
)

scenarios("quote_resolution.feature")

# The exact msg_id from the real payload the operator captured.
REAL_QUOTE_MSG_ID = "7531525467321418760"
BOT_ECHO_MSG_ID = 9
BOT_ECHO_TEXT = "my own answer"

SECRET_QUERY_PARAM = "SECRET-QUERY-PARAM"
SECRET_URL = "https://secret.example/SECRET-URL"
SECRET_KEY = b"0123456789abcdef"
SECRET_KEY_B64 = base64.b64encode(SECRET_KEY).decode("ascii")


def _quote_item(quoted_item: dict, comment: str) -> dict:
    """Build one text item that carries a quote of another message.

    Args:
        quoted_item (dict): The quoted ``message_item``.
        comment (str): The operator's own text.

    Returns:
        dict: One raw item with a ``ref_msg`` envelope.
    """
    return {
        "type": 1,
        "text_item": {"text": comment},
        "ref_msg": {"message_item": quoted_item},
    }


def _expected(quote: str, comment: str) -> str:
    """Return the delivered text for a quote followed by the operator's text.

    Args:
        quote (str): The rendered quote.
        comment (str): The operator's own text.

    Returns:
        str: The exact text the agent must receive.
    """
    return f"[Quoted message]\n{quote}\n[End quote]\n\n{comment}"


def _quote_section(delivered: str) -> str:
    """Return only the quoted part of a delivered message.

    Args:
        delivered (str): The text the agent received.

    Returns:
        str: The quote between the markers.
    """
    head = "[Quoted message]\n"
    tail = "\n[End quote]\n\n"
    assert delivered.startswith(head), delivered
    assert tail in delivered, delivered
    return delivered[len(head):delivered.index(tail)]


def _index_entries(harness) -> list:
    """Return the recorded messages from the on-disk index.

    Args:
        harness (Harness): The running harness.

    Returns:
        list: The recorded entries, newest first.
    """
    try:
        value = json.loads((harness.tmp / "messages.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = value.get("messages") if isinstance(value, dict) else None
    return entries if isinstance(entries, list) else []


def _settle(harness) -> None:
    """Give the listener a few poll cycles to finish handling a message.

    Args:
        harness (Harness): The running harness.
    """
    harness.run(_sleep())


async def _sleep() -> None:
    """Wait long enough for one poll cycle to complete."""
    for _ in range(20):
        await asyncio.sleep(0.02)


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge with no allowlist restriction."""
    harness.start()


@given(parsers.parse('the bot has already said "{text}"'))
def bot_already_said(harness, text):
    """Deliver one bot echo and wait until the local record holds it."""
    harness.send_raw(
        text_message(
            text,
            user=HUMAN,
            message_type=2,
            message_id=BOT_ECHO_MSG_ID,
        )
    )
    harness.wait_until(
        lambda: any(
            entry.get("msg_id") == str(BOT_ECHO_MSG_ID)
            for entry in _index_entries(harness)
        ),
        "the bot echo to be recorded",
    )


@when(parsers.parse('the operator quotes the text "{quoted}" and says "{comment}"'))
def operator_quotes_text(harness, quoted, comment):
    """Deliver a quote whose envelope repeats the quoted text."""
    harness.send_raw(
        message_with_items(
            [_quote_item({"type": 1, "text_item": {"text": quoted}}, comment)],
            user=HUMAN,
            message_id=101,
        )
    )


@when(
    parsers.parse(
        'the operator quotes a message of {length:d} characters and says "{comment}"'
    )
)
def operator_quotes_long_text(harness, length, comment):
    """Deliver a quote whose body exceeds the quote bound."""
    harness.send_raw(
        message_with_items(
            [_quote_item({"type": 1, "text_item": {"text": "z" * length}}, comment)],
            user=HUMAN,
            message_id=102,
        )
    )


@when(parsers.parse('the operator quotes an image and says "{comment}"'))
def operator_quotes_image(harness, comment):
    """Deliver a quote of an image, which stays a named placeholder."""
    harness.send_raw(
        message_with_items(
            [_quote_item({"type": 2, "image_item": {"media": {}}}, comment)],
            user=HUMAN,
            message_id=103,
        )
    )


@when(parsers.parse('the operator quotes the bot message and says "{comment}"'))
def operator_quotes_bot_message(harness, comment):
    """Deliver the real bare-pointer quote of the bot's own message."""
    harness.send_raw(
        message_with_items(
            [bare_pointer_quote(str(BOT_ECHO_MSG_ID), comment)],
            user=HUMAN,
            message_id=104,
        )
    )


@when(parsers.parse('the operator quotes an unseen message and says "{comment}"'))
def operator_quotes_unseen(harness, comment):
    """Deliver the real bare pointer for a message the bridge never observed."""
    harness.send_raw(
        message_with_items(
            [bare_pointer_quote(REAL_QUOTE_MSG_ID, comment)],
            user=HUMAN,
            message_id=105,
        )
    )


@when(parsers.parse('the bot echoes the text "{text}"'))
def bot_echoes(harness, text):
    """Deliver one message authored by the bot itself."""
    harness.send_raw(
        text_message(text, user=HUMAN, message_type=2, message_id=BOT_ECHO_MSG_ID)
    )


@when(parsers.parse('the operator quotes an image carrying media secrets and says "{comment}"'))
def operator_quotes_image_with_secrets(harness, comment):
    """Deliver a quote whose envelope carries media transport secrets."""
    quoted = {
        "type": 2,
        "image_item": {
            "media": {
                "encrypt_query_param": SECRET_QUERY_PARAM,
                "aes_key": SECRET_KEY_B64,
                "url": SECRET_URL,
            }
        },
    }
    harness.send_raw(
        message_with_items(
            [_quote_item(quoted, comment)], user=HUMAN, message_id=106
        )
    )


@then(parsers.parse('the agent receives a quote of "{quoted}" followed by "{comment}"'))
def agent_receives_quote(harness, quoted, comment):
    """Assert the quote renders ahead of the operator's own text."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    assert harness.agent.delivered == [_expected(quoted, comment)]


@then(parsers.parse("the delivered quote keeps only {length:d} characters"))
def quote_keeps_length(harness, length):
    """Assert the quote body was cut at the bound."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    section = _quote_section(harness.agent.delivered[0])
    body = section.replace("...[quote truncated]", "")
    assert len(body) == length, len(body)
    assert "z" * (length + 1) not in section


@then("the delivered quote carries the truncation marker")
def quote_carries_marker(harness):
    """Assert the truncation is stated rather than silent."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    assert harness.agent.delivered[0].endswith(
        "...[quote truncated]\n[End quote]\n\nmy comment"
    )


@then(
    parsers.parse(
        "the agent receives a quote stating the content was not provided for type {kind}"
    )
)
def agent_receives_absent_content(harness, kind):
    """Assert the placeholder names the type instead of pretending to know."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    delivered = harness.agent.delivered[0]
    assert (
        f"[quoted message content not provided by WeChat (type: {kind})]"
        in delivered
    )
    assert "[unknown message]" not in delivered


@then("the agent receives nothing")
def agent_receives_nothing(harness):
    """Assert nothing reached the agent."""
    harness.wait_until(
        lambda: harness.fake.polls >= 1, "the bridge to poll for messages"
    )
    _settle(harness)
    assert harness.agent.delivered == []


@then("the local record contains the bot message")
def local_record_contains_bot(harness):
    """Assert the bot echo was recorded even though it was never delivered."""
    harness.wait_until(
        lambda: any(
            entry.get("msg_id") == str(BOT_ECHO_MSG_ID)
            and entry.get("text") == BOT_ECHO_TEXT
            for entry in _index_entries(harness)
        ),
        "the bot echo to be recorded",
    )


@then("the log redacts the media secrets")
def log_redacts_secrets(harness):
    """Assert the logged payload replaces each secret with a marker."""
    harness.wait_until(
        lambda: "inbound quote payload" in harness.log_text(),
        "the quote payload log line",
    )
    log = harness.log_text()
    assert '"aes_key":"[redacted]"' in log
    assert '"encrypt_query_param":"[redacted]"' in log
    assert '"url":"[redacted]"' in log


@then("the log never contains the media secret values")
def log_hides_secret_values(harness):
    """Assert no secret value reached the log."""
    log = harness.log_text()
    assert SECRET_QUERY_PARAM not in log
    assert SECRET_URL not in log
    assert SECRET_KEY_B64 not in log


@then(
    parsers.parse(
        "the log records the quote resolution as {state} with {count:d} prior entry"
    )
)
def log_records_resolution(harness, state, count):
    """Assert the resolution line names the id, the state and the prior count."""
    expected = (
        f"inbound quote resolution: msg_id={BOT_ECHO_MSG_ID} {state} "
        f"index_entries={count}"
    )
    harness.wait_until(
        lambda: expected in harness.log_text(), f"the resolution line {expected!r}"
    )
