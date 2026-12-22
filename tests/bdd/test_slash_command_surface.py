'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for slash commands.

The cluster CLI is a real subprocess in these scenarios: the harness writes a
canned CLI that records every argv it receives. That makes the argv assertions
meaningful, because they observe what the operating system was actually asked to
run rather than what the bridge intended to run.

A reply longer than the protocol limit is split into several messages, so the
whole-reply assertions join every chunk the bridge sent for one command.
'''

import asyncio
import json

from pytest_bdd import given, parsers, scenarios, then, when

from harness import HUMAN, text_message

scenarios("slash_commands.feature")

# The bridge caps cluster output at this many characters before rendering.
MAX_OUTPUT_CHARS = 3500
TRUNCATION_MARKER = "... [output truncated]"
MISSING_BINARY = "/nonexistent/cluster-cli"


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


def _send(harness, text: str) -> None:
    """Send one operator message and wait until the reply is sent.

    Args:
        harness (Harness): The running harness.
        text (str): The message text.
    """
    before = len(harness.sent_texts())
    harness.send_raw(text_message(text, user=HUMAN))
    harness.wait_until(
        lambda: len(harness.sent_texts()) > before,
        f"a reply to {text!r}",
        timeout_s=5.0,
    )
    # A long reply arrives as several messages; let the rest land.
    harness.run(_sleep())


def _reply(harness) -> str:
    """Return the most recent text the bridge sent.

    Args:
        harness (Harness): The running harness.

    Returns:
        str: The last sent text.
    """
    texts = harness.sent_texts()
    assert texts, "the bridge sent nothing"
    return texts[-1]


def _whole_reply(harness) -> str:
    """Return every chunk the bridge sent, joined in order.

    Args:
        harness (Harness): The running harness.

    Returns:
        str: The complete reply text.
    """
    texts = harness.sent_texts()
    assert texts, "the bridge sent nothing"
    return "".join(texts)


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge with the canned cluster CLI."""
    harness.start()


@given("the bridge is running with a cluster timeout of 0.3 seconds")
def bridge_running_short_timeout(harness):
    """Start the bridge with a short cluster timeout."""
    harness.start(cluster_timeout_s=0.3)


@given("the bridge is running without a cluster CLI")
def bridge_running_without_cluster(harness):
    """Start the bridge pointing at a cluster CLI that does not exist."""
    harness.start(cluster_binary=MISSING_BINARY)


@given(parsers.parse('the cluster answers "{subcommand}" with "{out}"'))
def cluster_answers(harness, subcommand, out):
    """Configure a successful canned answer."""
    harness.set_cluster_response(subcommand, code=0, out=out)


@given(parsers.parse('the cluster answers "{subcommand}" with no output'))
def cluster_answers_empty(harness, subcommand):
    """Configure a successful answer that produced nothing.

    Args:
        harness (Harness): The running harness.
        subcommand (str): The cluster subcommand.
    """
    harness.set_cluster_response(subcommand, code=0, out="")


# One session row in the documented `list --json` shape. The bridge renders this
# document itself, so the canned answer must be the real wire format rather than
# the terminal table.
SESSION_LISTING = json.dumps(
    [
        {
            "endpoint_id": "ep-1",
            "cluster_session_id": "sess-1",
            "provider_session_id": "prov-1",
            "provider_display_name": "worker",
            "provider_generation": "gen-7",
            "state": "running",
            "messages": {"inbound": 3, "outbound": 4},
            "last_success_at_ms": 1700000000000,
        }
    ]
)

# One endpoint row in the documented `endpoints --json` shape.
ENDPOINT_LISTING = json.dumps(
    [
        {
            "endpoint_id": "ep-1",
            "hostname": "host-1",
            "connection_state": "online",
            "observed_at_ms": 1700000000000,
        }
    ]
)


@given(parsers.parse('the cluster answers "{subcommand}" with a session listing'))
def cluster_answers_session_listing(harness, subcommand):
    """Configure a successful `list --json` answer.

    Args:
        harness (Harness): The running harness.
        subcommand (str): The cluster subcommand.
    """
    harness.set_cluster_response(subcommand, code=0, out=SESSION_LISTING)


@given(parsers.parse('the cluster answers "{subcommand}" with an endpoint listing'))
def cluster_answers_endpoint_listing(harness, subcommand):
    """Configure a successful `endpoints --json` answer.

    Args:
        harness (Harness): The running harness.
        subcommand (str): The cluster subcommand.
    """
    harness.set_cluster_response(subcommand, code=0, out=ENDPOINT_LISTING)


@given(
    parsers.parse(
        'the cluster answers "{subcommand}" with {count:d} characters of output'
    )
)
def cluster_answers_long(harness, subcommand, count):
    """Configure a successful answer longer than the render cap."""
    harness.set_cluster_response(subcommand, code=0, out="x" * count)


@given(
    parsers.parse(
        'the cluster fails "{subcommand}" with exit code {code:d} and error "{err}"'
    )
)
def cluster_fails(harness, subcommand, code, err):
    """Configure a failing canned answer."""
    harness.set_cluster_response(subcommand, code=code, out="", err=err)


@given(parsers.parse('the cluster stalls "{subcommand}" for {seconds:d} seconds'))
def cluster_stalls(harness, subcommand, seconds):
    """Configure an answer that arrives after the timeout."""
    harness.set_cluster_response(subcommand, code=0, out="late", sleep=float(seconds))


@given("the bridge recorded a live session with counters")
def recorded_live_session(harness):
    """Configure one live listing row that reports counters and runtime."""
    harness.agent.status_session = "wa-1"
    harness.agent.status_items = [
        {
            "session_name": "worker-1",
            "session_id": "wa-1",
            "pid": 4242,
            "status": "input",
            "project_workspace": "/srv/projects/topsailai-weixin",
            "last_stats": {"current_time": "2026-11-28T13:00:00+08:00"},
            "total_prompt_tokens": 120_000,
            "total_completion_tokens": 8_000,
            "total_usage_tokens": 128_000,
            "total_cached_tokens": 60_000,
            "turn_total_count": 12,
            "turn_failure_count": 0,
            "turn_interrupt_count": 0,
            "llm_request_count": 30,
            "llm_request_failure_count": 0,
            "response_content_errors": 0,
            "tool_call_count": 96,
            "tool_error_count": 0,
            "tool_duration_ms_sum": 4_500.0,
            "first_byte_avg_ms": 820.0,
            "requests_per_minute_max": 9,
            "max_prompt_tokens": 31_000,
            "heavy_task_warning_count": 0,
            "heavy_task_block_count": 0,
            "model_name": "DeepSeek-V4-Flash-Preview",
            "create_time_relative": "2 hours ago",
            "runtime": {
                "state": "ok",
                "pid": 4242,
                "data": {
                    "model": {"name": "DeepSeek-V4-Flash-Preview", "max_tokens": 30_000},
                    "agent2llm": {"messages": 45},
                    "user2agent": {"messages": 6},
                    "tool_calls": {"total": 129},
                    "tools": {"available": 28},
                    "session": {"id": "wa-1", "ephemeral": False},
                },
            },
        }
    ]


@given("the bridge recorded a stopped session with counters")
def recorded_stopped_session(harness):
    """Configure a listing that proves absence plus a stopped-session document."""
    harness.agent.status_session = "wa-1"
    harness.agent.status_items = []
    harness.agent.status_document = {
        "session_id": "wa-1",
        "session_name": "worker-1",
        "project_workspace": "/srv/projects/topsailai-weixin",
        "total_prompt_tokens": 120_000,
        "total_completion_tokens": 8_000,
        "total_usage_tokens": 128_000,
        "total_cached_tokens": 60_000,
        "turn_total_count": 12,
        "turn_failure_count": 0,
        "turn_interrupt_count": 0,
        "llm_request_count": 30,
        "llm_request_failure_count": 0,
        "response_content_errors": 0,
        "tool_call_count": 96,
        "tool_error_count": 0,
        "tool_duration_ms_sum": 4_500.0,
        "first_byte_avg_ms": 820.0,
        "requests_per_minute_max": 9,
        "max_prompt_tokens": 31_000,
        "heavy_task_warning_count": 0,
        "heavy_task_block_count": 0,
        "model_name": "DeepSeek-V4-Flash-Preview",
        "create_time_relative": "2 hours ago",
    }


@given("the bridge recorded a session whose listing failed")
def recorded_failed_listing(harness):
    """Configure a listing that failed, which must never read as absence."""
    harness.agent.status_session = "wa-1"
    harness.agent.status_items = None
    harness.agent.status_detail = "CLI timed out"


@when(parsers.parse('the operator sends "{text}"'))
def operator_sends(harness, text):
    """Send one command and wait for its reply."""
    _send(harness, text)


@then(parsers.parse('the reply is "{expected}"'))
def reply_is(harness, expected):
    """Assert the exact reply text."""
    assert _reply(harness) == expected


@then(parsers.parse('the reply contains "{fragment}"'))
def reply_contains(harness, fragment):
    """Assert the reply contains a fragment."""
    assert fragment in _reply(harness), _reply(harness)


@then(parsers.parse('the reply does not contain "{fragment}"'))
def reply_does_not_contain(harness, fragment):
    """Assert the reply omits a fragment, proving no fabricated reading."""
    assert fragment not in _reply(harness), _reply(harness)


@then(parsers.parse('the reply starts with "{prefix}"'))
def reply_starts_with(harness, prefix):
    """Assert the reply starts with a prefix."""
    assert _reply(harness).startswith(prefix), _reply(harness)


@then(parsers.parse('the whole reply ends with "{suffix}"'))
def whole_reply_ends_with(harness, suffix):
    """Assert the joined reply ends with a suffix."""
    assert _whole_reply(harness).endswith(suffix), _whole_reply(harness)[-80:]


@then(parsers.parse('the whole reply has exactly {count:d} characters'))
def whole_reply_length(harness, count):
    """Assert the joined reply length, proving the cap was applied."""
    reply = _whole_reply(harness)
    assert len(reply) == count, len(reply)


@then("the cluster was never called")
def cluster_never_called(harness):
    """Assert no cluster subprocess ran."""
    assert harness.cluster_calls() == []


@then(parsers.parse('the last cluster call was "{argv}"'))
def last_cluster_call(harness, argv):
    """Assert the exact argv the cluster subprocess received.

    The argv is written pipe-separated because a Gherkin parameter stops at the
    first inner quote, which makes a JSON literal unusable here.

    Args:
        harness (Harness): The running harness.
        argv (str): The expected argv, joined with pipes.
    """
    calls = harness.cluster_calls()
    assert calls, "the cluster was never called"
    assert calls[-1] == argv.split("|"), calls[-1]


@then("the agent received nothing")
def agent_received_nothing(harness):
    """Assert the command never reached the agent."""
    assert harness.agent.delivered == []


@then(parsers.parse('the agent receives exactly "{text}"'))
def agent_receives_exactly(harness, text):
    """Assert the agent received the exact string, byte for byte.

    Args:
        harness (Harness): The running harness.
        text (str): The expected delivered text.
    """
    harness.wait_until(
        lambda: harness.agent.delivered == [text],
        f"the agent receiving {text!r}",
        timeout_s=5.0,
    )


@given(parsers.parse('the failover env file names the role "{role}"'))
def failover_env_names_role(harness, role):
    """Write the failover env file the `/who` command reads the role from.

    The file also carries a shared secret, exactly as the real one does, so a
    scenario can prove the reply never echoes it.

    Args:
        harness (Harness): The running harness.
        role (str): The role value to record.
    """
    path = harness.tmp / "failover.env"
    path.write_text(
        f'TOPSAILAI_WEIXIN_FAILOVER_ROLE="{role}"\n'
        "TOPSAILAI_WEIXIN_FAILOVER_SECRET=bdd-failover-secret\n",
        encoding="utf-8",
    )
