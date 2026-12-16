'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the bounded history of launched agent sessions.
'''

import json
import os

import session_history


class RecordingLog:
    """Collect log lines so a test can assert what was reported."""

    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)


def _history(tmp_path, max_entries=5):
    log = RecordingLog()
    path = os.path.join(str(tmp_path), "agent.sessions.json")
    return session_history.SessionHistory(path, log, max_entries=max_entries), log, path


def test_history_is_bounded_to_the_limit(tmp_path):
    history, _, _ = _history(tmp_path, max_entries=5)
    for index in range(9):
        history.record(f"wa-{index}", now_ms=1000 + index)

    records = history.records()
    assert len(records) == 5
    assert [record.session_id for record in records] == [
        "wa-8",
        "wa-7",
        "wa-6",
        "wa-5",
        "wa-4",
    ]


def test_history_keeps_newest_first(tmp_path):
    history, _, _ = _history(tmp_path)
    history.record("wa-old", now_ms=1000)
    history.record("wa-new", now_ms=2000)

    assert [record.session_id for record in history.records()] == ["wa-new", "wa-old"]


def test_history_updates_instead_of_duplicating(tmp_path):
    history, _, _ = _history(tmp_path)
    history.record("wa-1", now_ms=1000)
    history.record("wa-1", pid=4242, process_generation=7, now_ms=2000)

    records = history.records()
    assert len(records) == 1
    assert records[0].pid == 4242
    assert records[0].process_generation == 7


def test_history_keeps_known_fields_on_later_observation(tmp_path):
    history, _, _ = _history(tmp_path)
    history.record("wa-1", pid=4242, process_generation=7, now_ms=1000)
    history.record("wa-1", now_ms=2000)

    record = history.records()[0]
    assert record.pid == 4242
    assert record.process_generation == 7
    assert record.recorded_at_ms == 2000


def test_history_survives_target_file_deletion(tmp_path):
    history, _, path = _history(tmp_path)
    history.record("wa-1", pid=4242, process_generation=7, now_ms=1000)

    target_path = os.path.join(str(tmp_path), "agent.target.json")
    with open(target_path, "w", encoding="utf-8") as handle:
        json.dump({"session_id": "wa-1", "pid": 4242, "process_generation": 7}, handle)
    os.unlink(target_path)

    reloaded = session_history.SessionHistory(path, RecordingLog())
    assert [record.session_id for record in reloaded.records()] == ["wa-1"]


def test_history_tolerates_missing_file(tmp_path):
    history, log, _ = _history(tmp_path)
    assert history.records() == []
    assert log.lines == []


def test_history_tolerates_malformed_file(tmp_path):
    log = RecordingLog()
    path = os.path.join(str(tmp_path), "agent.sessions.json")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")

    history = session_history.SessionHistory(path, log)
    assert history.records() == []
    assert any("could not read session history" in line for line in log.lines)


def test_history_ignores_entries_without_session_id(tmp_path):
    log = RecordingLog()
    path = os.path.join(str(tmp_path), "agent.sessions.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"sessions": [{"pid": 1}, {"session_id": ""}, {"session_id": "wa-ok"}]}, handle)

    history = session_history.SessionHistory(path, log)
    assert [record.session_id for record in history.records()] == ["wa-ok"]


def test_history_ignores_empty_session_id(tmp_path):
    history, _, _ = _history(tmp_path)
    history.record("", now_ms=1000)
    assert history.records() == []


def test_history_records_returns_a_copy(tmp_path):
    history, _, _ = _history(tmp_path)
    history.record("wa-1", now_ms=1000)
    history.records().clear()
    assert len(history.records()) == 1


def test_history_persists_across_instances(tmp_path):
    history, _, path = _history(tmp_path)
    history.record("wa-1", pid=11, process_generation=3, now_ms=1000)
    history.record("wa-2", pid=22, process_generation=4, now_ms=2000)

    reloaded = session_history.SessionHistory(path, RecordingLog())
    assert [record.session_id for record in reloaded.records()] == ["wa-2", "wa-1"]
    assert reloaded.records()[0].pid == 22


def test_history_zero_limit_falls_back_to_default(tmp_path):
    history, _, _ = _history(tmp_path, max_entries=0)
    for index in range(session_history.DEFAULT_MAX_ENTRIES + 3):
        history.record(f"wa-{index}", now_ms=1000 + index)

    assert len(history.records()) == session_history.DEFAULT_MAX_ENTRIES
