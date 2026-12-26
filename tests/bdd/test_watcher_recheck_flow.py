'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Step definitions for the watcher's waiting_input confirmation.

The watcher polls the real canned cluster CLI subprocess, so a scenario changes
the canned answer between polls to move the session on. The confirmation delay
is shortened to a couple of seconds so the scenario finishes quickly; the
production default stays thirty seconds.
'''

import json

from pytest_bdd import given, parsers, scenarios, then, when

scenarios("watcher_recheck.feature")

# The confirmation delay the scenarios use. Short enough to keep the suite fast,
# long enough that the scenario can change the canned answer before it elapses.
RECHECK_DELAY_S = 1.5
# The watcher's poll interval floor is two seconds, so a scenario waits for at
# least one poll before the transition is observed.
POLL_INTERVAL_S = 2.0
# Generous enough for two polls plus the confirmation delay.
WAIT_S = 20.0


def _session_row(state: str) -> str:
    """Return one canned `list --json` answer with the session in `state`.

    Args:
        state (str): The state the session is reported in.

    Returns:
        str: The JSON document the canned cluster CLI prints.
    """
    return json.dumps(
        [
            {
                "endpoint_id": "ep-1",
                "cluster_session_id": "sess-1",
                "provider_session_id": "prov-1",
                "provider_display_name": "worker",
                "provider_generation": "gen-7",
                "state": state,
                "last_success_at_ms": 1700000000000,
            }
        ]
    )


def _watcher(harness):
    """Return the listener's watcher.

    Args:
        harness (Harness): The running harness.

    Returns:
        ClusterStateWatcher: The watcher the listener created.
    """
    return harness.listener._watcher


@given(
    parsers.parse(
        "the bridge is running with a watcher confirmation delay of {seconds} seconds"
    )
)
def bridge_running_with_recheck_delay(harness, seconds):
    """Start the bridge with the watcher polling and a short confirmation delay.

    Args:
        harness (Harness): The running harness.
        seconds (str): The confirmation delay in seconds.
    """
    harness.start(
        watcher_enabled=True,
        watcher_interval_s=POLL_INTERVAL_S,
        watcher_recheck_delay_s=float(seconds),
    )


@given(parsers.parse('the cluster answers "list" with a session in state "{state}"'))
def cluster_answers_session_state(harness, state):
    """Configure the canned listing with the session in one state.

    Args:
        harness (Harness): The running harness.
        state (str): The state the session is reported in.
    """
    harness.set_cluster_response("list", code=0, out=_session_row(state))


@when(parsers.parse('the watcher observes the session in state "{state}"'))
def watcher_observes_state(harness, state):
    """Move the session into `state` and wait for the watcher to see it.

    Args:
        harness (Harness): The running harness.
        state (str): The state the session moves into.
    """
    harness.set_cluster_response("list", code=0, out=_session_row(state))
    harness.wait_until(
        lambda: _watcher(harness).stats["rechecks"] >= 1,
        "the watcher to schedule a waiting_input confirmation",
        timeout_s=WAIT_S,
    )


@when('the session returns to state "running" before the confirmation')
def session_returns_to_running(harness):
    """Move the session back to running while the confirmation is pending.

    Args:
        harness (Harness): The running harness.
    """
    harness.set_cluster_response("list", code=0, out=_session_row("running"))


@then("the watcher drops the waiting_input report")
def watcher_drops_report(harness):
    """Wait for the confirmation to drop the report.

    Args:
        harness (Harness): The running harness.
    """
    harness.wait_until(
        lambda: _watcher(harness).stats["recheck_drops"] >= 1,
        "the watcher to drop the waiting_input report",
        timeout_s=WAIT_S,
    )


@then("the watcher delivers the waiting_input report")
def watcher_delivers_report(harness):
    """Wait for the confirmation to deliver the report.

    Args:
        harness (Harness): The running harness.
    """
    harness.wait_until(
        lambda: _watcher(harness).stats["reports"] >= 1,
        "the watcher to deliver the waiting_input report",
        timeout_s=WAIT_S,
    )


@then("the agent received no watcher report")
def agent_received_no_watcher_report(harness):
    """Assert the bridge injected no watcher report into the agent.

    Args:
        harness (Harness): The running harness.
    """
    assert harness.agent.btw_delivered == []


@then("the agent received one watcher report")
def agent_received_one_watcher_report(harness):
    """Assert the bridge injected exactly one watcher report into the agent.

    Args:
        harness (Harness): The running harness.
    """
    assert len(harness.agent.btw_delivered) == 1
