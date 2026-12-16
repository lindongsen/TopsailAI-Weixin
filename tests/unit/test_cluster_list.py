'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Unit tests for the Agent Cluster JSON inventory renderer.

The renderer is the whole point of the readable-output change, so it is tested
directly rather than only through a slash command. Three properties matter:

1. It never invents data. A field the cluster did not report is omitted, and a
   stale, unknown, or failed collection is marked, because a frozen reading must
   not look like a current one.
2. It never lets a field break the layout. A display name is derived from task
   text an operator typed, so a newline in it would forge a session block.
3. It degrades honestly. A document of the wrong shape is an error, not an
   empty listing.
'''

import pytest

import cluster_list
from command_errors import CommandError


def _session(**overrides) -> dict:
    """Build one session row in the documented `list --json` shape.

    Args:
        **overrides: Fields to replace or add.

    Returns:
        dict: The row.
    """
    row = {
        "endpoint_id": "ep1",
        "cluster_session_id": "sess-1",
        "provider_session_id": "prov-1",
        "provider_display_name": "worker",
        "provider_generation": "gen-7",
        "state": "running",
    }
    row.update(overrides)
    return row


def test_a_session_renders_as_one_readable_block():
    text = cluster_list.render_session_list([_session()], 0)
    assert "Sessions: 1 active on 1 endpoint" in text
    assert "1. worker  [running]" in text
    assert "prov-1 @ ep1" in text
    # The reply is plain text, never the raw JSON document.
    assert "{" not in text


def test_the_summary_counts_states_and_endpoints():
    rows = [
        _session(),
        _session(provider_session_id="prov-2", state="waiting_input"),
        _session(provider_session_id="prov-3", endpoint_id="ep2"),
    ]
    text = cluster_list.render_session_list(rows, 0)
    assert "Sessions: 3 active on 2 endpoints" in text
    assert "running 2" in text
    assert "waiting for input 1" in text


def test_a_wire_state_is_shown_as_a_human_phrase():
    text = cluster_list.render_session_list([_session(state="waiting_input")], 0)
    assert "waiting for input" in text
    assert "waiting_input" not in text


def test_an_unreported_state_is_named_not_blank():
    text = cluster_list.render_session_list([_session(state="")], 0)
    assert "unknown state" in text


def test_message_counts_are_shown_when_reported():
    row = _session(messages={"inbound": 3, "outbound": 4})
    text = cluster_list.render_session_list([row], 0)
    assert "messages: 3 in, 4 out" in text


def test_a_zero_message_count_is_shown_not_dropped():
    """Zero is a real count, so it must not be treated as missing."""
    row = _session(messages={"inbound": 0, "outbound": 0})
    text = cluster_list.render_session_list([row], 0)
    assert "messages: 0 in, 0 out" in text


def test_a_missing_message_count_is_omitted():
    text = cluster_list.render_session_list([_session()], 0)
    assert "messages:" not in text


def test_a_long_workspace_is_shortened():
    row = _session(provider_project_workspace="/opt/git/ai/user/work/project")
    text = cluster_list.render_session_list([row], 0)
    assert ".../work/project" in text
    assert "/opt/git/ai/user/work/project" not in text


def test_a_stale_row_is_marked():
    text = cluster_list.render_session_list([_session(stale=True)], 0)
    assert "[stale]" in text


def test_an_unknown_row_is_marked():
    text = cluster_list.render_session_list([_session(unknown=True)], 0)
    assert "[unknown]" in text


def test_a_failed_collection_is_marked():
    row = _session(collection_status="failed")
    text = cluster_list.render_session_list([row], 0)
    assert "[collection failed]" in text


def test_a_successful_collection_is_not_marked():
    row = _session(collection_status="succeeded")
    text = cluster_list.render_session_list([row], 0)
    assert "collection" not in text


def test_a_newline_in_a_display_name_cannot_forge_a_block():
    """A name comes from task text, so it must never introduce a line."""
    row = _session(provider_display_name="evil\n2. victim  [running]\n   p2 @ ep9")
    text = cluster_list.render_session_list([row], 0)
    lines = text.split("\n")
    # Exactly one line may open a block, and it is the real session's.
    numbered = [line for line in lines if line[:1].isdigit() and ". " in line[:4]]
    assert len(numbered) == 1
    assert numbered[0].startswith("1. ")
    assert not any(line.startswith("2. ") for line in lines)


def test_an_idle_endpoint_is_summarized_not_rendered_as_a_session():
    rows = [
        _session(),
        {
            "endpoint_id": "ep9",
            "state": cluster_list.IDLE_STATE,
            "provider_session_id": "",
            "cluster_session_id": "",
        },
    ]
    text = cluster_list.render_session_list(rows, 0)
    assert "Sessions: 1 active on 1 endpoint" in text
    assert "Idle endpoints: ep9" in text
    assert "unnamed session" not in text


def test_no_sessions_reports_it_plainly():
    rows = [{"endpoint_id": "ep9", "state": cluster_list.IDLE_STATE}]
    text = cluster_list.render_session_list(rows, 0)
    assert "No active sessions." in text
    assert "Idle endpoints: ep9" in text


def test_an_empty_listing_reports_no_sessions():
    assert cluster_list.render_session_list([], 0) == "No active sessions."


def test_a_listing_that_is_not_a_list_is_an_error():
    with pytest.raises(CommandError):
        cluster_list.render_session_list({"sessions": []}, 0)


def test_non_dict_rows_are_ignored():
    text = cluster_list.render_session_list([_session(), "junk", 7], 0)
    assert "Sessions: 1 active" in text


def test_the_freshest_observation_time_is_shown():
    rows = [_session(last_success_at_ms=1700000000000)]
    text = cluster_list.render_session_list(rows, 0)
    assert "Updated " in text


def test_an_endpoint_renders_as_one_readable_block():
    rows = [
        {
            "endpoint_id": "ep-1",
            "hostname": "host-1",
            "connection_state": "online",
            "observed_at_ms": 1700000000000,
        }
    ]
    text = cluster_list.render_endpoint_list(rows, 0)
    assert "Endpoints: 1" in text
    assert "1. ep-1  [online]" in text
    assert "host host-1" in text
    assert "{" not in text


def test_an_offline_endpoint_is_spelled_out():
    rows = [{"endpoint_id": "ep-1", "connection_state": "offline"}]
    text = cluster_list.render_endpoint_list(rows, 0)
    assert "[offline]" in text


def test_a_hostname_equal_to_the_endpoint_is_not_repeated():
    rows = [{"endpoint_id": "ep-1", "hostname": "ep-1", "connection_state": "online"}]
    text = cluster_list.render_endpoint_list(rows, 0)
    assert "host ep-1" not in text


def test_no_endpoints_reports_it_plainly():
    assert cluster_list.render_endpoint_list([], 0) == "No endpoints are registered."


def test_an_endpoint_listing_that_is_not_a_list_is_an_error():
    with pytest.raises(CommandError):
        cluster_list.render_endpoint_list({"endpoints": []}, 0)
