'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-28
Purpose: Render one classified `/status` report as grouped plain WeChat text.

Classification lives in `agent_status` and answers what is true; this module only
decides how that answer is laid out. The split keeps each file small enough to
read in one pass, and it keeps the layout free of any judgement about liveness.

Grouping is the only readability mechanism available. WeChat renders a
proportional font, so space-padded columns do not align; a section per question
and one fact per line is what makes the reply readable on a phone.

A missing value is always named as not reported. It is never rendered as zero,
because zero is a real measurement and a fabricated reading is worse than an
honest gap. The runtime object in particular exists only while the session
process is alive, so its absence for a stopped session is a legitimate answer
and must not become a zero-filled block.
'''

from agent_status import AgentStatusReport, RuntimeInfo, SessionMetrics
from chat_format import (
    NOT_REPORTED,
    abbreviate_count,
    short_workspace,
)

# The separator used between facts on one line. It matches the vocabulary the
# cluster listing already uses, so both replies read the same way.
SEP = " · "


def _section(title: str, lines: list[str]) -> str:
    """Render one titled section.

    Args:
        title (str): The section name, shown in brackets.
        lines (list[str]): The section body, one fact per line.

    Returns:
        str: The section, without a trailing newline.
    """
    return "\n".join([f"[{title}]", *lines])


def _identity_block(report: AgentStatusReport) -> str:
    """Render who this session is.

    Args:
        report (AgentStatusReport): The classified report.

    Returns:
        str: The identity section.
    """
    lines = [
        f"session: {report.session_name}",
        f"provider session id: {report.session_id or NOT_REPORTED}",
        f"workspace: {short_workspace(report.workspace) or report.workspace}",
    ]
    model = ""
    if report.metrics is not None:
        model = report.metrics.model_name
    if not model and report.runtime is not None:
        model = report.runtime.model_name
    lines.append(f"model: {model or NOT_REPORTED}")
    if report.metrics is not None and report.metrics.create_time_relative:
        lines.append(f"started: {report.metrics.create_time_relative}")
    return _section("identity", lines)


def _liveness_block(report: AgentStatusReport) -> str:
    """Render whether the agent process is alive and how fresh the reading is.

    Args:
        report (AgentStatusReport): The classified report.

    Returns:
        str: The liveness section.
    """
    pid = report.pid
    if pid is None and report.runtime is not None and report.runtime.available:
        pid = report.runtime.pid
    lines = [
        f"state: {report.state}",
        f"pid: {pid if pid is not None else NOT_REPORTED}",
        f"last observed: {report.observed_at}",
        f"freshness: {report.freshness}",
    ]
    return _section("liveness", lines)


def _tokens_block(metrics: SessionMetrics) -> str:
    """Render token consumption and cache reuse.

    Args:
        metrics (SessionMetrics): The persisted counters.

    Returns:
        str: The tokens section.
    """
    lines = [
        SEP.join(
            [
                f"total {abbreviate_count(metrics.total_usage_tokens)}",
                f"prompt {abbreviate_count(metrics.total_prompt_tokens)}",
                f"completion {abbreviate_count(metrics.total_completion_tokens)}",
            ]
        ),
        SEP.join(
            [
                f"cached {abbreviate_count(metrics.total_cached_tokens)}",
                f"cache hit {metrics.cache_hit_rate}",
            ]
        ),
        SEP.join(
            [
                f"largest prompt {abbreviate_count(metrics.max_prompt_tokens)}",
            ]
        ),
    ]
    return _section("tokens", lines)


def _activity_block(metrics: SessionMetrics) -> str:
    """Render turns, requests, and tool work.

    Args:
        metrics (SessionMetrics): The persisted counters.

    Returns:
        str: The activity section.
    """
    tool_seconds = (
        f"{metrics.tool_duration_ms_sum / 1000:.1f}s"
        if metrics.tool_duration_ms_sum is not None
        else NOT_REPORTED
    )
    first_byte = (
        f"{metrics.first_byte_avg_ms:.0f}ms"
        if metrics.first_byte_avg_ms is not None
        else NOT_REPORTED
    )
    peak = (
        f"{metrics.requests_per_minute_max}/min"
        if metrics.requests_per_minute_max is not None
        else NOT_REPORTED
    )
    lines = [
        SEP.join(
            [
                f"turns {abbreviate_count(metrics.turn_total_count)}",
                f"llm requests {abbreviate_count(metrics.llm_request_count)}",
                f"tool calls {abbreviate_count(metrics.tool_call_count)}",
            ]
        ),
        SEP.join(
            [
                f"tool time {tool_seconds}",
                f"first byte avg {first_byte}",
                f"peak {peak}",
            ]
        ),
    ]
    return _section("activity", lines)


def _problems_block(metrics: SessionMetrics) -> str:
    """Render only the counters that indicate trouble.

    A zero is not repeated for every counter, because a wall of zeros hides the
    one number that matters. When nothing is wrong the section says so once.

    Args:
        metrics (SessionMetrics): The persisted counters.

    Returns:
        str: The problems section.
    """
    checks = (
        ("turn failures", metrics.turn_failure_count),
        ("interrupts", metrics.turn_interrupt_count),
        ("llm failures", metrics.llm_request_failure_count),
        ("content errors", metrics.response_content_errors),
        ("tool errors", metrics.tool_error_count),
        ("heavy warnings", metrics.heavy_task_warning_count),
        ("heavy blocks", metrics.heavy_task_block_count),
    )
    reported = [(label, value) for label, value in checks if value is not None]
    if not reported:
        return _section("problems", [NOT_REPORTED])
    raised = [f"{label} {value}" for label, value in reported if value > 0]
    if not raised:
        return _section("problems", ["none"])
    return _section("problems", [SEP.join(raised)])


def _messages_block(runtime: RuntimeInfo) -> str:
    """Render the live message flow and tool inventory.

    Args:
        runtime (RuntimeInfo): The live runtime reading.

    Returns:
        str: The messages section.
    """
    lines = [
        SEP.join(
            [
                f"user to agent {abbreviate_count(runtime.user2agent_messages)}",
                f"agent to llm {abbreviate_count(runtime.agent2llm_messages)}",
            ]
        ),
        SEP.join(
            [
                f"live tool calls {abbreviate_count(runtime.tool_calls_total)}",
                f"tools available {abbreviate_count(runtime.tools_available)}",
            ]
        ),
    ]
    if runtime.max_tokens is not None:
        lines.append(f"model max tokens {abbreviate_count(runtime.max_tokens)}")
    return _section("messages", lines)


def render_status(report: AgentStatusReport) -> str:
    """Render one `/status` report as grouped plain WeChat text.

    Args:
        report (AgentStatusReport): The classified report.

    Returns:
        str: Plain text suitable for the WeChat text item.
    """
    blocks = ["Agent status", _identity_block(report), _liveness_block(report)]

    if report.metrics is not None:
        blocks.append(_tokens_block(report.metrics))
        blocks.append(_activity_block(report.metrics))
        blocks.append(_problems_block(report.metrics))
    elif not report.is_unknown:
        blocks.append(_section("tokens", [NOT_REPORTED]))

    runtime = report.runtime
    if runtime is not None and runtime.available:
        blocks.append(_messages_block(runtime))
    elif report.is_absent:
        blocks.append(
            _section("messages", ["no live process · runtime data unavailable"])
        )
    elif runtime is not None and runtime.error_code:
        blocks.append(_section("messages", [f"runtime unavailable: {runtime.error_code}"]))

    if report.metrics_detail:
        blocks.append(_section("counters", [report.metrics_detail]))
    if report.detail:
        blocks.append(_section("detail", [report.detail]))
    if report.is_unknown:
        blocks.append(
            "This reading is unknown, not absent: the query did not prove that "
            "no agent is running."
        )
    elif report.is_absent:
        blocks.append("No live agent process was found for this session.")
    return "\n\n".join(blocks)
