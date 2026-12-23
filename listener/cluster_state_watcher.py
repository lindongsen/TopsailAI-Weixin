'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-23
Purpose: Watch the Agent Cluster session table and report state changes.

The Agent Cluster `watch --trigger` command is a foreground convenience: it
lives in the operator's own client process and ends on the first keypress,
including a command an agent sends into a tmux-driven REPL. It therefore cannot
be the resident channel that reports a session state change. This module is
that resident channel. It polls the same public listing the watch command reads
and reports a transition through the listener's own delivery callback.

The poller never starts an agent and never sends to WeChat directly. Delivery
goes through the callback the listener supplies, which is the same
non-launching `runtime btw` path the bridge uses, so the "deliver only to a
process that already exists" rule stays owned by one place.
'''

import asyncio
import json
import os
import time
from typing import Any, Awaitable, Callable, Iterable

# One poll is one read-only listing query. The listing is a projection of what
# the Endpoint last collected, so a short interval only reduces the delay
# between a collection and a report; it cannot observe a transition that
# completes between two collections.
DEFAULT_INTERVAL_S = 10.0
MIN_INTERVAL_S = 2.0
MAX_INTERVAL_S = 3600.0

# The transition that matters to an operator away from the terminal: a session
# that was working and is now blocked on input. Other transitions are reported
# only when the operator names them, because a table of thirty sessions changes
# state constantly and a channel that reports everything is not read.
DEFAULT_TRANSITIONS = ("running_to_waiting_input",)

# A session that appears and disappears is not a transition. The baseline map is
# bounded so a long-running process cannot grow it without limit.
MAX_TRACKED_SESSIONS = 512

# The state file is a diagnostic and a restart guard. It is bounded by entry
# count, not by age, because the useful question is "what did this process last
# see", not "what has ever happened here".
MAX_STATE_ENTRIES = 512

# A report is capped so one pathological session name cannot fill a log or a
# chat message. The cap is applied after the message is built.
MAX_REPORT_CHARS = 4000

STATE_LABELS = {
    "running": "running",
    "waiting_input": "waiting for input",
    "stopped": "stopped",
    "failed": "failed",
    "no sessions": "no sessions",
}

# The callback that delivers one report. It returns True only when the message
# reached a live process, so a failure is reported by the caller, not swallowed.
DeliverReport = Callable[[str], Awaitable[bool]]

LogWrite = Callable[[str], None]


def transition_key(previous_state: str, state: str) -> str:
    """Return the name of one transition.

    Args:
        previous_state (str): The state observed before.
        state (str): The state observed now.

    Returns:
        str: The transition name, for example `running_to_waiting_input`.
    """
    return f"{_slug(previous_state)}_to_{_slug(state)}"


def _slug(value: str) -> str:
    """Return one state value in the transition-name spelling.

    Args:
        value (str): A raw state value from the cluster listing.

    Returns:
        str: The value with spaces and dashes replaced by underscores, lowercased.
    """
    text = (value or "").strip().lower()
    if not text:
        return "unknown"
    return text.replace(" ", "_").replace("-", "_")


def describe_state(state: str) -> str:
    """Return the readable wording for one state value.

    Args:
        state (str): A raw state value from the cluster listing.

    Returns:
        str: The readable wording, or the raw value when it is not known.
    """
    return STATE_LABELS.get((state or "").strip(), state or "unknown")


def build_report(
    name: str,
    endpoint: str,
    session_id: str,
    previous_state: str,
    state: str,
    workspace: str,
    observed_at_ms: int,
) -> str:
    """Compose one state-change report.

    The wording follows the report the foreground trigger already sends, so an
    operator who has read one channel reads the other the same way.

    Args:
        name (str): The session display name.
        endpoint (str): The endpoint that reported the session.
        session_id (str): The provider session id.
        previous_state (str): The state observed before.
        state (str): The state observed now.
        workspace (str): The session working directory.
        observed_at_ms (int): When the provider observed the state, in epoch
            milliseconds. Zero means the report carried no time.

    Returns:
        str: The report text, one field per line.
    """
    lines = [
        "Agent Cluster session state (weixin watcher)",
        "",
    ]
    if name:
        lines.append(f"Session: {name}")
    if endpoint:
        lines.append(f"Endpoint: {endpoint}")
    if session_id:
        lines.append(f"Session ID: {session_id}")
    lines.append(
        "State: {} -> {}".format(
            describe_state(previous_state), describe_state(state)
        )
    )
    if workspace:
        lines.append(f"Workspace: {workspace}")
    if observed_at_ms > 0:
        lines.append(
            "Observed at: {}".format(
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(observed_at_ms / 1000.0))
            )
        )
    return clamp_report("\n".join(lines))


def clamp_report(text: str) -> str:
    """Cap one report at the documented length.

    Args:
        text (str): The report text.

    Returns:
        str: The text, truncated with a marker when it is too long.
    """
    if len(text) <= MAX_REPORT_CHARS:
        return text
    marker = "\n[report truncated]"
    return text[: MAX_REPORT_CHARS - len(marker)] + marker


def parse_transitions(raw: Iterable[str] | str) -> tuple[str, ...]:
    """Return the transition names to report.

    Args:
        raw (Iterable[str] | str): One transition name per item, or a single
            comma-separated string.

    Returns:
        tuple[str, ...]: The normalised transition names, in order, without
            duplicates. An empty result means "report nothing", which is a
            deliberate configuration rather than an error.
    """
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw)
    selected: dict[str, None] = {}
    for item in items:
        name = (item or "").strip()
        if not name:
            continue
        selected.setdefault(_slug(name), None)
    return tuple(selected)


class ClusterStateWatcher:
    """Poll the cluster session table and report the configured transitions.

    The watcher owns no process and no socket. It reads one listing per tick
    through the injected reader and hands each configured transition to the
    injected delivery callback.
    """

    def __init__(
        self,
        read_list: Callable[[], Awaitable[list[dict[str, Any]]]],
        deliver: DeliverReport,
        transitions: Iterable[str] | str = DEFAULT_TRANSITIONS,
        interval_s: float = DEFAULT_INTERVAL_S,
        state_path: str = "",
        log: LogWrite | None = None,
        own_session_id: str = "",
    ) -> None:
        """Store the reader, the delivery callback and the configuration.

        Args:
            read_list (Callable[[], Awaitable[list[dict[str, Any]]]]): Coroutine
                that returns the cluster listing rows. It must never raise for a
                failed query; a failed query is reported as an empty list plus a
                log line by the caller's wrapper.
            deliver (DeliverReport): Coroutine that delivers one report and
                returns True only when a live process received it.
            transitions (Iterable[str] | str): The transition names to report.
            interval_s (float): Seconds between two polls.
            state_path (str): Path of the bounded state file. Empty disables the
                file, so a test can run without touching the disk.
            log (LogWrite | None): Callable that records one diagnostic line.
            own_session_id (str): The session id of the agent this listener
                serves. A report about that session is skipped, because the
                delivery path rejects a self-to-self injection and reporting it
                would only produce a refusal.
        """
        self._read_list = read_list
        self._deliver = deliver
        self._transitions = parse_transitions(transitions)
        self._interval_s = _clamp_interval(interval_s)
        self._state_path = state_path
        self._log = log or (lambda _message: None)
        self._own_session_id = (own_session_id or "").strip()
        self._task: asyncio.Task | None = None
        self._stopped = asyncio.Event()
        # Last observed state and generation per session identity, oldest first.
        self._seen: dict[str, dict[str, str]] = {}
        self._ticks = 0
        self._reports = 0
        self._failures = 0

    @property
    def own_session_id(self) -> str:
        """Return the session id this listener serves, or an empty string.

        The id is recorded by the CLI-agent layer after the listener starts, so
        the watcher reads it at report time rather than at construction. A
        report about this session is skipped, because the delivery path rejects
        a self-to-self injection and reporting it would only produce a refusal.

        Returns:
            str: The session id, or an empty string when none is recorded.
        """
        return self._own_session_id

    @own_session_id.setter
    def own_session_id(self, value: str) -> None:
        """Record the session id this listener serves.

        Args:
            value (str): The session id, or an empty string to skip nothing.
        """
        self._own_session_id = (value or "").strip()

    @property
    def interval_s(self) -> float:
        """Return the resolved poll interval.

        Returns:
            float: The interval in seconds.
        """
        return self._interval_s

    @property
    def transitions(self) -> tuple[str, ...]:
        """Return the transition names this watcher reports.

        Returns:
            tuple[str, ...]: The configured transition names.
        """
        return self._transitions

    @property
    def stats(self) -> dict[str, int]:
        """Return the counters a status reply reports.

        Returns:
            dict[str, int]: Ticks, reports and failures observed so far.
        """
        return {
            "ticks": self._ticks,
            "reports": self._reports,
            "failures": self._failures,
        }

    def start(self) -> None:
        """Start the poll loop as a background task.

        The task is created on the running loop, so `start` must be called from
        inside the listener's own coroutine.
        """
        if self._task is not None:
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._run())
        self._log(
            "cluster state watcher started: interval={}s transitions={}".format(
                self._interval_s, ",".join(self._transitions) or "none"
            )
        )

    async def stop(self) -> None:
        """Stop the poll loop and wait for it to finish."""
        self._stopped.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._log("cluster state watcher stopped")

    async def _run(self) -> None:
        """Poll until stopped, surviving any single failed tick."""
        while not self._stopped.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._failures += 1
                self._log(
                    "cluster state watcher tick raised {}: {}".format(
                        type(error).__name__, error
                    )
                )
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=self._interval_s)
            except asyncio.TimeoutError:
                continue

    async def tick(self) -> int:
        """Run one poll and report every configured transition it finds.

        Returns:
            int: The number of reports delivered by this tick.
        """
        self._ticks += 1
        rows = await self._read_list()
        if not rows:
            # An empty listing is not evidence that every session ended. It is
            # either a failed query or an endpoint that reported nothing, and in
            # both cases the baseline must stay so the next real listing still
            # produces a transition instead of a first observation.
            self._log("cluster listing returned no rows; baseline kept")
            return 0

        delivered = 0
        for row in rows:
            identity = _identity(row)
            if not identity:
                continue
            state = str(row.get("state") or "").strip()
            generation = str(row.get("provider_generation") or "").strip()
            previous = self._seen.get(identity)
            self._seen[identity] = {"state": state, "generation": generation}
            self._trim_seen()

            if previous is None:
                # A first observation is a baseline, never a transition.
                continue
            if previous.get("generation") != generation:
                # A changed generation is a different process behind the same
                # identity, so it is a new subject rather than a transition.
                continue
            if not state or previous.get("state") == state:
                continue

            key = transition_key(previous.get("state", ""), state)
            if key not in self._transitions:
                continue
            session_id = str(row.get("provider_session_id") or "").strip()
            if self._own_session_id and session_id == self._own_session_id:
                continue
            delivered += await self._report(row, previous.get("state", ""), state)

        self._save_state()
        return delivered

    async def _report(self, row: dict[str, Any], previous_state: str, state: str) -> int:
        """Build and deliver one report.

        Args:
            row (dict[str, Any]): The session row that changed.
            previous_state (str): The state observed before.
            state (str): The state observed now.

        Returns:
            int: One when the report was delivered, zero otherwise.
        """
        text = build_report(
            name=str(row.get("provider_display_name") or ""),
            endpoint=str(row.get("endpoint_id") or ""),
            session_id=str(row.get("provider_session_id") or ""),
            previous_state=previous_state,
            state=state,
            workspace=str(row.get("provider_project_workspace") or ""),
            observed_at_ms=_observed_at_ms(row),
        )
        try:
            ok = await self._deliver(text)
        except Exception as error:
            self._failures += 1
            self._log(
                "cluster state report delivery raised {}: {}".format(
                    type(error).__name__, error
                )
            )
            return 0
        if not ok:
            self._log(
                "cluster state report not delivered for {}: the listener has no "
                "live agent to inject into".format(
                    str(row.get("provider_session_id") or "?")
                )
            )
            return 0
        self._reports += 1
        self._log(
            "cluster state report delivered: {} -> {} for {}".format(
                previous_state, state, str(row.get("provider_session_id") or "?")
            )
        )
        return 1

    def _trim_seen(self) -> None:
        """Keep the baseline map bounded, dropping the oldest entries."""
        while len(self._seen) > MAX_TRACKED_SESSIONS:
            self._seen.pop(next(iter(self._seen)))

    def _save_state(self) -> None:
        """Write the bounded state file, logging each failure."""
        if not self._state_path:
            return
        entries = [
            {"session": identity, **values}
            for identity, values in list(self._seen.items())[-MAX_STATE_ENTRIES:]
        ]
        document = {
            "updated_at_ms": int(time.time() * 1000),
            "interval_s": self._interval_s,
            "transitions": list(self._transitions),
            "stats": self.stats,
            "sessions": entries,
        }
        try:
            directory = os.path.dirname(self._state_path)
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            with open(self._state_path, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=1)
        except OSError as error:
            self._log(
                "cluster state watcher could not write {}: {}: {}".format(
                    self._state_path, type(error).__name__, error
                )
            )


def _clamp_interval(value: float) -> float:
    """Return one poll interval inside the documented bounds.

    Args:
        value (float): The configured interval.

    Returns:
        float: The interval, clamped to the supported range.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S
    if number != number or number <= 0:
        return DEFAULT_INTERVAL_S
    return min(max(number, MIN_INTERVAL_S), MAX_INTERVAL_S)


def _identity(row: dict[str, Any]) -> str:
    """Return the stable identity of one session row.

    The provider session id is the identity the cluster itself uses for a
    follow-up call, so it is preferred. The cluster session id is the fallback
    for a row that carries no provider identity yet.

    Args:
        row (dict[str, Any]): One row of the cluster listing.

    Returns:
        str: The identity, or an empty string when the row names no session.
    """
    provider = str(row.get("provider_session_id") or "").strip()
    if provider:
        return provider
    return str(row.get("cluster_session_id") or "").strip()


def _observed_at_ms(row: dict[str, Any]) -> int:
    """Return the observation time of one row in epoch milliseconds.

    Args:
        row (dict[str, Any]): One row of the cluster listing.

    Returns:
        int: The timestamp, or zero when the row carries none.
    """
    drive = row.get("drive")
    if isinstance(drive, dict):
        value = drive.get("observed_at_ms")
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    value = row.get("last_success_at_ms")
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return 0
