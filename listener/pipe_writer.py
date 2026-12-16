'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Deliver one inbound WeChat message into a TopsailAI session FIFO.

The framing mirrors topsailai.cli.cli_topsailai.runtime_pipe.format_pipe_payload:
the message text, a newline, then a standalone EOF line. The agent input loop
reads until that EOF marker, so a message that itself contains a standalone EOF
line would end the turn early. Such lines are neutralised before writing.

Opening a FIFO for writing blocks until a reader attaches, so every open and
write here runs under one absolute deadline and never blocks the caller forever.
'''

import errno
import os
import select
import time

EOF_MARKER = "EOF"
WRITE_CHUNK = 65536


class PipeDeliveryError(Exception):
    """Raised when a message cannot be delivered to the session FIFO."""

    def __init__(self, reason: str, detail: str, written: int = 0) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.written = written


def _neutralise_eof_lines(message: str) -> str:
    """Replace standalone EOF lines so they cannot terminate the agent turn.

    Args:
        message (str): The raw message text.

    Returns:
        str: The text with every standalone EOF line replaced by a marker.
    """
    lines = message.splitlines()
    if not any(line.strip() == EOF_MARKER for line in lines):
        return message
    return "\n".join(
        "[EOF]" if line.strip() == EOF_MARKER else line for line in lines
    )


def format_payload(message: str) -> bytes:
    """Build the exact byte payload the agent input loop expects.

    Args:
        message (str): The message text to deliver.

    Returns:
        bytes: The UTF-8 payload ending with a standalone EOF line.

    Raises:
        PipeDeliveryError: When the message is empty or not valid UTF-8.
    """
    if not isinstance(message, str) or not message.strip():
        raise PipeDeliveryError("usage_error", "message must be non-empty text")

    safe = _neutralise_eof_lines(message)
    framed = safe + ("" if safe.endswith("\n") else "\n") + EOF_MARKER + "\n"
    try:
        return framed.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PipeDeliveryError("usage_error", "message is not valid UTF-8") from error


def _remaining(deadline: float, written: int) -> float:
    """Return the time left before the deadline, or raise when it has passed.

    Args:
        deadline (float): Absolute monotonic deadline.
        written (int): Bytes written so far, reported on failure.

    Returns:
        float: Seconds remaining, always positive.

    Raises:
        PipeDeliveryError: When the deadline has already passed.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PipeDeliveryError("timeout", "deadline passed", written)
    return remaining


def _open_fifo(pipe_path: str, deadline: float) -> int:
    """Open the FIFO for writing, waiting for a reader until the deadline.

    A FIFO with no reader fails with ENXIO when opened non-blocking, so this
    retries instead of blocking forever.

    Args:
        pipe_path (str): Absolute path of the session FIFO.
        deadline (float): Absolute monotonic deadline.

    Returns:
        int: The writable file descriptor.

    Raises:
        PipeDeliveryError: When the FIFO is missing or no reader appears.
    """
    while True:
        try:
            return os.open(pipe_path, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as error:
            if error.errno == errno.ENXIO:
                if time.monotonic() >= deadline:
                    raise PipeDeliveryError(
                        "no_reader",
                        f"no process is reading {pipe_path}",
                    ) from error
                time.sleep(min(0.05, _remaining(deadline, 0)))
                continue
            if error.errno == errno.ENOENT:
                raise PipeDeliveryError(
                    "missing_pipe",
                    f"{pipe_path} does not exist",
                ) from error
            raise PipeDeliveryError(
                "open_failed",
                f"{type(error).__name__}: {error}",
            ) from error


def _write_all(fd: int, payload: bytes, deadline: float) -> int:
    """Write the whole payload, yielding on backpressure until the deadline.

    Args:
        fd (int): Writable FIFO descriptor.
        payload (bytes): The framed payload.
        deadline (float): Absolute monotonic deadline.

    Returns:
        int: Total bytes written.

    Raises:
        PipeDeliveryError: When the deadline passes or the write fails.
    """
    written = 0
    view = memoryview(payload)

    while written < len(payload):
        try:
            written += os.write(fd, view[written:written + WRITE_CHUNK])
            continue
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise PipeDeliveryError(
                    "write_failed",
                    f"{type(error).__name__}: {error}",
                    written,
                ) from error

        remaining = _remaining(deadline, written)
        select.select([], [fd], [], min(0.05, remaining))

    return written


def deliver(pipe_path: str, message: str, timeout_s: float = 5.0) -> int:
    """Deliver one message to a session FIFO under a single deadline.

    Args:
        pipe_path (str): Absolute path of the session FIFO.
        message (str): The message text to deliver.
        timeout_s (float): Total time allowed for open and write.

    Returns:
        int: Number of bytes written.

    Raises:
        PipeDeliveryError: When the path is invalid or delivery fails.
    """
    if not isinstance(pipe_path, str) or not os.path.isabs(pipe_path):
        raise PipeDeliveryError("usage_error", "pipe path must be absolute")
    if not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise PipeDeliveryError("usage_error", "timeout must be positive")

    payload = format_payload(message)
    deadline = time.monotonic() + float(timeout_s)

    fd = _open_fifo(pipe_path, deadline)
    try:
        return _write_all(fd, payload, deadline)
    finally:
        os.close(fd)
