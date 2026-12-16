'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the session FIFO writer.

The framing must match TopsailAI's runtime_pipe exactly, because the agent
input loop reads until a standalone EOF line. A mismatch would either hang the
turn or truncate the message.
'''

import os
import stat

import pipe_writer
import pytest


def test_payload_matches_topsailai_framing():
    assert pipe_writer.format_payload("hello") == b"hello\nEOF\n"


def test_payload_keeps_existing_trailing_newline():
    assert pipe_writer.format_payload("hello\n") == b"hello\nEOF\n"


def test_payload_neutralises_standalone_eof_line():
    payload = pipe_writer.format_payload("a\nEOF\nb")
    assert payload == b"a\n[EOF]\nb\nEOF\n"
    assert payload.count(b"\nEOF\n") == 1


def test_payload_rejects_empty_text():
    with pytest.raises(pipe_writer.PipeDeliveryError) as error:
        pipe_writer.format_payload("   ")
    assert error.value.reason == "usage_error"


def test_deliver_rejects_relative_path():
    with pytest.raises(pipe_writer.PipeDeliveryError) as error:
        pipe_writer.deliver("relative.pipe", "hi")
    assert error.value.reason == "usage_error"


def test_deliver_rejects_non_positive_timeout():
    with pytest.raises(pipe_writer.PipeDeliveryError) as error:
        pipe_writer.deliver("/tmp/x.pipe", "hi", timeout_s=0)
    assert error.value.reason == "usage_error"


def test_deliver_reports_missing_pipe(tmp_path):
    missing = str(tmp_path / "absent.session.pipe")
    with pytest.raises(pipe_writer.PipeDeliveryError) as error:
        pipe_writer.deliver(missing, "hi", timeout_s=0.2)
    assert error.value.reason == "missing_pipe"


def test_deliver_reports_no_reader(tmp_path):
    fifo = tmp_path / "idle.session.pipe"
    os.mkfifo(fifo)
    with pytest.raises(pipe_writer.PipeDeliveryError) as error:
        pipe_writer.deliver(str(fifo), "hi", timeout_s=0.2)
    assert error.value.reason == "no_reader"


def test_deliver_writes_framed_payload(tmp_path):
    fifo = tmp_path / "live.session.pipe"
    os.mkfifo(fifo)
    assert stat.S_ISFIFO(os.stat(fifo).st_mode)

    reader = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        written = pipe_writer.deliver(str(fifo), "hello", timeout_s=2.0)
        data = os.read(reader, 4096)
    finally:
        os.close(reader)

    assert written == len(b"hello\nEOF\n")
    assert data == b"hello\nEOF\n"
