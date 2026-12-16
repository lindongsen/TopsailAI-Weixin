'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Render Agent Cluster JSON inventory as readable WeChat text.

The cluster's own `list` and `endpoints` output is a fixed-width terminal table.
On a phone that table wraps into unreadable fragments, so the bridge consumes the
documented `--json` output instead and builds a short, block-oriented reply.

Two properties are structural:

1. The renderer is a pure function over one parsed JSON document, so it is
   unit-testable without a subprocess and without a live cluster.
2. It never invents data. A field the cluster did not report is omitted or named
   as not reported, and a stale, unknown, or failed collection is marked, because
   a frozen reading must not look like a current one.
'''

from chat_format import NOT_REPORTED, clock, one_line, short_workspace
from command_errors import CommandError

# The provider reports this state for an endpoint that has no session at all. It
# is not a session, so it is summarized as an idle endpoint instead of being
# rendered as an empty session block.
IDLE_STATE = "no sessions"

# Provider states are shown as short human phrases, because a wire value such as
# `waiting_input` reads like a machine field in a chat message.
STATE_LABELS = {
    "running": "running",
    "waiting_input": "waiting for input",
    "stopped": "stopped",
    "failed": "failed",
    "idle": "idle",
}

# A connection state other than online is the operator's most important signal,
# so it is always spelled out rather than reduced to a symbol.
CONNECTION_LABELS = {
    "online": "online",
    "degraded": "degraded",
    "offline": "offline",
    "unknown": "unknown",
}


def _text(row: dict, key: str) -> str:
    """Read one string field from a cluster row, on a single line.

    Every rendered field passes through here, so collapsing whitespace at this
    one point keeps the bridge's block layout authoritative.

    Args:
        row (dict): One row of a cluster JSON document.
        key (str): The field name.

    Returns:
        str: The value on one line, or an empty string when absent or not a
            string.
    """
    value = row.get(key)
    return one_line(value) if isinstance(value, str) else ""


def _positive_int(value) -> int | None:
    """Return a positive integer, or None for anything else.

    Args:
        value: The candidate value read from JSON.

    Returns:
        int | None: The value when it is a usable positive integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _count(value) -> int | None:
    """Return a non-negative integer, or None for anything else.

    Zero is a real message count, so it must not be discarded the way a missing
    value is.

    Args:
        value: The candidate value read from JSON.

    Returns:
        int | None: The value when it is a usable count.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return value


def _message_counts(row: dict) -> tuple[int | None, int | None]:
    """Read one row's inbound and outbound message counts.

    Args:
        row (dict): One row of a cluster JSON document.

    Returns:
        tuple[int | None, int | None]: Inbound and outbound counts, each None
            when the cluster did not report it.
    """
    messages = row.get("messages")
    if not isinstance(messages, dict):
        return None, None
    return _count(messages.get("inbound")), _count(messages.get("outbound"))


def _flags(row: dict) -> list[str]:
    """Collect the conditions that make a row's reading untrustworthy.

    Args:
        row (dict): One row of a cluster JSON document.

    Returns:
        list[str]: Short markers such as `stale`, in a stable order.
    """
    flags = []
    if row.get("stale") is True:
        flags.append("stale")
    if row.get("unknown") is True:
        flags.append("unknown")
    status = _text(row, "collection_status")
    if status and status != "succeeded":
        flags.append(f"collection {status}")
    return flags


def _is_idle(row: dict) -> bool:
    """Report whether a row describes an endpoint with no session.

    Args:
        row (dict): One row of a cluster JSON document.

    Returns:
        bool: True when the row carries no session identity.
    """
    if _text(row, "provider_session_id") or _text(row, "cluster_session_id"):
        return False
    return _text(row, "state") == IDLE_STATE


def _state_label(row: dict) -> str:
    """Render one row's provider state as a human phrase.

    Args:
        row (dict): One row of a cluster JSON document.

    Returns:
        str: The readable state, never an empty string.
    """
    state = _text(row, "state")
    if not state:
        return "unknown state"
    return STATE_LABELS.get(state, state)


def _session_block(index: int, row: dict) -> str:
    """Render one session as a short, phone-friendly block.

    Args:
        index (int): The 1-based position in the reply, so the operator can refer
            to a session by number.
        row (dict): One session row of a cluster JSON document.

    Returns:
        str: A multi-line block, without a trailing newline.
    """
    name = (
        _text(row, "provider_display_name")
        or _text(row, "provider_session_id")
        or "unnamed session"
    )
    header = f"{index}. {name}  [{_state_label(row)}]"
    flags = _flags(row)
    if flags:
        header += " " + " ".join(f"[{flag}]" for flag in flags)
    lines = [header]

    identity = []
    session_id = _text(row, "provider_session_id")
    if session_id:
        identity.append(session_id)
    endpoint = _text(row, "endpoint_id")
    if endpoint:
        identity.append(f"@ {endpoint}")
    if identity:
        lines.append("   " + " ".join(identity))

    detail = []
    workspace = short_workspace(_text(row, "provider_project_workspace"))
    if workspace:
        detail.append(workspace)
    inbound, outbound = _message_counts(row)
    if inbound is not None or outbound is not None:
        shown_in = inbound if inbound is not None else "?"
        shown_out = outbound if outbound is not None else "?"
        detail.append(f"messages: {shown_in} in, {shown_out} out")
    if detail:
        lines.append("   " + " · ".join(detail))
    return "\n".join(lines)


def _summary_line(sessions: list[dict], endpoints: list[str]) -> str:
    """Build the one-line overview that opens a session listing.

    Args:
        sessions (list[dict]): The active session rows.
        endpoints (list[str]): The distinct endpoints those sessions belong to.

    Returns:
        str: The summary line.
    """
    counts: dict[str, int] = {}
    for row in sessions:
        label = _state_label(row)
        counts[label] = counts.get(label, 0) + 1
    breakdown = ", ".join(
        f"{label} {count}" for label, count in sorted(counts.items())
    )
    endpoint_word = "endpoint" if len(endpoints) == 1 else "endpoints"
    return (
        f"Sessions: {len(sessions)} active on "
        f"{len(endpoints)} {endpoint_word} · {breakdown}"
    )


def render_session_list(document, now_ms: int) -> str:
    """Render a `list --json` document as readable WeChat text.

    Args:
        document: The parsed `list --json` document, a list of rows.
        now_ms (int): The current time in epoch milliseconds. Unused for the
            body, but kept so every renderer shares one signature.

    Returns:
        str: Plain text suitable for the WeChat text item.

    Raises:
        CommandError: When the document is not a list of rows.
    """
    if not isinstance(document, list):
        raise CommandError("cluster listing is not a list of sessions")

    rows = [row for row in document if isinstance(row, dict)]
    sessions = [row for row in rows if not _is_idle(row)]
    active_endpoints = sorted(
        {_text(row, "endpoint_id") for row in sessions if _text(row, "endpoint_id")}
    )
    idle_endpoints = sorted(
        {
            _text(row, "endpoint_id")
            for row in rows
            if _is_idle(row) and _text(row, "endpoint_id")
        }
    )

    if not sessions:
        blocks = ["No active sessions."]
        if idle_endpoints:
            blocks.append(f"Idle endpoints: {', '.join(idle_endpoints)}")
        return "\n\n".join(blocks)

    summary = [_summary_line(sessions, active_endpoints)]
    newest = max((_positive_int(row.get("last_success_at_ms")) or 0) for row in rows)
    updated = clock(newest or None)
    if updated:
        summary.append(f"Updated {updated}")

    blocks = ["\n".join(summary)]
    for index, row in enumerate(sessions, start=1):
        blocks.append(_session_block(index, row))
    if idle_endpoints:
        blocks.append(f"Idle endpoints: {', '.join(idle_endpoints)}")
    return "\n\n".join(blocks)


def render_endpoint_list(document, now_ms: int) -> str:
    """Render an `endpoints --json` document as readable WeChat text.

    Args:
        document: The parsed `endpoints --json` document, a list of rows.
        now_ms (int): The current time in epoch milliseconds. Unused for the
            body, but kept so every renderer shares one signature.

    Returns:
        str: Plain text suitable for the WeChat text item.

    Raises:
        CommandError: When the document is not a list of rows.
    """
    if not isinstance(document, list):
        raise CommandError("cluster endpoint listing is not a list of endpoints")

    rows = [row for row in document if isinstance(row, dict)]
    if not rows:
        return "No endpoints are registered."

    counts: dict[str, int] = {}
    for row in rows:
        state = _text(row, "connection_state") or "unknown"
        counts[state] = counts.get(state, 0) + 1
    breakdown = ", ".join(
        f"{state} {count}" for state, count in sorted(counts.items())
    )

    blocks = [f"Endpoints: {len(rows)} · {breakdown}"]
    for index, row in enumerate(rows, start=1):
        endpoint = _text(row, "endpoint_id") or "unnamed endpoint"
        state = _text(row, "connection_state") or "unknown"
        label = CONNECTION_LABELS.get(state, state)
        block = [f"{index}. {endpoint}  [{label}]"]

        detail = []
        hostname = _text(row, "hostname")
        if hostname and hostname != endpoint:
            detail.append(f"host {hostname}")
        seen = clock(_positive_int(row.get("observed_at_ms")))
        if seen:
            detail.append(f"seen {seen}")
        if detail:
            block.append("   " + " · ".join(detail))
        blocks.append("\n".join(block))
    return "\n\n".join(blocks)
