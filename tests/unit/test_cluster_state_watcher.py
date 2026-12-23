'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-23
Purpose: Unit tests for the resident Agent Cluster session-state watcher.
'''

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "listener")))

from cluster_state_watcher import (  # noqa: E402
    ClusterStateWatcher,
    build_report,
    clamp_report,
    describe_state,
    parse_transitions,
    transition_key,
)


def run(coroutine):
    """Run one coroutine to completion on a fresh loop."""
    return asyncio.run(coroutine)


def row(session_id, state, generation="1", name="session", endpoint="ac.test"):
    """Return one cluster listing row."""
    return {
        "endpoint_id": endpoint,
        "provider_session_id": session_id,
        "provider_display_name": name,
        "provider_project_workspace": "/tmp/work",
        "provider_generation": generation,
        "state": state,
        "last_success_at_ms": 1797997424167,
    }


class Recorder:
    """Collect the reports a watcher delivers."""

    def __init__(self, ok=True):
        self.ok = ok
        self.reports = []

    async def __call__(self, text):
        self.reports.append(text)
        return self.ok


def listing(rows):
    """Return a reader coroutine factory for one fixed listing."""

    async def read():
        return rows

    return read


def test_transition_key_normalises_spaces():
    assert transition_key("running", "waiting_input") == "running_to_waiting_input"
    assert transition_key("no sessions", "running") == "no_sessions_to_running"


def test_describe_state_falls_back_to_the_raw_value():
    assert describe_state("waiting_input") == "waiting for input"
    assert describe_state("weird state") == "weird state"
    assert describe_state("") == "unknown"


def test_parse_transitions_deduplicates_and_normalises():
    assert parse_transitions("running_to_waiting_input, running_to_waiting_input") == (
        "running_to_waiting_input",
    )
    assert parse_transitions(["running_to_waiting_input", ""]) == (
        "running_to_waiting_input",
    )
    assert parse_transitions("") == ()


def test_build_report_names_the_channel_and_the_transition():
    text = build_report(
        name="demo",
        endpoint="ac.test",
        session_id="wa-1",
        previous_state="running",
        state="waiting_input",
        workspace="/tmp/work",
        observed_at_ms=0,
    )
    assert "weixin watcher" in text
    assert "State: running -> waiting for input" in text
    assert "Session ID: wa-1" in text


def test_clamp_report_caps_a_long_report():
    text = clamp_report("x" * 9000)
    assert len(text) <= 4000
    assert text.endswith("[report truncated]")


def test_first_observation_is_a_baseline_and_reports_nothing():
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing([row("wa-1", "running")]), recorder)

    assert run(watcher.tick()) == 0
    assert recorder.reports == []


def test_a_transition_is_reported_once():
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 1
    assert len(recorder.reports) == 1
    assert "running -> waiting for input" in recorder.reports[0]

    # The same state again is not a new transition.
    assert run(watcher.tick()) == 0
    assert len(recorder.reports) == 1


def test_an_unconfigured_transition_is_not_reported():
    rows = [row("wa-1", "waiting_input")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder)
    run(watcher.tick())

    rows[0] = row("wa-1", "running")
    assert run(watcher.tick()) == 0
    assert recorder.reports == []


def test_a_changed_generation_is_a_new_subject_not_a_transition():
    rows = [row("wa-1", "running", generation="1")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input", generation="2")
    assert run(watcher.tick()) == 0
    assert recorder.reports == []

    # The new generation is now the baseline, so its own transition reports.
    rows[0] = row("wa-1", "running", generation="2")
    run(watcher.tick())
    rows[0] = row("wa-1", "waiting_input", generation="2")
    assert run(watcher.tick()) == 1


def test_an_empty_listing_keeps_the_baseline():
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder)
    run(watcher.tick())

    rows.clear()
    assert run(watcher.tick()) == 0

    rows.append(row("wa-1", "waiting_input"))
    assert run(watcher.tick()) == 1


def test_a_failed_delivery_is_not_counted_as_a_report():
    rows = [row("wa-1", "running")]
    recorder = Recorder(ok=False)
    watcher = ClusterStateWatcher(listing(rows), recorder)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 0
    assert watcher.stats["reports"] == 0
    assert len(recorder.reports) == 1


def test_a_raising_delivery_does_not_break_the_loop():
    rows = [row("wa-1", "running")]

    async def boom(_text):
        raise RuntimeError("socket gone")

    watcher = ClusterStateWatcher(listing(rows), boom)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 0
    assert watcher.stats["failures"] == 1


def test_the_own_session_is_never_reported():
    """A report about the session this listener serves is skipped.

    The delivery path rejects a self-to-self injection, so reporting it would
    only produce a refusal. The skip is resolved at report time, not at
    construction, because the session id is recorded after the listener starts.
    """
    rows = [row("wa-own", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, own_session_id="")
    run(watcher.tick())

    rows[0] = row("wa-own", "waiting_input")
    assert run(watcher.tick()) == 1
    assert len(recorder.reports) == 1

    watcher.own_session_id = "wa-own"
    rows[0] = row("wa-own", "running")
    assert run(watcher.tick()) == 0
    rows[0] = row("wa-own", "waiting_input")
    assert run(watcher.tick()) == 0
    assert len(recorder.reports) == 1


def test_the_state_file_is_written_and_bounded(tmp_path):
    path = tmp_path / "state" / "watcher.json"
    rows = [row(f"wa-{index}", "running") for index in range(3)]
    watcher = ClusterStateWatcher(listing(rows), Recorder(), state_path=str(path))
    run(watcher.tick())

    assert path.exists()
    document = json.loads(path.read_text(encoding="utf-8"))
    assert len(document["sessions"]) == 3
    assert document["transitions"] == ["running_to_waiting_input"]
    assert document["stats"]["ticks"] == 1


def test_the_run_loop_survives_a_raising_reader():
    calls = {"count": 0}

    async def read():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("cli missing")
        return [row("wa-1", "running")]

    recorder = Recorder()
    watcher = ClusterStateWatcher(read, recorder, interval_s=2.0)

    async def drive():
        watcher.start()
        await asyncio.sleep(0.05)
        await watcher.stop()

    run(drive())
    assert calls["count"] >= 1


def test_the_interval_is_clamped():
    assert ClusterStateWatcher(listing([]), Recorder(), interval_s=0.1).interval_s == 2.0
    assert ClusterStateWatcher(listing([]), Recorder(), interval_s=99999).interval_s == 3600.0
    assert ClusterStateWatcher(listing([]), Recorder(), interval_s=-5).interval_s == 10.0
