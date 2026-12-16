'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Guarantee that only one listener owns the bot token and poll cursor.

The bridge socket alone cannot prove that no listener is running. A socket file
can be unlinked while its owner keeps polling WeChat, so a second instance would
bind a fresh socket at the same path and both processes would then compete for
the same getupdates cursor, duplicating or losing messages.

A lock file held with flock() closes that gap: the lock lives on the open file
description, not on the path, so unlinking or replacing the socket cannot
release it. The kernel drops the lock when the owning process exits, so a crash
never leaves a lock that blocks the next start.
'''

import fcntl
import os


class InstanceLock:
    """An exclusive, process-scoped lock over the listener state directory."""

    def __init__(self, path: str) -> None:
        """Record the lock path without touching the filesystem.

        Args:
            path (str): Absolute path of the lock file.
        """
        self._path = path
        self._fd = -1

    @property
    def path(self) -> str:
        """Return the lock file path."""
        return self._path

    def acquire(self) -> None:
        """Take the lock, or fail when another listener already holds it.

        Raises:
            OSError: When another process holds the lock, or the file cannot be
                opened. The message names the owning pid when it is readable.
        """
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)

        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            owner = _read_pid(fd)
            os.close(fd)
            raise OSError(
                f"another weixin listener already holds {self._path}"
                + (f" (pid {owner})" if owner else "")
                + "; refusing to start a second poller"
            ) from None

        # The pid is diagnostic only. The lock itself is what excludes others.
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        self._fd = fd

    def release(self) -> None:
        """Release the lock. Safe to call when it was never acquired."""
        if self._fd < 0:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = -1


def _read_pid(fd: int) -> str:
    """Read the pid recorded by the current lock owner.

    Args:
        fd (int): Open descriptor of the lock file.

    Returns:
        str: The recorded pid, or an empty string when it cannot be read.
    """
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return os.read(fd, 32).decode("utf-8", "replace").strip()
    except OSError:
        return ""
