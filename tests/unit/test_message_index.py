'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Unit tests for the persistent msg_id to text index.

These tests pin the properties the quote fix depends on: an entry survives a
restart, the store stays bounded, a broken file never raises, and the file is
owner-only because it holds conversation text.
'''

import json
import os
import stat

import message_index


def _log_sink():
    """Return a log callback that collects lines in a list."""
    lines = []
    return lines, lines.append


def test_record_then_lookup_returns_the_text(tmp_path):
    lines, log = _log_sink()
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), log)

    index.record("7531525467321418760", "the quoted body", "text")

    assert index.lookup("7531525467321418760") == "the quoted body"
    assert lines == []


def test_lookup_of_an_unknown_id_returns_none(tmp_path):
    _, log = _log_sink()
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), log)

    assert index.lookup("never-seen") is None


def test_entries_survive_a_restart(tmp_path):
    path = str(tmp_path / "messages.json")
    _, log = _log_sink()
    message_index.MessageIndex(path, log).record("m1", "first body", "text")

    reopened = message_index.MessageIndex(path, log)

    assert reopened.lookup("m1") == "first body"


def test_recording_the_same_id_updates_instead_of_duplicating(tmp_path):
    _, log = _log_sink()
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), log)

    index.record("m1", "old body", "text")
    index.record("m1", "new body", "text")

    assert index.lookup("m1") == "new body"
    assert len(index.entries()) == 1


def test_the_store_drops_the_oldest_entry_at_the_bound(tmp_path):
    _, log = _log_sink()
    index = message_index.MessageIndex(
        str(tmp_path / "messages.json"), log, max_entries=3
    )

    for number in range(5):
        index.record(f"m{number}", f"body {number}", "text")

    assert [entry["msg_id"] for entry in index.entries()] == ["m4", "m3", "m2"]
    assert index.lookup("m0") is None


def test_a_broken_file_is_reported_and_treated_as_empty(tmp_path):
    path = tmp_path / "messages.json"
    path.write_text("{not json", encoding="utf-8")
    lines, log = _log_sink()

    index = message_index.MessageIndex(str(path), log)

    assert index.entries() == []
    assert any("could not read message index" in line for line in lines)


def test_a_file_without_a_messages_list_is_reported(tmp_path):
    path = tmp_path / "messages.json"
    path.write_text(json.dumps({"other": 1}), encoding="utf-8")
    lines, log = _log_sink()

    index = message_index.MessageIndex(str(path), log)

    assert index.entries() == []
    assert any("no usable messages list" in line for line in lines)


def test_unusable_entries_are_dropped_on_load(tmp_path):
    path = tmp_path / "messages.json"
    path.write_text(
        json.dumps(
            {
                "messages": [
                    {"msg_id": "good", "text": "kept", "kind": "text"},
                    {"msg_id": "", "text": "no id"},
                    {"msg_id": "no-text"},
                    "not a dict",
                ]
            }
        ),
        encoding="utf-8",
    )
    _, log = _log_sink()

    index = message_index.MessageIndex(str(path), log)

    assert [entry["msg_id"] for entry in index.entries()] == ["good"]


def test_the_index_file_is_owner_only(tmp_path):
    path = tmp_path / "messages.json"
    _, log = _log_sink()

    message_index.MessageIndex(str(path), log).record("m1", "secret body", "text")

    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600


def test_a_missing_directory_is_created(tmp_path):
    path = tmp_path / "nested" / "deeper" / "messages.json"
    _, log = _log_sink()

    message_index.MessageIndex(str(path), log).record("m1", "body", "text")

    assert os.path.exists(path)


def test_an_empty_id_or_text_is_not_recorded(tmp_path):
    _, log = _log_sink()
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), log)

    index.record("", "body", "text")
    index.record("m1", "", "text")

    assert index.entries() == []


def test_entries_returns_a_copy(tmp_path):
    _, log = _log_sink()
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), log)
    index.record("m1", "body", "text")

    index.entries()[0]["text"] = "mutated"

    assert index.lookup("m1") == "body"
