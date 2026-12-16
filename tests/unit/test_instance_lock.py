'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the single-instance listener lock.

The lock exists because a socket file cannot prove that no listener is running:
a socket can be unlinked while its owner keeps polling WeChat. These tests pin
that a second listener is refused even when the socket path is gone, and that a
released lock lets the next start proceed.
'''

import os

import instance_lock
import pytest


def test_second_lock_is_refused(tmp_path):
    lock_path = str(tmp_path / "listener.lock")
    first = instance_lock.InstanceLock(lock_path)
    second = instance_lock.InstanceLock(lock_path)

    first.acquire()
    try:
        with pytest.raises(OSError):
            second.acquire()
    finally:
        first.release()


def test_lock_survives_socket_unlink(tmp_path):
    """A missing socket must not let a second listener start."""
    lock_path = str(tmp_path / "listener.lock")
    socket_path = str(tmp_path / "bridge.sock")
    first = instance_lock.InstanceLock(lock_path)
    second = instance_lock.InstanceLock(lock_path)

    first.acquire()
    try:
        # Simulate the socket being unlinked while the owner keeps running.
        open(socket_path, "w").close()
        os.unlink(socket_path)
        assert not os.path.exists(socket_path)
        with pytest.raises(OSError):
            second.acquire()
    finally:
        first.release()


def test_release_allows_next_start(tmp_path):
    lock_path = str(tmp_path / "listener.lock")
    first = instance_lock.InstanceLock(lock_path)
    second = instance_lock.InstanceLock(lock_path)

    first.acquire()
    first.release()
    second.acquire()
    second.release()


def test_release_without_acquire_is_safe(tmp_path):
    lock = instance_lock.InstanceLock(str(tmp_path / "listener.lock"))
    lock.release()


def test_lock_records_owner_pid(tmp_path):
    lock_path = str(tmp_path / "listener.lock")
    lock = instance_lock.InstanceLock(lock_path)
    lock.acquire()
    try:
        with open(lock_path, "r", encoding="utf-8") as handle:
            assert handle.read().strip() == str(os.getpid())
    finally:
        lock.release()


def test_lock_creates_missing_state_directory(tmp_path):
    lock_path = str(tmp_path / "nested" / "state" / "listener.lock")
    lock = instance_lock.InstanceLock(lock_path)
    lock.acquire()
    try:
        assert os.path.exists(lock_path)
    finally:
        lock.release()
