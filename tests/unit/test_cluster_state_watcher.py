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
import time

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
    watcher = ClusterStateWatcher(listing([row("wa-1", "running")]), recorder, recheck_delay_s=0)

    assert run(watcher.tick()) == 0
    assert recorder.reports == []


def test_a_transition_is_reported_once():
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 1
    assert len(recorder.reports) == 1
    assert "running -> waiting for input" in recorder.reports[0]

    # The same state again is not a new transition.
    assert run(watcher.tick()) == 0
    assert len(recorder.reports) == 1


def test_an_unconfigured_transition_is_not_reported():
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)
    run(watcher.tick())

    rows[0] = row("wa-1", "stopped")
    assert run(watcher.tick()) == 0
    assert recorder.reports == []


def test_a_new_session_first_observed_in_the_target_state_is_reported():
    """A session that finishes its first turn inside one poll interval is reported.

    The watcher never sees the previous state, so the state it appears in is
    matched against the target of each configured transition instead.
    """
    rows = [row("wa-new", "waiting_input")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)

    assert run(watcher.tick()) == 1
    assert len(recorder.reports) == 1
    assert "new session -> waiting for input" in recorder.reports[0]

    # The same state again is not a new report.
    assert run(watcher.tick()) == 0
    assert len(recorder.reports) == 1


def test_a_new_session_first_observed_running_is_a_silent_baseline():
    rows = [row("wa-new", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)

    assert run(watcher.tick()) == 0
    assert recorder.reports == []


def test_a_restart_does_not_re_report_a_known_session(tmp_path):
    """The persisted state file is the restart baseline."""
    path = tmp_path / "watcher.json"
    rows = [row("wa-1", "waiting_input")]
    first = ClusterStateWatcher(listing(rows), Recorder(), state_path=str(path), recheck_delay_s=0)
    assert run(first.tick()) == 1

    recorder = Recorder()
    second = ClusterStateWatcher(listing(rows), recorder, state_path=str(path), recheck_delay_s=0)
    assert run(second.tick()) == 0
    assert recorder.reports == []


def test_a_reported_transition_runs_the_bound_hooks():
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    calls = []

    def run_hooks(transition, payload):
        calls.append((transition, payload))
        return 1

    watcher = ClusterStateWatcher(listing(rows), recorder, run_hooks=run_hooks, recheck_delay_s=0)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 1
    assert len(calls) == 1
    transition, payload = calls[0]
    assert transition == "running_to_waiting_input"
    assert payload["session_id"] == "wa-1"
    assert payload["previous_state"] == "running"
    assert payload["state"] == "waiting_input"
    assert "running -> waiting for input" in payload["report"]
    assert watcher.stats["hook_dispatches"] == 1


def test_a_raising_hook_does_not_change_the_report_outcome():
    rows = [row("wa-1", "running")]
    recorder = Recorder()

    def run_hooks(_transition, _payload):
        raise RuntimeError("hook runner exploded")

    watcher = ClusterStateWatcher(listing(rows), recorder, run_hooks=run_hooks, recheck_delay_s=0)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 1
    assert len(recorder.reports) == 1
    assert watcher.stats["reports"] == 1


def test_a_changed_generation_is_a_new_subject_not_a_transition():
    rows = [row("wa-1", "running", generation="1")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)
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
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)
    run(watcher.tick())

    rows.clear()
    assert run(watcher.tick()) == 0

    rows.append(row("wa-1", "waiting_input"))
    assert run(watcher.tick()) == 1


def test_a_failed_delivery_is_not_counted_as_a_report():
    rows = [row("wa-1", "running")]
    recorder = Recorder(ok=False)
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0)
    run(watcher.tick())

    rows[0] = row("wa-1", "waiting_input")
    assert run(watcher.tick()) == 0
    assert watcher.stats["reports"] == 0
    assert len(recorder.reports) == 1


def test_a_raising_delivery_does_not_break_the_loop():
    rows = [row("wa-1", "running")]

    async def boom(_text):
        raise RuntimeError("socket gone")

    watcher = ClusterStateWatcher(listing(rows), boom, recheck_delay_s=0)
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
    watcher = ClusterStateWatcher(listing(rows), recorder, own_session_id="", recheck_delay_s=0)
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
    watcher = ClusterStateWatcher(listing(rows), Recorder(), state_path=str(path), recheck_delay_s=0)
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
    watcher = ClusterStateWatcher(read, recorder, interval_s=2.0, recheck_delay_s=0)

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


class SequenceReader:
    """Return one listing per call, repeating the last one."""

    def __init__(self, listings):
        self._listings = list(listings)
        self.calls = 0

    async def __call__(self):
        index = min(self.calls, len(self._listings) - 1)
        self.calls += 1
        return self._listings[index]


async def settle(watcher):
    """Wait for every pending confirmation to finish."""
    pending = list(watcher._recheck_tasks)
    if pending:
        await asyncio.gather(*pending)


def test_a_waiting_input_transition_is_delivered_after_the_recheck():
    """The report is withheld until the delay elapses, then delivered."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        assert recorder.reports == []
        await settle(watcher)

    run(drive())
    assert len(recorder.reports) == 1
    assert "running -> waiting for input" in recorder.reports[0]
    assert watcher.stats["rechecks"] == 1
    assert watcher.stats["recheck_drops"] == 0


def test_a_waiting_input_transition_is_dropped_when_the_session_moved_on():
    """A session that resumed during the wait is not reported."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    reader = SequenceReader([rows, [row("wa-1", "waiting_input")], [row("wa-1", "running")]])
    watcher = ClusterStateWatcher(reader, recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        await settle(watcher)

    run(drive())
    assert recorder.reports == []
    assert watcher.stats["recheck_drops"] == 1
    assert watcher.stats["reports"] == 0


def test_a_waiting_input_transition_is_dropped_when_the_generation_changed():
    """A replacement process is not the session that blocked on input."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    reader = SequenceReader(
        [rows, [row("wa-1", "waiting_input")], [row("wa-1", "waiting_input", generation="2")]]
    )
    watcher = ClusterStateWatcher(reader, recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        await settle(watcher)

    run(drive())
    assert recorder.reports == []
    assert watcher.stats["recheck_drops"] == 1


def test_a_waiting_input_transition_is_dropped_when_the_session_vanished():
    """A session that left the listing is not reported."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    reader = SequenceReader([rows, [row("wa-1", "waiting_input")], [row("wa-other", "running")]])
    watcher = ClusterStateWatcher(reader, recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        await settle(watcher)

    run(drive())
    assert recorder.reports == []
    assert watcher.stats["recheck_drops"] == 1


def test_a_failed_recheck_delivers_the_report():
    """A failed query is not evidence the session left waiting_input."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    calls = {"count": 0}

    async def read():
        calls["count"] += 1
        if calls["count"] == 3:
            raise RuntimeError("cli missing")
        if calls["count"] == 2:
            return [row("wa-1", "waiting_input")]
        return rows

    watcher = ClusterStateWatcher(read, recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        await settle(watcher)

    run(drive())
    assert len(recorder.reports) == 1
    assert watcher.stats["failures"] == 1
    assert watcher.stats["recheck_drops"] == 0


def test_an_empty_recheck_listing_delivers_the_report():
    """An empty listing is not evidence the session left waiting_input."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    reader = SequenceReader([rows, [row("wa-1", "waiting_input")], []])
    watcher = ClusterStateWatcher(reader, recorder, recheck_delay_s=0.01)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        await settle(watcher)

    run(drive())
    assert len(recorder.reports) == 1
    assert watcher.stats["recheck_drops"] == 0


def test_tick_does_not_wait_for_the_recheck_delay():
    """The poll loop returns immediately while the confirmation sleeps."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=5.0)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        started = time.monotonic()
        assert await watcher.tick() == 0
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        await watcher.stop()

    run(drive())
    assert recorder.reports == []


def test_stop_cancels_a_pending_recheck():
    """A confirmation still waiting is cancelled, so nothing is delivered."""
    rows = [row("wa-1", "running")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(listing(rows), recorder, recheck_delay_s=5.0)

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "waiting_input")
        assert await watcher.tick() == 0
        assert len(watcher._recheck_tasks) == 1
        await watcher.stop()
        assert watcher._recheck_tasks == set()

    run(drive())
    assert recorder.reports == []


def test_a_non_waiting_input_transition_is_not_rechecked():
    """Only waiting_input is confirmed; another transition is delivered at once."""
    rows = [row("wa-1", "failed")]
    recorder = Recorder()
    watcher = ClusterStateWatcher(
        listing(rows),
        recorder,
        transitions="failed_to_running",
        recheck_delay_s=30.0,
    )

    async def drive():
        await watcher.tick()
        rows[0] = row("wa-1", "running")
        assert await watcher.tick() == 1
        assert len(recorder.reports) == 1
        assert watcher.stats["rechecks"] == 0

    run(drive())


def test_the_recheck_delay_is_clamped():
    """Zero disables the re-read; a negative or huge value is bounded."""
    assert ClusterStateWatcher(listing([]), Recorder(), recheck_delay_s=0).recheck_delay_s == 0.0
    assert (
        ClusterStateWatcher(listing([]), Recorder(), recheck_delay_s=-5).recheck_delay_s
        == 30.0
    )
    assert (
        ClusterStateWatcher(listing([]), Recorder(), recheck_delay_s=99999).recheck_delay_s
        == 3600.0
    )
