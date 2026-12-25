'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Unit tests for the `/load` host load source.

These tests pin the rules that keep the answer honest and bounded:

1. A reading the kernel did not report is named as not reported, never rendered
   as zero, because zero is a real measurement.
2. Every probe is bounded by one shared deadline, so a stalled read cannot hold
   the conversation and cannot multiply the bound by the number of files.
3. Only aggregate kernel counters are read; no process entry is opened, so no
   command line, argument, or credential can reach the reply.
4. Memory pressure is reported only when the kernel exposes PSI; a kernel
   without it is not a failure.

A control test fails when `/load` is removed from the registry or the module is
dropped from the package allowlist, so the suite cannot pass by doing nothing.
'''

import os
import re
import time

import pytest

import host_load
import slash_commands

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MAKEFILE_PATH = os.path.join(PROJECT_DIR, "Makefile")
HOST_LOAD_PATH = os.path.join(PROJECT_DIR, "listener", "host_load.py")

LOADAVG_BODY = "0.50 0.75 1.00 2/300 12345\n"
UPTIME_BODY = "90061.00 180000.00\n"
MEMINFO_BODY = (
    "MemTotal:       16000000 kB\n"
    "MemFree:         1000000 kB\n"
    "MemAvailable:    8000000 kB\n"
    "SwapTotal:       2000000 kB\n"
    "SwapFree:        1500000 kB\n"
)
PSI_BODY = (
    "some avg10=0.25 avg60=0.50 avg300=0.75 total=12345\n"
    "full avg10=0.10 avg60=0.20 avg300=0.30 total=6789\n"
)


def _write(tmp_path, name: str, body: str) -> str:
    """Write one fixture file and return its absolute path.

    Args:
        tmp_path (pathlib.Path): Per-test temporary directory.
        name (str): File name.
        body (str): File content.

    Returns:
        str: Absolute path of the written file.
    """
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def _collect(tmp_path, **overrides):
    """Collect one reading from fixture files.

    Args:
        tmp_path (pathlib.Path): Per-test temporary directory.
        **overrides: Keyword arguments forwarded to `collect_load`.

    Returns:
        host_load.LoadFacts: The reading.
    """
    kwargs = {
        "timeout_s": 2.0,
        "loadavg_path": _write(tmp_path, "loadavg", LOADAVG_BODY),
        "uptime_path": _write(tmp_path, "uptime", UPTIME_BODY),
        "meminfo_path": _write(tmp_path, "meminfo", MEMINFO_BODY),
        "psi_path": _write(tmp_path, "psi", PSI_BODY),
        "disk_path": str(tmp_path),
        "cpu_count_fn": lambda: 4,
    }
    kwargs.update(overrides)
    return host_load.collect_load(**kwargs)


def test_collect_load_reads_every_field(tmp_path):
    """A complete fixture yields every measurement."""
    facts = _collect(tmp_path)

    assert facts.uptime_s == pytest.approx(90061.0)
    assert (facts.load1, facts.load5, facts.load15) == (0.5, 0.75, 1.0)
    assert facts.cores == 4
    assert facts.mem_total_kb == 16000000
    assert facts.mem_available_kb == 8000000
    assert facts.swap_total_kb == 2000000
    assert facts.swap_free_kb == 1500000
    assert facts.psi_some_avg10 == pytest.approx(0.25)
    assert facts.psi_full_avg10 == pytest.approx(0.10)
    assert facts.disk_total_bytes is not None
    assert facts.disk_free_bytes is not None
    assert facts.timed_out == ()
    assert facts.failed == ()


def test_render_load_is_one_fact_per_line(tmp_path):
    """The reply is plain text, one fact per line, readable on a phone."""
    text = host_load.render_load(_collect(tmp_path))
    lines = text.split("\n")

    assert lines[0] == "host load"
    assert lines[1] == "uptime: 1d 1h"
    assert lines[2] == "load: 0.50 0.75 1.00 (1/5/15)"
    assert lines[3] == "cores: 4 · per core 0.12"
    assert lines[4] == "memory: 15.3G total · 7.6G available · used 50.0%"
    assert lines[5] == "swap: 1.9G total · 488.3M used"
    assert lines[6].startswith("disk /: ")
    assert lines[7] == "pressure: some 0.25 · full 0.10 (avg10)"


def test_missing_loadavg_is_named_not_zero(tmp_path):
    """A missing loadavg file is reported as failed, never as zero load."""
    facts = _collect(tmp_path, loadavg_path=str(tmp_path / "absent"))

    assert "loadavg" in facts.failed
    assert facts.load1 is None
    text = host_load.render_load(facts)
    assert "load: not reported" in text
    assert "failed: loadavg" in text


def test_invalid_loadavg_is_named_not_zero(tmp_path):
    """An unparsable loadavg file is reported as failed, never as zero."""
    path = _write(tmp_path, "bad-loadavg", "not-a-number 0.5 1.0\n")
    facts = _collect(tmp_path, loadavg_path=path)

    assert "loadavg" in facts.failed
    assert facts.load1 is None
    assert "load: not reported" in host_load.render_load(facts)


def test_short_loadavg_is_not_reported(tmp_path):
    """A loadavg line with fewer than three fields reports nothing."""
    path = _write(tmp_path, "short-loadavg", "0.50 0.75\n")
    facts = _collect(tmp_path, loadavg_path=path)

    assert facts.load1 is None
    assert "load: not reported" in host_load.render_load(facts)


def test_missing_meminfo_is_named_not_zero(tmp_path):
    """A missing meminfo file leaves memory and swap not reported."""
    facts = _collect(tmp_path, meminfo_path=str(tmp_path / "absent"))

    assert "meminfo" in facts.failed
    assert facts.mem_total_kb is None
    text = host_load.render_load(facts)
    assert "memory: not reported total · not reported available · used not reported" in text
    assert "swap: not reported total · not reported used" in text


def test_meminfo_skips_an_unparsable_line(tmp_path):
    """One bad line must not hide the other counters."""
    body = "MemTotal:       16000000 kB\nMemAvailable:   oops kB\nSwapTotal: 1000 kB\n"
    path = _write(tmp_path, "bad-meminfo", body)
    facts = _collect(tmp_path, meminfo_path=path)

    assert facts.mem_total_kb == 16000000
    assert facts.mem_available_kb is None
    assert facts.swap_total_kb == 1000
    assert "used not reported" in host_load.render_load(facts)


def test_missing_psi_is_not_a_failure(tmp_path):
    """A kernel without PSI reports pressure as not reported, not as failed."""
    facts = _collect(tmp_path, psi_path=str(tmp_path / "absent"))

    assert facts.psi_some_avg10 is None
    assert facts.psi_full_avg10 is None
    assert "psi" not in facts.failed
    assert "pressure: not reported" in host_load.render_load(facts)


def test_disk_stat_failure_is_named_not_zero(tmp_path, monkeypatch):
    """A failing statvfs is reported as failed, never as zero disk."""

    def broken_statvfs(_path):
        raise OSError("statvfs failed")

    monkeypatch.setattr(host_load.os, "statvfs", broken_statvfs)
    facts = _collect(tmp_path)

    assert "disk" in facts.failed
    assert facts.disk_total_bytes is None
    text = host_load.render_load(facts)
    assert "disk /: not reported total · not reported free · used not reported" in text
    assert "failed: disk" in text


def test_a_stalled_probe_is_bounded_by_the_shared_deadline(tmp_path, monkeypatch):
    """A probe that never returns is cut off and named as timed out."""
    real_read = host_load.read_loadavg

    def slow_read(path):
        time.sleep(0.5)
        return real_read(path)

    monkeypatch.setattr(host_load, "read_loadavg", slow_read)
    started = time.monotonic()
    facts = _collect(tmp_path, timeout_s=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 0.4
    assert "loadavg" in facts.timed_out
    assert facts.load1 is None
    assert "timed out: loadavg" in host_load.render_load(facts)


def test_a_zero_budget_marks_every_probe_timed_out(tmp_path):
    """An exhausted budget names the probes instead of waiting on them."""
    facts = _collect(tmp_path, timeout_s=0.0)

    assert facts.timed_out
    assert facts.load1 is None
    assert facts.mem_total_kb is None


def test_memory_warning_threshold(tmp_path):
    """Memory at or above the threshold earns a warning; below it does not."""
    high = _write(
        tmp_path,
        "high-meminfo",
        "MemTotal: 1000 kB\nMemAvailable: 50 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
    )
    facts = _collect(tmp_path, meminfo_path=high)
    assert "warning: memory is 95.0% used" in host_load.render_load(facts)

    low = _write(
        tmp_path,
        "low-meminfo",
        "MemTotal: 1000 kB\nMemAvailable: 500 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
    )
    facts = _collect(tmp_path, meminfo_path=low)
    assert "warning:" not in host_load.render_load(facts)


def test_psi_warning_threshold(tmp_path):
    """Memory pressure at or above the threshold earns a warning."""
    high = _write(tmp_path, "high-psi", "some avg10=12.50 avg60=0 avg300=0 total=1\n")
    facts = _collect(tmp_path, psi_path=high)
    assert "warning: memory pressure some avg10 12.50" in host_load.render_load(facts)

    low = _write(tmp_path, "low-psi", "some avg10=1.00 avg60=0 avg300=0 total=1\n")
    facts = _collect(tmp_path, psi_path=low)
    assert "warning:" not in host_load.render_load(facts)


def test_format_size_uses_binary_units():
    """Sizes render in binary units with a trailing `.0` dropped."""
    assert host_load.format_size(None) == "not reported"
    assert host_load.format_size(512) == "512B"
    assert host_load.format_size(2048) == "2K"
    assert host_load.format_size(1024 * 1024 * 3 // 2) == "1.5M"
    assert host_load.format_size(1024**3) == "1G"


def test_format_uptime_switches_units():
    """Uptime renders days and hours, or hours and minutes, or minutes."""
    assert host_load.format_uptime(None) == "not reported"
    assert host_load.format_uptime(90) == "1m"
    assert host_load.format_uptime(3660) == "1h 1m"
    assert host_load.format_uptime(90061) == "1d 1h"


def test_only_aggregate_kernel_counters_are_read():
    """No process entry is opened, so no command line can reach the reply."""
    with open(HOST_LOAD_PATH, "r", encoding="utf-8") as handle:
        source = handle.read()
    proc_paths = [
        line.split('"')[1]
        for line in source.splitlines()
        if line.startswith(("LOADAVG_PATH", "UPTIME_PATH", "MEMINFO_PATH", "PSI_PATH"))
    ]
    assert proc_paths == [
        "/proc/loadavg",
        "/proc/uptime",
        "/proc/meminfo",
        "/proc/pressure/memory",
    ]
    assert not re.search(r"/proc/(\d+|self|thread-self)", source)
    assert "listdir" not in source


def test_control_load_is_registered_as_a_local_command():
    """Control test: fails when `/load` is removed from the registry."""
    spec = slash_commands.REGISTRY.get("load")
    assert spec is not None
    assert spec.kind == slash_commands.KIND_LOCAL
    assert spec.build_argv is None
    assert "/load" in slash_commands.help_text()


def test_control_host_load_is_in_the_package_allowlist():
    """Control test: fails when the module is dropped from the package."""
    assert os.path.isfile(HOST_LOAD_PATH)
    with open(MAKEFILE_PATH, "r", encoding="utf-8") as handle:
        makefile = handle.read()
    assert "listener/host_load.py" in makefile
