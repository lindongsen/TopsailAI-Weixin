'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for destructive commands.

The cluster CLI is a real subprocess in these scenarios, so the argv recorded is
the argv the bridge actually built. Nothing here launches TopsailAI: the agent is
the harness fake, which only records what it was asked to deliver.

Two behaviours are worth naming because they are easy to get wrong:

1. A code-shaped message is intercepted only when a confirmation is pending for
   that same sender. A stranger's code-shaped message is ordinary agent input, so
   it must not consume the operator's pending code.
2. Success is read from the receipt, not the exit code. A rejected kill exits
   zero, so the exit code alone would report a failed action as done.
'''

import asyncio
import json
import re

from pytest_bdd import given, parsers, scenarios, then, when

from harness import HUMAN, STRANGER, text_message

scenarios("destructive_commands.feature")

# The confirmation reply carries the minted code on its own line.
CODE_PATTERN = re.compile(r"code: ([a-z0-9]{6})")


async def _sleep() -> None:
    """Wait long enough for one poll cycle to complete."""
    for _ in range(20):
        await asyncio.sleep(0.02)


def _settle(harness) -> None:
    """Give the listener a few poll cycles to finish handling a message.

    Args:
        harness (Harness): The running harness.
    """
    harness.run(_sleep())


def _send(harness, text: str, user: str = HUMAN) -> str:
    """Send one message and wait until the bridge answers it.

    Args:
        harness (Harness): The running harness.
        text (str): The message text.
        user (str): The sender's WeChat user id.

    Returns:
        str: The reply text the bridge sent last.
    """
    before = len(harness.sent_texts())
    harness.send_raw(text_message(text, user=user))
    harness.wait_until(
        lambda: len(harness.sent_texts()) > before,
        f"a reply to {text!r}",
        timeout_s=5.0,
    )
    _settle(harness)
    return harness.sent_texts()[-1]


def _code_of(reply: str) -> str:
    """Extract the minted confirmation code from a confirmation reply.

    Args:
        reply (str): The confirmation reply text.

    Returns:
        str: The six-character code.
    """
    match = CODE_PATTERN.search(reply)
    assert match is not None, reply
    return match.group(1)


@given("the bridge is running")
def bridge_running(harness) -> None:
    """Start the bridge with the default confirmation lifetime."""
    harness.start()


@given(
    parsers.parse(
        "the bridge is running with a confirmation lifetime of {ttl} seconds"
    )
)
def bridge_running_with_ttl(harness, ttl) -> None:
    """Start the bridge with a short confirmation lifetime.

    Args:
        harness (Harness): The running harness.
        ttl (str): The lifetime in seconds.
    """
    harness.start(confirm_ttl_s=float(ttl))


@given(
    parsers.parse(
        'the cluster lists one session "{name}" on endpoint "{endpoint}" '
        'with resource "{resource}" and generation "{generation}"'
    )
)
def cluster_lists_one_session(
    harness, name, endpoint, resource, generation
) -> None:
    """Configure the listing used to resolve a destructive target.

    Args:
        harness (Harness): The running harness.
        name (str): The provider display name the operator types.
        endpoint (str): The endpoint id.
        resource (str): The cluster session id.
        generation (str): The provider generation.
    """
    row = {
        "provider_session_id": f"provider-{name}",
        "cluster_session_id": resource,
        "provider_display_name": name,
        "provider_generation": generation,
        "endpoint_id": endpoint,
    }
    harness.set_cluster_response("list", out=json.dumps([row]))


@given(parsers.parse('the cluster answers "{subcommand}" with receipt "{status}"'))
def cluster_answers_with_receipt(harness, subcommand, status) -> None:
    """Configure a destructive receipt with the given status.

    Args:
        harness (Harness): The running harness.
        subcommand (str): The cluster subcommand, such as "stop".
        status (str): The receipt status, such as "applied" or "rejected".
    """
    receipt = {"command_id": "cmd-1", "status": status}
    if status != "applied":
        receipt["error_code"] = "target_not_found"
    harness.set_cluster_response(subcommand, out=json.dumps(receipt))


@when(parsers.parse('the operator sends "{text}"'))
def operator_sends(harness, context, text) -> None:
    """Send one operator message and keep the reply.

    Args:
        harness (Harness): The running harness.
        context (dict): Per-scenario scratch state.
        text (str): The message text.
    """
    context["reply"] = _send(harness, text)


@when("the operator confirms the code from the last reply")
def operator_confirms(harness, context) -> None:
    """Send the minted code back as a confirmation.

    Args:
        harness (Harness): The running harness.
        context (dict): Per-scenario scratch state.
    """
    code = _code_of(context["reply"])
    context["reply"] = _send(harness, f"/confirm {code}")


@when("a stranger sends the code from the last reply")
def stranger_sends_code(harness, context) -> None:
    """Send the minted code from a different WeChat user.

    Args:
        harness (Harness): The running harness.
        context (dict): Per-scenario scratch state.
    """
    code = _code_of(context["reply"])
    context["stranger_code"] = code
    harness.send_raw(text_message(code, user=STRANGER))
    harness.wait_until(
        lambda: code in harness.agent.delivered,
        "the stranger message to reach the agent",
        timeout_s=5.0,
    )
    _settle(harness)


@then(parsers.parse('the reply contains "{text}"'))
def reply_contains(context, text) -> None:
    """Assert the last reply contains a fragment.

    Args:
        context (dict): Per-scenario scratch state.
        text (str): The expected fragment.
    """
    assert text in context["reply"], context["reply"]


@then(parsers.parse('the reply does not contain "{text}"'))
def reply_does_not_contain(context, text) -> None:
    """Assert the last reply omits a fragment.

    Args:
        context (dict): Per-scenario scratch state.
        text (str): The forbidden fragment.
    """
    assert text not in context["reply"], context["reply"]


@then(parsers.parse('the last cluster call was "{argv}"'))
def last_cluster_call(harness, argv) -> None:
    """Assert the exact argv the cluster subprocess received.

    The argv is written pipe-separated because a Gherkin parameter stops at the
    first inner quote.

    Args:
        harness (Harness): The running harness.
        argv (str): The expected argv, joined with pipes.
    """
    calls = harness.cluster_calls()
    assert calls, "the cluster was never called"
    assert calls[-1] == argv.split("|"), calls[-1]


@then(parsers.parse('the cluster was called exactly once with "{argv}"'))
def cluster_called_once(harness, argv) -> None:
    """Assert the cluster ran exactly once with the given argv.

    Args:
        harness (Harness): The running harness.
        argv (str): The expected argv, joined with pipes.
    """
    calls = harness.cluster_calls()
    assert calls == [argv.split("|")], calls


@then("the cluster was never called")
def cluster_never_called(harness) -> None:
    """Assert no cluster subprocess ran.

    Args:
        harness (Harness): The running harness.
    """
    assert harness.cluster_calls() == [], harness.cluster_calls()


@then("the agent received nothing")
def agent_received_nothing(harness) -> None:
    """Assert the agent was asked to deliver nothing.

    Args:
        harness (Harness): The running harness.
    """
    assert harness.agent.delivered == [], harness.agent.delivered


@then("the agent received the stranger message")
def agent_received_stranger(harness, context) -> None:
    """Assert the stranger's code-shaped message reached the agent.

    Args:
        harness (Harness): The running harness.
        context (dict): Per-scenario scratch state.
    """
    code = context["stranger_code"]
    assert code in harness.agent.delivered, harness.agent.delivered
