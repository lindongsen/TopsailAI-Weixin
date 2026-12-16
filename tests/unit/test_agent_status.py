'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for `/status` classification and for command dispatch.

`/status` answers one narrow question: what is the state of the agent this
listener itself launched. A failed or malformed observation must be reported as
unknown, never as absent, because a failed query is not evidence that no agent
is running and reporting absence would invite a duplicate launch.
'''

import asyncio

import pytest

import agent_status
from agent_status import build_status_report
from agent_status_render import render_status

SESSION = "sess-abc"
# Matches the observation time used by `_row`, so freshness is judged on one
# time axis instead of comparing a fixed constant with a real timestamp.
NOW = 1_795_582_800_000


def _row(**overrides) -> dict:
    """Build one `workspace list --json` row.

    Args:
        **overrides: Fields to replace.

    Returns:
        dict: A listing row with the measured field names.
    """
    row = {
        "session_name": "worker-1",
        "session_id": SESSION,
        "pid": 4242,
        "process_generation": "gen-3",
        "status": "input",
        "project_workspace": "/srv/projects/topsailai-weixin",
        "last_stats": {"current_time": "2026-11-25T13:00:00+08:00"},
    }
    row.update(overrides)
    return row


def test_live_row_is_reported_with_every_required_field():
    report = build_status_report([_row()], SESSION, NOW)
    assert report.is_unknown is False
    assert report.is_absent is False
    assert report.session_name == "worker-1"
    assert report.session_id == SESSION
    assert report.state == "input"
    assert report.workspace.endswith("topsailai-weixin")
    assert report.observed_at == "2026-11-25T13:00:00+08:00"


def test_no_matching_row_is_absent():
    report = build_status_report([_row(session_id="other")], SESSION, NOW)
    assert report.is_absent is True
    assert report.state == "absent"


def test_failed_listing_is_unknown_not_absent():
    report = build_status_report(None, SESSION, NOW, detail="CLI timed out")
    assert report.is_unknown is True
    assert report.is_absent is False
    assert "CLI timed out" in report.detail


def test_malformed_items_are_unknown():
    report = build_status_report({"items": []}, SESSION, NOW)
    assert report.is_unknown is True


def test_several_live_rows_are_unknown():
    rows = [_row(pid=1), _row(pid=2)]
    report = build_status_report(rows, SESSION, NOW)
    assert report.is_unknown is True
    assert "several live rows" in report.detail


def test_missing_state_is_unknown():
    report = build_status_report([_row(status="")], SESSION, NOW)
    assert report.is_unknown is True


def test_no_recorded_session_is_unknown():
    report = build_status_report([], "", NOW)
    assert report.is_unknown is True
    assert "no session has been recorded" in report.detail


def test_old_observation_time_is_stale():
    report = build_status_report(
        [_row(last_stats={"current_time": "2026-11-25T10:00:00+08:00"})],
        SESSION,
        NOW,
        stale_after_ms=60_000,
    )
    assert report.freshness == agent_status.FRESHNESS_STALE


def test_missing_observation_time_is_stale():
    report = build_status_report([_row(last_stats={})], SESSION, NOW)
    assert report.freshness == agent_status.FRESHNESS_STALE
    assert report.observed_at == agent_status.NOT_REPORTED


def test_task_rows_are_ignored():
    rows = [_row(is_task=True, session_id=SESSION)]
    report = build_status_report(rows, SESSION, NOW)
    assert report.is_absent is True


def test_render_states_that_unknown_is_not_absent():
    report = build_status_report(None, SESSION, NOW, detail="query failed")
    text = render_status(report)
    assert "unknown, not absent" in text
    assert "query failed" in text


def test_render_states_absence_explicitly():
    report = build_status_report([], SESSION, NOW)
    text = render_status(report)
    assert "No live agent process was found" in text


def test_render_lists_the_required_fields():
    text = render_status(build_status_report([_row()], SESSION, NOW))
    for label in (
        "session:",
        "provider session id:",
        "state:",
        "workspace:",
        "last observed:",
        "freshness:",
    ):
        assert label in text


def _counters(**overrides) -> dict:
    """Build the persisted counter fields one session reports.

    Args:
        **overrides: Fields to replace.

    Returns:
        dict: Counter fields with the measured names.
    """
    counters = {
        "total_prompt_tokens": 120_000,
        "total_completion_tokens": 8_000,
        "total_usage_tokens": 128_000,
        "total_cached_tokens": 60_000,
        "turn_total_count": 12,
        "turn_failure_count": 0,
        "turn_interrupt_count": 1,
        "llm_request_count": 30,
        "llm_request_failure_count": 0,
        "response_content_errors": 0,
        "tool_call_count": 96,
        "tool_error_count": 2,
        "tool_duration_ms_sum": 4_500.0,
        "first_byte_avg_ms": 820.0,
        "requests_per_minute_max": 9,
        "max_prompt_tokens": 31_000,
        "heavy_task_warning_count": 0,
        "heavy_task_block_count": 0,
        "model_name": "DeepSeek-V4-Flash-Preview",
        "create_time_relative": "2 hours ago",
    }
    counters.update(overrides)
    return counters


def _runtime(**overrides) -> dict:
    """Build one live `runtime` object.

    Args:
        **overrides: Fields to replace.

    Returns:
        dict: A runtime object shaped like the measured one.
    """
    runtime = {
        "state": "ok",
        "pid": 4242,
        "data": {
            "model": {"name": "DeepSeek-V4-Flash-Preview", "max_tokens": 30_000},
            "agent2llm": {"messages": 45},
            "user2agent": {"messages": 6},
            "tool_calls": {"total": 129},
            "tools": {"available": 28},
            "session": {"id": SESSION, "ephemeral": False},
        },
    }
    runtime.update(overrides)
    return runtime


def test_live_row_carries_metrics_and_runtime():
    report = build_status_report(
        [_row(**_counters(), runtime=_runtime())], SESSION, NOW
    )
    assert report.metrics is not None
    assert report.metrics.total_usage_tokens == 128_000
    assert report.metrics.tool_call_count == 96
    assert report.metrics.model_name == "DeepSeek-V4-Flash-Preview"
    assert report.runtime is not None
    assert report.runtime.available is True
    assert report.runtime.pid == 4242
    assert report.runtime.agent2llm_messages == 45
    assert report.runtime.user2agent_messages == 6
    assert report.runtime.tool_calls_total == 129
    assert report.runtime.tools_available == 28
    assert report.runtime.max_tokens == 30_000
    assert report.runtime.ephemeral is False


def test_missing_runtime_is_unavailable_not_zero_filled():
    report = build_status_report([_row(**_counters())], SESSION, NOW)
    assert report.runtime is not None
    assert report.runtime.available is False
    assert report.runtime.pid is None
    assert report.runtime.agent2llm_messages is None
    assert report.runtime.tool_calls_total is None


def test_runtime_state_other_than_ok_is_unavailable():
    report = build_status_report(
        [_row(runtime={"state": "unavailable", "error_code": "endpoint_missing"})],
        SESSION,
        NOW,
    )
    assert report.runtime.available is False
    assert report.runtime.error_code == "endpoint_missing"


def test_runtime_without_data_is_unavailable():
    report = build_status_report([_row(runtime={"state": "ok"})], SESSION, NOW)
    assert report.runtime.available is False
    assert report.runtime.error_code == "runtime data missing"


def test_row_without_counters_reports_no_metrics():
    report = build_status_report([_row()], SESSION, NOW)
    assert report.metrics is None


def test_cache_hit_rate_matches_the_cli_formula():
    report = build_status_report([_row(**_counters())], SESSION, NOW)
    assert report.metrics.cache_hit_rate == "50.0%"


def test_cache_hit_rate_is_not_reported_without_a_prompt_count():
    report = build_status_report(
        [_row(**_counters(total_prompt_tokens=None))], SESSION, NOW
    )
    assert report.metrics.cache_hit_rate == agent_status.NOT_REPORTED


def test_absent_report_recovers_identity_from_the_detail_document():
    document = {
        "session_id": SESSION,
        "session_name": "worker-1",
        "project_workspace": "/srv/projects/topsailai-weixin",
        **_counters(),
    }
    report = build_status_report([], SESSION, NOW, detail_document=document)
    assert report.is_absent is True
    assert report.session_name == "worker-1"
    assert report.workspace == "/srv/projects/topsailai-weixin"
    assert report.metrics is not None
    assert report.metrics.total_usage_tokens == 128_000


def test_absent_report_without_a_document_names_the_gap():
    report = build_status_report([], SESSION, NOW)
    assert report.is_absent is True
    assert report.session_name == agent_status.NOT_REPORTED
    assert report.metrics is None


def test_detail_error_never_flips_the_absent_verdict():
    report = build_status_report(
        [], SESSION, NOW, detail_error="session info exited 1"
    )
    assert report.is_absent is True
    assert report.is_unknown is False
    assert report.metrics_detail == "session info exited 1"


def test_detail_document_never_overrides_a_live_verdict():
    document = {"session_name": "stale-name", **_counters()}
    report = build_status_report(
        [_row(**_counters(), runtime=_runtime())],
        SESSION,
        NOW,
        detail_document=document,
    )
    assert report.is_absent is False
    assert report.state == "input"
    assert report.session_name == "worker-1"


def test_detail_document_never_overrides_an_unknown_verdict():
    report = build_status_report(
        None, SESSION, NOW, detail="CLI timed out", detail_document={"session_name": "x"}
    )
    assert report.is_unknown is True
    assert report.session_name == agent_status.NOT_REPORTED


def test_render_groups_the_reply_into_sections():
    text = render_status(
        build_status_report([_row(**_counters(), runtime=_runtime())], SESSION, NOW)
    )
    for section in ("[identity]", "[liveness]", "[tokens]", "[activity]", "[problems]", "[messages]"):
        assert section in text


def test_render_abbreviates_long_token_counts():
    text = render_status(build_status_report([_row(**_counters())], SESSION, NOW))
    assert "total 128K" in text
    assert "128000" not in text


def test_render_names_the_live_runtime_reading():
    text = render_status(
        build_status_report([_row(**_counters(), runtime=_runtime())], SESSION, NOW)
    )
    assert "user to agent 6" in text
    assert "agent to llm 45" in text
    assert "live tool calls 129" in text
    assert "tools available 28" in text


def test_render_absent_states_that_runtime_is_unavailable():
    text = render_status(build_status_report([], SESSION, NOW))
    assert "no live process" in text
    assert "runtime data unavailable" in text
    assert "pid: 0" not in text


def test_render_absent_shows_persisted_counters():
    document = {"session_name": "worker-1", **_counters()}
    text = render_status(
        build_status_report([], SESSION, NOW, detail_document=document)
    )
    assert "total 128K" in text
    assert "No live agent process was found" in text


def test_render_reports_a_detail_error_beside_the_counters():
    text = render_status(
        build_status_report([], SESSION, NOW, detail_error="session info exited 1")
    )
    assert "[counters]" in text
    assert "session info exited 1" in text
    assert "No live agent process was found" in text


def test_render_unknown_omits_the_counter_sections():
    text = render_status(build_status_report(None, SESSION, NOW, detail="query failed"))
    assert "[tokens]" not in text
    assert "[activity]" not in text
    assert "unknown, not absent" in text


def test_render_problems_says_none_when_every_counter_is_clean():
    clean = _counters(
        turn_failure_count=0,
        turn_interrupt_count=0,
        llm_request_failure_count=0,
        response_content_errors=0,
        tool_error_count=0,
        heavy_task_warning_count=0,
        heavy_task_block_count=0,
    )
    text = render_status(build_status_report([_row(**clean)], SESSION, NOW))
    assert "[problems]\nnone" in text


def test_render_problems_lists_only_raised_counters():
    text = render_status(build_status_report([_row(**_counters())], SESSION, NOW))
    assert "interrupts 1" in text
    assert "tool errors 2" in text
    assert "turn failures 0" not in text
