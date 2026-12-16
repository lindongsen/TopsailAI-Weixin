'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Describe the state of the agent this listener itself launched.

`/status` answers one question only: what is the state of the agent this bridge
launched, meaning its own latest recorded session. It never describes an
arbitrary cluster session, because the bridge's latest session is its exclusive
lifecycle authority.

The classification is a pure function over one public `topsailai workspace list`
document, so it is unit-testable without a subprocess and without a live agent.

Three outcomes are kept apart on purpose:

- `unknown` when the listing failed, timed out, returned malformed items, or
  reported ambiguous live rows. A failed query is NOT evidence of absence, so it
  must never be reported as absent; reporting absence would invite a duplicate
  launch.
- `absent` when the listing succeeded and proved no row for that session. This
  is a definite answer.
- a concrete state when a row exists, together with a freshness verdict.

A missing value is always named as not reported. It is never rendered as zero,
because zero is a real measurement and a fabricated reading is worse than an
honest gap. The runtime object in particular exists only while the session
process is alive, so its absence for a stopped session is a legitimate answer
and must not become a zero-filled block.

Layout lives in `agent_status_render`, so this module answers what is true and
that module decides how the answer is shown.
'''

import datetime
from dataclasses import dataclass

from chat_format import NOT_REPORTED, one_line, percent

# A row whose own observation time is older than this window is reported as
# stale, so a cached reading is never presented as a live one.
DEFAULT_STALE_AFTER_MS = 120_000

FRESHNESS_FRESH = "fresh"
FRESHNESS_STALE = "stale"
FRESHNESS_UNKNOWN = "unknown"
FRESHNESS_ABSENT = "absent"

# The two process states that prove a live agent, matching the readiness rule
# the supervisor already uses. `idle` is not live: the process is gone.
LIVE_STATES = ("input", "running")


@dataclass(frozen=True)
class SessionMetrics:
    """The persisted counters one session reports, live or stopped.

    Every field is optional because a source may omit it. `None` means the
    source did not report the value, which is rendered as not reported rather
    than as zero.
    """

    total_prompt_tokens: int | None = None
    total_completion_tokens: int | None = None
    total_usage_tokens: int | None = None
    total_cached_tokens: int | None = None
    turn_total_count: int | None = None
    turn_failure_count: int | None = None
    turn_back_count: int | None = None
    turn_interrupt_count: int | None = None
    llm_request_count: int | None = None
    llm_request_failure_count: int | None = None
    response_content_errors: int | None = None
    tool_call_count: int | None = None
    tool_error_count: int | None = None
    tool_duration_ms_sum: float | None = None
    first_byte_avg_ms: float | None = None
    requests_per_minute_max: int | None = None
    max_prompt_tokens: int | None = None
    heavy_task_warning_count: int | None = None
    heavy_task_block_count: int | None = None
    model_name: str = ""
    create_time_relative: str = ""

    @property
    def cache_hit_rate(self) -> str:
        """Render the cache hit rate the same way the CLI does.

        Returns:
            str: The percentage, or not reported when it cannot be computed.
        """
        return percent(self.total_cached_tokens, self.total_prompt_tokens)


@dataclass(frozen=True)
class RuntimeInfo:
    """The live process reading collected from a running session.

    `available` is False when the source reported no runtime object, or one
    whose own state was not `ok`. In that case every other field is None and the
    renderer states that the runtime is unavailable instead of inventing values.
    """

    available: bool = False
    error_code: str = ""
    pid: int | None = None
    model_name: str = ""
    max_tokens: int | None = None
    agent2llm_messages: int | None = None
    user2agent_messages: int | None = None
    tool_calls_total: int | None = None
    tools_available: int | None = None
    ephemeral: bool | None = None


@dataclass(frozen=True)
class AgentStatusReport:
    """One answer to `/status`, already classified for the operator."""

    session_id: str
    session_name: str
    state: str
    workspace: str
    observed_at: str
    freshness: str
    detail: str = ""
    pid: int | None = None
    metrics: SessionMetrics | None = None
    runtime: RuntimeInfo | None = None
    metrics_detail: str = ""

    @property
    def is_unknown(self) -> bool:
        """Report whether the reading proves nothing about the agent.

        Returns:
            bool: True when the listing could not be trusted.
        """
        return self.freshness == FRESHNESS_UNKNOWN

    @property
    def is_absent(self) -> bool:
        """Report whether the listing proved no live session exists.

        Returns:
            bool: True when absence was positively confirmed.
        """
        return self.freshness == FRESHNESS_ABSENT


def _unknown(session_id: str, detail: str) -> AgentStatusReport:
    """Build the report used when the observation cannot be trusted.

    Args:
        session_id (str): The latest recorded session, or an empty string.
        detail (str): Why the reading is unknown.

    Returns:
        AgentStatusReport: An unknown report, never an absent one.
    """
    return AgentStatusReport(
        session_id=session_id,
        session_name=NOT_REPORTED,
        state="unknown",
        workspace=NOT_REPORTED,
        observed_at=NOT_REPORTED,
        freshness=FRESHNESS_UNKNOWN,
        detail=detail,
    )


def _count(value) -> int | None:
    """Return a non-negative integer, or None for anything else.

    Zero is a real count, so it must not be discarded the way a missing value
    is.

    Args:
        value: The candidate value read from JSON.

    Returns:
        int | None: The value when it is a usable count.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return value


def _number(value) -> float | None:
    """Return a non-negative number, or None for anything else.

    Averages arrive as floats while counts arrive as integers, so both are
    accepted here.

    Args:
        value: The candidate value read from JSON.

    Returns:
        float | None: The value when it is a usable non-negative number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value)


def _text(value) -> str:
    """Return one string field on a single line, or an empty string.

    Args:
        value: The candidate value read from JSON.

    Returns:
        str: The collapsed value when it is a non-empty string.
    """
    if not isinstance(value, str):
        return ""
    return one_line(value)


def _document_text(document, key: str) -> str:
    """Read one string field from an optional document, or not reported.

    The stopped-session document is optional, so every read from it must
    tolerate its absence. A missing document yields the same spelling as a
    missing field, because both mean the source reported nothing.

    Args:
        document: The `session info` document, or None.
        key (str): The field name.

    Returns:
        str: The collapsed value, or `not reported`.
    """
    if not isinstance(document, dict):
        return NOT_REPORTED
    return _text(document.get(key)) or NOT_REPORTED


def _parse_observed_ms(value) -> int | None:
    """Parse a listing row's own observation time into epoch milliseconds.

    Args:
        value: The `last_stats.current_time` value, expected to be ISO 8601.

    Returns:
        int | None: Epoch milliseconds, or None when absent or unparsable.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return int(parsed.timestamp() * 1000)


def _row_observation_ms(row: dict) -> int | None:
    """Read one row's observation time from its statistics block.

    Args:
        row (dict): One workspace listing row.

    Returns:
        int | None: Epoch milliseconds, or None when the row reports none.
    """
    stats = row.get("last_stats")
    if not isinstance(stats, dict):
        return None
    return _parse_observed_ms(stats.get("current_time"))


def _is_live_row(row: dict) -> bool:
    """Report whether one row proves a live agent process.

    Args:
        row (dict): One workspace listing row.

    Returns:
        bool: True when the row carries a live state and a usable identity.
    """
    if row.get("status") not in LIVE_STATES:
        return False
    pid = row.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return True


def _freshness(observed_ms: int | None, now_ms: int, stale_after_ms: int) -> str:
    """Classify one observation time as fresh or stale.

    A row that reports no observation time is stale rather than fresh, because
    an unverifiable timestamp must not be presented as a current reading.

    Args:
        observed_ms (int | None): The row's observation time.
        now_ms (int): The current time in epoch milliseconds.
        stale_after_ms (int): Age above which a reading is stale.

    Returns:
        str: `fresh` or `stale`.
    """
    if observed_ms is None:
        return FRESHNESS_STALE
    if now_ms - observed_ms > stale_after_ms:
        return FRESHNESS_STALE
    return FRESHNESS_FRESH


def metrics_from(document) -> SessionMetrics | None:
    """Read the persisted counters from one listing row or session document.

    Both sources publish the same field names, so one reader serves the live
    path and the stopped path. A document that carries no counter at all yields
    None, which the renderer states as not reported instead of as zeros.

    Args:
        document: One listing row or one `session info` document.

    Returns:
        SessionMetrics | None: The counters, or None when none were reported.
    """
    if not isinstance(document, dict):
        return None
    metrics = SessionMetrics(
        total_prompt_tokens=_count(document.get("total_prompt_tokens")),
        total_completion_tokens=_count(document.get("total_completion_tokens")),
        total_usage_tokens=_count(document.get("total_usage_tokens")),
        total_cached_tokens=_count(document.get("total_cached_tokens")),
        turn_total_count=_count(document.get("turn_total_count")),
        turn_failure_count=_count(document.get("turn_failure_count")),
        turn_back_count=_count(document.get("turn_back_count")),
        turn_interrupt_count=_count(document.get("turn_interrupt_count")),
        llm_request_count=_count(document.get("llm_request_count")),
        llm_request_failure_count=_count(document.get("llm_request_failure_count")),
        response_content_errors=_count(document.get("response_content_errors")),
        tool_call_count=_count(document.get("tool_call_count")),
        tool_error_count=_count(document.get("tool_error_count")),
        tool_duration_ms_sum=_number(document.get("tool_duration_ms_sum")),
        first_byte_avg_ms=_number(document.get("first_byte_avg_ms")),
        requests_per_minute_max=_count(document.get("requests_per_minute_max")),
        max_prompt_tokens=_count(document.get("max_prompt_tokens")),
        heavy_task_warning_count=_count(document.get("heavy_task_warning_count")),
        heavy_task_block_count=_count(document.get("heavy_task_block_count")),
        model_name=_text(document.get("model_name")),
        create_time_relative=_text(document.get("create_time_relative")),
    )
    if metrics == SessionMetrics():
        return None
    return metrics


def _nested_count(data: dict, block: str, key: str) -> int | None:
    """Read one count from a nested runtime block.

    Args:
        data (dict): The runtime `data` object.
        block (str): The nested block name, for example `agent2llm`.
        key (str): The field name inside that block.

    Returns:
        int | None: The count, or None when the block or field is absent.
    """
    nested = data.get(block)
    if not isinstance(nested, dict):
        return None
    return _count(nested.get(key))


def runtime_from(value) -> RuntimeInfo:
    """Read the runtime object published for a live session process.

    The object is present only while the process is alive, so a missing object
    is a legitimate answer and yields an unavailable reading, never zeros.

    Args:
        value: The `runtime` value from a listing row or session document.

    Returns:
        RuntimeInfo: The reading, marked unavailable when it cannot be trusted.
    """
    if not isinstance(value, dict):
        return RuntimeInfo()
    if value.get("state") != "ok":
        return RuntimeInfo(error_code=_text(value.get("error_code")))
    data = value.get("data")
    if not isinstance(data, dict):
        return RuntimeInfo(error_code="runtime data missing")
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    session = data.get("session") if isinstance(data.get("session"), dict) else {}
    ephemeral = session.get("ephemeral")
    return RuntimeInfo(
        available=True,
        pid=_count(value.get("pid")) or None,
        model_name=_text(model.get("name")),
        max_tokens=_count(model.get("max_tokens")),
        agent2llm_messages=_nested_count(data, "agent2llm", "messages"),
        user2agent_messages=_nested_count(data, "user2agent", "messages"),
        tool_calls_total=_nested_count(data, "tool_calls", "total"),
        tools_available=_nested_count(data, "tools", "available"),
        ephemeral=ephemeral if isinstance(ephemeral, bool) else None,
    )


def build_status_report(
    items,
    session_id: str,
    now_ms: int,
    stale_after_ms: int = DEFAULT_STALE_AFTER_MS,
    detail: str = "",
    detail_document=None,
    detail_error: str = "",
) -> AgentStatusReport:
    """Classify one workspace listing into a `/status` report.

    Args:
        items: The `items` value from a workspace listing document.
        session_id (str): The latest session this bridge recorded.
        now_ms (int): The current time in epoch milliseconds.
        stale_after_ms (int): Age above which a reading is stale.
        detail (str): A failure reason carried over from the caller. It makes
            the whole reading unknown, because the listing itself failed.
        detail_document: The `session info` document for a stopped session. It
            supplies the persisted counters only; it never overrides the
            listing's liveness verdict, because the listing is the lifecycle
            authority.
        detail_error (str): Why the enrichment document could not be read. It
            is reported beside the counters and never changes the verdict,
            because the counters are an enrichment while the verdict comes from
            the listing.

    Returns:
        AgentStatusReport: A live, absent, or unknown report.
    """
    if not session_id:
        return _unknown("", "no session has been recorded by this listener yet")
    if detail:
        return _unknown(session_id, detail)
    if not isinstance(items, list):
        return _unknown(session_id, "listing items are not a list")

    rows = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("is_task") is not True
        and item.get("session_id") == session_id
    ]
    if not rows:
        return AgentStatusReport(
            session_id=session_id,
            session_name=_document_text(detail_document, "session_name"),
            state="absent",
            workspace=_document_text(detail_document, "project_workspace"),
            observed_at=NOT_REPORTED,
            freshness=FRESHNESS_ABSENT,
            metrics=metrics_from(detail_document),
            metrics_detail=detail_error,
        )

    live_rows = [row for row in rows if _is_live_row(row)]
    if len(live_rows) > 1:
        return _unknown(
            session_id, "listing contains several live rows for this session"
        )

    row = live_rows[0] if live_rows else rows[0]
    state = row.get("status")
    if not isinstance(state, str) or not state:
        return _unknown(session_id, "listing row reports no process state")

    observed_ms = _row_observation_ms(row)
    observed_at = NOT_REPORTED
    stats = row.get("last_stats")
    if isinstance(stats, dict) and isinstance(stats.get("current_time"), str):
        observed_at = stats["current_time"]

    name = row.get("session_name")
    workspace = row.get("project_workspace")
    return AgentStatusReport(
        session_id=session_id,
        session_name=name if isinstance(name, str) and name else NOT_REPORTED,
        state=state,
        workspace=workspace if isinstance(workspace, str) and workspace else NOT_REPORTED,
        observed_at=observed_at,
        freshness=_freshness(observed_ms, now_ms, stale_after_ms),
        pid=_count(row.get("pid")) or None,
        metrics=metrics_from(row),
        runtime=runtime_from(row.get("runtime")),
    )

