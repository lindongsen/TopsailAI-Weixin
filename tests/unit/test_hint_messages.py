'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Unit tests for the hint-message classification.

The failed-reply cache must keep only body content. A hint message reports a
stage, a tool call, a context summary, or a request for input, and replaying it
after the channel recovers would only re-deliver stale noise. These tests pin
the classification against the convention the messages already carry: the
listener status prefixes and stage texts, and the hook notice tags.
'''

import pytest

from hint_messages import is_hint_message
from progress import (
    ERROR_PREFIX,
    PROGRESS_PREFIX,
    STATUS_PREFIX,
    SUCCESS_PREFIX,
    format_stage,
)


@pytest.mark.parametrize(
    "event",
    [
        "received",
        "delivered",
        "queued",
        "agent_started",
        "agent_start_failed",
        "ac_completed",
        "ac_failed",
        "rejected",
    ],
)
def test_every_rendered_stage_line_is_a_hint(event):
    assert is_hint_message(format_stage(event)) is True


def test_a_stage_line_with_a_detail_is_a_hint():
    text = format_stage("agent_start_failed", "boom")
    assert is_hint_message(text) is True


def test_an_unknown_event_fallback_is_a_hint():
    assert is_hint_message(format_stage("some_new_event")) is True


@pytest.mark.parametrize(
    "text",
    [
        "🔄 [manager] [Summary] user2agent: generate started",
        "✅ [manager] [Summary] agent2llm: apply succeeded",
        "❌ [member:wx-ops] [Summary] user2agent: generate failed",
        "🛠️ [manager] [Tool call] operate_task_pool submit task-1",
        "⏳ [manager] [Tool call] operate_task_pool waiting for a task message",
        "❓ [manager] [Input needed] The agent is waiting for your answer.",
        "❓ [unknown] [Input needed] pick one",
    ],
)
def test_every_hook_notice_is_a_hint(text):
    assert is_hint_message(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "The answer is 42.",
        "❌ The build failed because the test timed out.",
        "✅ Done: the package was installed.",
        "🔄 Working on it, one moment.",
        "ℹ️ Here is the summary you asked for.",
        "💬 [Reply] still working on it",
        "❌ Message rejected: it was too short to be a real request.",
        "Summary: the agent finished the task.",
        "Tool call results are in the log.",
    ],
)
def test_body_content_is_not_a_hint(text):
    assert is_hint_message(text) is False


def test_a_status_prefix_with_unrelated_body_is_not_a_hint():
    """A leading symbol alone proves nothing: the human's rule gives every
    WeChat message a leading status symbol, including task results."""
    assert is_hint_message(f"{ERROR_PREFIX}the deploy failed") is False
    assert is_hint_message(f"{SUCCESS_PREFIX}all tests passed") is False
    assert is_hint_message(f"{PROGRESS_PREFIX}step 2 of 5") is False
    assert is_hint_message(f"{STATUS_PREFIX}here is the report") is False


def test_blank_and_non_string_values_are_not_hints():
    assert is_hint_message("") is False
    assert is_hint_message("   ") is False
    assert is_hint_message(None) is False
