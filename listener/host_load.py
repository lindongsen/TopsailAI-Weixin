'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Answer `/load`: the load of the machine this bridge runs on.

The probe reads only aggregate kernel counters: `/proc/loadavg`, `/proc/uptime`,
`/proc/meminfo`, `/proc/pressure/memory`, the core count, and `statvfs` on the
root filesystem. It never reads a process entry, so no command line, argument,
or credential can reach the reply, and it never shells out, so no external tool
has to exist on the host.

Every probe is bounded. A probe that does not finish inside the budget is named
as timed out and its value is reported as not reported, never as zero, because
zero is a real measurement and a fabricated reading is worse than an honest gap.
The probes share one small worker pool, so a probe that hangs can occupy at most
one worker instead of leaking a thread per command.

A value the kernel did not report is named as not reported. Memory pressure is
reported only when the kernel exposes PSI; a kernel without it is not a failure.
'''

import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass

from chat_format import NOT_REPORTED, SEP, percent

# Default budget for the whole probe, in seconds. The listener passes its own
# configured value; this default keeps the module usable on its own.
DEFAULT_LOAD_TIMEOUT_S = 2.0

# Memory used percentage at or above which the reply carries a warning. The
# threshold is a named constant so the warning and its test cannot drift apart.
MEMORY_WARN_USED_PERCENT = 90.0

# PSI `some avg10` at or above which the reply carries a warning. Ten percent of
# wall time stalled on memory is already a machine that is struggling.
PSI_WARN_AVG10 = 10.0

# The probe worker pool. It is bounded so a probe that never returns can occupy
# at most one worker; the pool is created lazily on first submit.
_PROBE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="host-load")

# The kernel files the probe reads. They are module constants so a test can
# point the probe at a fixture without touching the real `/proc`.
LOADAVG_PATH = "/proc/loadavg"
UPTIME_PATH = "/proc/uptime"
MEMINFO_PATH = "/proc/meminfo"
PSI_PATH = "/proc/pressure/memory"
DISK_PATH = "/"


@dataclass(frozen=True)
class LoadFacts:
    """One reading of the machine load.

    Every measurement is optional: `None` means the source did not report it,
    which is rendered as not reported rather than as zero. `timed_out` and
    `failed` name the probes that did not produce a value, so the reply can say
    which reading is missing instead of leaving the operator to guess.
    """

    uptime_s: float | None = None
    load1: float | None = None
    load5: float | None = None
    load15: float | None = None
    cores: int | None = None
    mem_total_kb: int | None = None
    mem_available_kb: int | None = None
    swap_total_kb: int | None = None
    swap_free_kb: int | None = None
    disk_total_bytes: int | None = None
    disk_free_bytes: int | None = None
    psi_some_avg10: float | None = None
    psi_full_avg10: float | None = None
    timed_out: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def read_loadavg(path: str) -> tuple[float, float, float] | None:
    """Read the 1, 5 and 15 minute load averages.

    Args:
        path (str): Path of the loadavg file.

    Returns:
        tuple | None: The three averages, or None when the file is too short.

    Raises:
        ValueError: When a field is not a number.
        OSError: When the file cannot be read.
    """
    with open(path, "r", encoding="utf-8") as handle:
        parts = handle.readline().split()
    if len(parts) < 3:
        return None
    return float(parts[0]), float(parts[1]), float(parts[2])


def read_uptime(path: str) -> float | None:
    """Read the machine uptime in seconds.

    Args:
        path (str): Path of the uptime file.

    Returns:
        float | None: The uptime, or None when the file is empty.

    Raises:
        ValueError: When the first field is not a number.
        OSError: When the file cannot be read.
    """
    with open(path, "r", encoding="utf-8") as handle:
        parts = handle.readline().split()
    if not parts:
        return None
    return float(parts[0])


def read_meminfo(path: str) -> dict[str, int]:
    """Read the memory counters in kB from the meminfo file.

    A line whose value is not an integer is skipped rather than failing the
    whole read, because one unparsable line must not hide the other counters.

    Args:
        path (str): Path of the meminfo file.

    Returns:
        dict: Counter name to value in kB.

    Raises:
        OSError: When the file cannot be read.
    """
    values: dict[str, int] = {}
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            key, separator, rest = line.partition(":")
            if not separator:
                continue
            fields = rest.split()
            if not fields:
                continue
            try:
                values[key.strip()] = int(fields[0])
            except ValueError:
                continue
    return values


def read_psi(path: str) -> dict[str, float] | None:
    """Read the memory pressure stall information, when the kernel has it.

    A kernel built without PSI has no pressure file at all. That is a normal
    absence, not a failure, so a missing file returns None instead of raising.

    Args:
        path (str): Path of the memory pressure file.

    Returns:
        dict | None: `some` and `full` avg10 values, or None when unavailable.

    Raises:
        OSError: When the file exists but cannot be read.
    """
    try:
        handle = open(path, "r", encoding="utf-8")
    except FileNotFoundError:
        return None
    values: dict[str, float] = {}
    with handle:
        for line in handle:
            fields = line.split()
            if not fields or fields[0] not in ("some", "full"):
                continue
            for field in fields[1:]:
                key, separator, value = field.partition("=")
                if separator and key == "avg10":
                    values[fields[0]] = float(value)
    return values or None


def read_disk(path: str) -> tuple[int, int]:
    """Read the total and available bytes of one filesystem.

    `f_bavail` is used rather than `f_bfree`, because it is the space an
    unprivileged process can actually use and it matches what `df` reports.

    Args:
        path (str): Mount point to stat.

    Returns:
        tuple: Total bytes and available bytes.

    Raises:
        OSError: When the filesystem cannot be stat'ed.
    """
    stats = os.statvfs(path)
    total = stats.f_blocks * stats.f_frsize
    free = stats.f_bavail * stats.f_frsize
    return total, free


def _bounded(name, probe, budget_s, timed_out, failed):
    """Run one probe inside the remaining budget.

    A probe that exceeds the budget is recorded as timed out and yields None.
    A probe that raises is recorded as failed and yields None. Neither case
    raises, because one missing reading must not hide the others.

    Args:
        name (str): Probe name used in the reply.
        probe (callable): Zero-argument callable returning the reading.
        budget_s (float): Seconds still available for this probe.
        timed_out (list): Collector for timed-out probe names.
        failed (list): Collector for failed probe names.

    Returns:
        The probe's value, or None when it did not produce one.
    """
    if budget_s <= 0:
        timed_out.append(name)
        return None
    future = _PROBE_POOL.submit(probe)
    try:
        return future.result(timeout=budget_s)
    except FutureTimeout:
        timed_out.append(name)
        return None
    except Exception:
        failed.append(name)
        return None


def collect_load(
    timeout_s: float = DEFAULT_LOAD_TIMEOUT_S,
    loadavg_path: str = LOADAVG_PATH,
    uptime_path: str = UPTIME_PATH,
    meminfo_path: str = MEMINFO_PATH,
    psi_path: str = PSI_PATH,
    disk_path: str = DISK_PATH,
    cpu_count_fn=os.cpu_count,
) -> LoadFacts:
    """Collect one bounded reading of the machine load.

    The budget covers the whole probe, not each file: the deadline is computed
    once and every probe receives only the time still left, so a hung read
    cannot multiply the bound by the number of files.

    Args:
        timeout_s (float): Total budget in seconds.
        loadavg_path (str): Path of the loadavg file.
        uptime_path (str): Path of the uptime file.
        meminfo_path (str): Path of the meminfo file.
        psi_path (str): Path of the memory pressure file.
        disk_path (str): Mount point to stat.
        cpu_count_fn (callable): Source of the core count.

    Returns:
        LoadFacts: The reading, with missing probes named.
    """
    deadline = time.monotonic() + timeout_s
    timed_out: list[str] = []
    failed: list[str] = []

    def budget() -> float:
        """Return the seconds still available for the next probe."""
        return deadline - time.monotonic()

    load = _bounded(
        "loadavg", lambda: read_loadavg(loadavg_path), budget(), timed_out, failed
    )
    uptime = _bounded(
        "uptime", lambda: read_uptime(uptime_path), budget(), timed_out, failed
    )
    meminfo = _bounded(
        "meminfo", lambda: read_meminfo(meminfo_path), budget(), timed_out, failed
    )
    psi = _bounded("psi", lambda: read_psi(psi_path), budget(), timed_out, failed)
    disk = _bounded("disk", lambda: read_disk(disk_path), budget(), timed_out, failed)
    cores = _bounded("cores", cpu_count_fn, budget(), timed_out, failed)

    load1, load5, load15 = load if load else (None, None, None)
    meminfo = meminfo or {}
    psi = psi or {}
    disk_total, disk_free = disk if disk else (None, None)

    return LoadFacts(
        uptime_s=uptime,
        load1=load1,
        load5=load5,
        load15=load15,
        cores=cores,
        mem_total_kb=meminfo.get("MemTotal"),
        mem_available_kb=meminfo.get("MemAvailable"),
        swap_total_kb=meminfo.get("SwapTotal"),
        swap_free_kb=meminfo.get("SwapFree"),
        disk_total_bytes=disk_total,
        disk_free_bytes=disk_free,
        psi_some_avg10=psi.get("some"),
        psi_full_avg10=psi.get("full"),
        timed_out=tuple(timed_out),
        failed=tuple(failed),
    )


def format_size(value_bytes: int | None) -> str:
    """Render a byte count in a short binary unit.

    Args:
        value_bytes (int | None): The byte count, or None when not reported.

    Returns:
        str: The size, or `not reported`.
    """
    if value_bytes is None:
        return NOT_REPORTED
    if value_bytes < 1024:
        return f"{value_bytes}B"
    for scale, suffix in ((1024**3, "G"), (1024**2, "M"), (1024, "K")):
        if value_bytes >= scale:
            text = f"{value_bytes / scale:.1f}"
            return (text[:-2] if text.endswith(".0") else text) + suffix
    return f"{value_bytes}B"


def format_uptime(seconds: float | None) -> str:
    """Render an uptime in seconds as days and hours, or hours and minutes.

    Args:
        seconds (float | None): The uptime, or None when not reported.

    Returns:
        str: The uptime, or `not reported`.
    """
    if seconds is None:
        return NOT_REPORTED
    total = int(seconds)
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _memory_used_percent(facts: LoadFacts) -> float | None:
    """Return the memory used percentage, or None when it cannot be computed.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        float | None: Used percentage, or None.
    """
    total = facts.mem_total_kb
    available = facts.mem_available_kb
    if total is None or available is None or total <= 0:
        return None
    return (total - available) / total * 100.0


def _load_line(facts: LoadFacts) -> str:
    """Render the three load averages.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The load line body.
    """
    if facts.load1 is None or facts.load5 is None or facts.load15 is None:
        return NOT_REPORTED
    return f"{facts.load1:.2f} {facts.load5:.2f} {facts.load15:.2f} (1/5/15)"


def _cores_line(facts: LoadFacts) -> str:
    """Render the core count and the load per core.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The cores line body.
    """
    if facts.cores is None:
        return NOT_REPORTED
    if facts.cores <= 0:
        return f"{facts.cores}"
    if facts.load1 is None:
        return SEP.join([f"{facts.cores}", f"per core {NOT_REPORTED}"])
    return SEP.join([f"{facts.cores}", f"per core {facts.load1 / facts.cores:.2f}"])


def _memory_line(facts: LoadFacts) -> str:
    """Render total, available and used percentage of memory.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The memory line body.
    """
    total = facts.mem_total_kb
    available = facts.mem_available_kb
    parts = [
        f"{format_size(total * 1024 if total is not None else None)} total",
        f"{format_size(available * 1024 if available is not None else None)} available",
    ]
    used_percent = _memory_used_percent(facts)
    if used_percent is None:
        parts.append(f"used {NOT_REPORTED}")
    else:
        parts.append(f"used {used_percent:.1f}%")
    return SEP.join(parts)


def _swap_line(facts: LoadFacts) -> str:
    """Render swap total and used.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The swap line body.
    """
    total = facts.swap_total_kb
    free = facts.swap_free_kb
    used = total - free if total is not None and free is not None else None
    parts = [
        f"{format_size(total * 1024 if total is not None else None)} total",
        f"{format_size(used * 1024 if used is not None else None)} used",
    ]
    return SEP.join(parts)


def _disk_line(facts: LoadFacts) -> str:
    """Render the root filesystem total, free and used percentage.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The disk line body.
    """
    total = facts.disk_total_bytes
    free = facts.disk_free_bytes
    parts = [
        f"{format_size(total)} total",
        f"{format_size(free)} free",
    ]
    if total is None or free is None or total <= 0:
        parts.append(f"used {NOT_REPORTED}")
    else:
        parts.append(f"used {percent(total - free, total)}")
    return SEP.join(parts)


def _pressure_line(facts: LoadFacts) -> str:
    """Render the memory pressure stall information.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The pressure line body, or `not reported`.
    """
    some = facts.psi_some_avg10
    full = facts.psi_full_avg10
    if some is None and full is None:
        return NOT_REPORTED
    parts = [
        f"some {some:.2f}" if some is not None else f"some {NOT_REPORTED}",
        f"full {full:.2f}" if full is not None else f"full {NOT_REPORTED}",
    ]
    return SEP.join(parts) + " (avg10)"


def _warnings(facts: LoadFacts) -> list[str]:
    """Return the warning lines the reading earns.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        list[str]: Warning lines, empty when nothing is high.
    """
    warnings: list[str] = []
    used_percent = _memory_used_percent(facts)
    if used_percent is not None and used_percent >= MEMORY_WARN_USED_PERCENT:
        warnings.append(f"warning: memory is {used_percent:.1f}% used")
    if facts.psi_some_avg10 is not None and facts.psi_some_avg10 >= PSI_WARN_AVG10:
        warnings.append(
            f"warning: memory pressure some avg10 {facts.psi_some_avg10:.2f}"
        )
    return warnings


def render_load(facts: LoadFacts) -> str:
    """Render one load reading as a short plain-text reply.

    One fact per line, because WeChat renders a proportional font and a table
    would not line up. A missing reading is named, never rendered as zero.

    Args:
        facts (LoadFacts): The reading.

    Returns:
        str: The `/load` reply text.
    """
    lines = [
        "host load",
        f"uptime: {format_uptime(facts.uptime_s)}",
        f"load: {_load_line(facts)}",
        f"cores: {_cores_line(facts)}",
        f"memory: {_memory_line(facts)}",
        f"swap: {_swap_line(facts)}",
        f"disk /: {_disk_line(facts)}",
        f"pressure: {_pressure_line(facts)}",
    ]
    lines.extend(_warnings(facts))
    if facts.timed_out:
        lines.append("timed out: " + ", ".join(facts.timed_out))
    if facts.failed:
        lines.append("failed: " + ", ".join(facts.failed))
    return "\n".join(lines)
