'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Size-bounded log file for the weixin listener.

The listener runs for weeks, so an unbounded log would eventually fill the
disk. Rotation is implemented here rather than delegated to logrotate, because
logrotate is not portable and may not be installed.

Every deletion is logged to stderr so the removal is observable even though the
file it refers to is gone.
'''

import os
import sys
import threading
import time


class RotatingLog:
    """Append-only log that rotates by size and keeps a bounded backup count."""

    def __init__(self, path: str, max_bytes: int, backups: int) -> None:
        """Store the rotation policy.

        Args:
            path (str): Absolute path of the active log file.
            max_bytes (int): Size at which the file is rotated.
            backups (int): How many rotated files to keep.
        """
        self._path = path
        self._max_bytes = max_bytes
        self._backups = backups
        self._lock = threading.Lock()

        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, mode=0o700, exist_ok=True)

    def write(self, message: str) -> None:
        """Append one timestamped line, rotating first when the file is full.

        Args:
            message (str): The line to record.
        """
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {message}\n"
        with self._lock:
            self._rotate_if_needed()
            try:
                with open(self._path, "a", encoding="utf-8") as handle:
                    handle.write(line)
            except OSError as error:
                sys.stderr.write(f"[weixin-listener] log write failed: {error}\n")

    def _rotate_if_needed(self) -> None:
        """Rotate the log when it reaches the size limit."""
        try:
            size = os.path.getsize(self._path)
        except FileNotFoundError:
            return
        if size < self._max_bytes:
            return

        for index in range(self._backups, 0, -1):
            older = f"{self._path}.{index}"
            newer = f"{self._path}.{index - 1}" if index > 1 else self._path
            if not os.path.exists(newer):
                continue
            if index == self._backups:
                self._remove(older)
            try:
                os.replace(newer, older)
            except OSError as error:
                sys.stderr.write(f"[weixin-listener] log rotate failed: {error}\n")

    def _remove(self, path: str) -> None:
        """Delete one rotated log file and report the deletion.

        Args:
            path (str): Absolute path of the file to delete.
        """
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError as error:
            sys.stderr.write(f"[weixin-listener] log delete failed: {error}\n")
            return
        sys.stderr.write(f"[weixin-listener] removed rotated log {path}\n")
