'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for the agent lifecycle.

These scenarios drive the real shutdown path: the listener's `run()` finally
block calls `_release_agent()`, which is the single place that decides the
agent's fate. The agent is the harness fake, so "the agent was stopped" means
`supervisor.stop()` was actually invoked, not that a process died.

The stop marker lives at `<state_dir>/stop.requested`. Its age decides whether it
is honoured: a marker older than the current run by more than the tolerance is
discarded, because it outlived the run that should have consumed it.
'''

import os
import time

from pytest_bdd import given, parsers, scenarios, then, when

scenarios("agent_lifecycle.feature")

# Mirrors STOP_MARKER_TOLERANCE_S in listener/weixin_listener.py.
STOP_MARKER_TOLERANCE_S = 2.0


def _marker_path(harness) -> str:
    """Return the stop marker path for the running harness.

    Args:
        harness (Harness): The running harness.

    Returns:
        str: Absolute path of the stop marker.
    """
    return os.path.join(str(harness.tmp), "stop.requested")


def _write_marker(harness, age_s: float) -> None:
    """Write a stop marker with a controlled modification time.

    Args:
        harness (Harness): The running harness.
        age_s (float): How many seconds ago the marker was written.
    """
    path = _marker_path(harness)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("stop\n")
    written_at = time.time() - age_s
    os.utime(path, (written_at, written_at))


@given("the bridge is running")
def bridge_running(harness) -> None:
    """Start the bridge with the default settings."""
    harness.start()


@given("a stop marker was written just now")
def marker_written_now(harness) -> None:
    """Write a stop marker that belongs to the current run.

    Args:
        harness (Harness): The running harness.
    """
    _write_marker(harness, 0.0)


@given(parsers.parse("a stop marker was written {age} seconds ago"))
def marker_written_ago(harness, age) -> None:
    """Write a stop marker older than the current run.

    Args:
        harness (Harness): The running harness.
        age (str): How many seconds ago the marker was written.
    """
    _write_marker(harness, float(age))


@when("the listener exits for a restart")
def exits_for_restart(harness) -> None:
    """Stop the listener the way systemd's restart does.

    Args:
        harness (Harness): The running harness.
    """
    harness.stop_listener(stop_agent=False)


@when("the listener exits for an explicit stop")
def exits_for_explicit_stop(harness) -> None:
    """Stop the listener the way SIGINT or scripts/stop.sh does.

    Args:
        harness (Harness): The running harness.
    """
    harness.stop_listener(stop_agent=True)


@then("the agent was stopped")
def agent_was_stopped(harness) -> None:
    """Assert the supervisor was asked to stop the agent.

    Args:
        harness (Harness): The running harness.
    """
    assert harness.agent.stopped is True


@then("the agent was not stopped")
def agent_was_not_stopped(harness) -> None:
    """Assert the supervisor was left alone.

    Args:
        harness (Harness): The running harness.
    """
    assert harness.agent.stopped is False


@then(parsers.parse('the log contains "{text}"'))
def log_contains(harness, text) -> None:
    """Assert the listener log records a decision.

    Args:
        harness (Harness): The running harness.
        text (str): The expected log fragment.
    """
    log = harness.log_text()
    assert text in log, log[-2000:]


@then("the stop marker was removed")
def marker_removed(harness) -> None:
    """Assert the marker was consumed so it cannot fire again.

    Args:
        harness (Harness): The running harness.
    """
    path = _marker_path(harness)
    assert not os.path.exists(path), f"{path} still exists"

