'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for slash-command detection, parsing, argv and execution.

The parser is the security boundary of the feature: a message that starts with
`/` must never reach the agent, and the argv it produces must reach the cluster
CLI as literal arguments. These tests therefore assert on the exact argv array
and on the absence of a shell, not only on the rendered text.
'''

import json
import os
import sys
import time

import pytest

import slash_commands
from command_errors import CommandError


def test_leading_slash_is_a_command():
    assert slash_commands.is_command("/list") is True
    assert slash_commands.is_command("   /list") is True


def test_slash_later_in_the_message_is_ordinary_text():
    assert slash_commands.is_command("please run /list") is False
    assert slash_commands.is_command("hello") is False
    assert slash_commands.is_command("") is False


def test_non_string_is_not_a_command():
    assert slash_commands.is_command(None) is False


def test_bare_slash_is_an_error():
    with pytest.raises(CommandError) as error:
        slash_commands.parse_command("/")
    assert "bare" in str(error.value).lower()


def test_unknown_command_is_an_error():
    with pytest.raises(CommandError) as error:
        slash_commands.parse_command("/nonsense")
    assert "Unknown command" in str(error.value)


def test_unknown_command_error_mentions_help():
    with pytest.raises(CommandError) as error:
        slash_commands.parse_command("/nonsense")
    assert "/help" in str(error.value)


def test_arity_is_enforced_for_too_few_arguments():
    with pytest.raises(CommandError) as error:
        slash_commands.parse_command("/info")
    assert "Usage:" in str(error.value)


def test_arity_is_enforced_for_too_many_arguments():
    with pytest.raises(CommandError) as error:
        slash_commands.parse_command("/list extra")
    assert "Usage:" in str(error.value)


def test_command_name_is_case_insensitive():
    parsed = slash_commands.parse_command("/LIST")
    assert parsed.name == "list"


def test_arguments_are_split_on_whitespace():
    parsed = slash_commands.parse_command("/info sess.123")
    assert parsed.args == ("sess.123",)


def test_send_keeps_the_remaining_words_as_separate_arguments():
    parsed = slash_commands.parse_command("/send ep1 sess1 hello there")
    assert parsed.args == ("ep1", "sess1", "hello", "there")


def test_list_argv_requests_json():
    """The bridge renders the listing itself, so it must ask for JSON."""
    parsed = slash_commands.parse_command("/list")
    assert slash_commands.build_argv(parsed) == ["list", "--json"]


def test_endpoints_argv_requests_json():
    parsed = slash_commands.parse_command("/endpoints")
    assert slash_commands.build_argv(parsed) == ["endpoints", "--json"]


def test_result_maps_to_the_cluster_status_subcommand():
    parsed = slash_commands.parse_command("/result cmd_123")
    assert slash_commands.build_argv(parsed) == ["status", "cmd_123"]


def test_interrupt_is_soft_only():
    parsed = slash_commands.parse_command("/interrupt ep1 sess1")
    assert slash_commands.build_argv(parsed) == ["interrupt", "soft", "ep1", "sess1"]


def test_resume_uses_the_session_flag():
    parsed = slash_commands.parse_command("/resume ep1 sess1")
    assert slash_commands.build_argv(parsed) == ["resume", "ep1", "-s", "sess1"]


def test_stop_argv_carries_yes_and_json():
    """The confirmed argv uses the resolved target, never the raw token."""
    spec = slash_commands.REGISTRY["stop"]
    argv = spec.build_argv(("ep1", "sess1", "gen-7"))
    assert argv == ["stop", "ep1", "sess1", "gen-7", "--yes", "--json"]


def test_clean_argv_carries_yes_and_json():
    spec = slash_commands.REGISTRY["clean"]
    argv = spec.build_argv(("ep1", "sess1", "gen-7"))
    assert argv == ["clean", "ep1", "sess1", "gen-7", "--yes", "--json"]


def test_local_command_has_no_cluster_argv():
    parsed = slash_commands.parse_command("/help")
    with pytest.raises(CommandError):
        slash_commands.build_argv(parsed)


def test_help_lists_every_registered_command():
    text = slash_commands.help_text()
    for name in slash_commands.REGISTRY:
        assert f"/{name}" in text


def test_help_does_not_advertise_exec_or_start():
    text = slash_commands.help_text()
    assert "/exec" not in text
    assert "/start" not in text


def test_registry_kinds_are_explicit():
    assert slash_commands.REGISTRY["status"].kind == slash_commands.KIND_LOCAL
    assert slash_commands.REGISTRY["stop"].kind == slash_commands.KIND_DESTRUCTIVE
    assert slash_commands.REGISTRY["clean"].kind == slash_commands.KIND_DESTRUCTIVE
    assert slash_commands.REGISTRY["list"].kind == slash_commands.KIND_CLUSTER
    assert slash_commands.REGISTRY["exit"].kind == slash_commands.KIND_PASSTHROUGH


def test_exit_command_has_no_cluster_argv():
    """`/exit` is passthrough, so it must never build a cluster argv."""

    parsed = slash_commands.parse_command("/exit")
    with pytest.raises(slash_commands.CommandError):
        slash_commands.build_argv(parsed)


def test_missing_binary_is_reported_not_raised(tmp_path):
    result = slash_commands.run_cluster_command(
        ["list"], str(tmp_path / "absent-cli"), 5.0
    )
    assert result.ok is False
    assert result.missing_binary is True
    assert "not found" in result.error


def test_non_zero_exit_is_a_failure(tmp_path):
    script = tmp_path / "failing-cli"
    script.write_text("#!/bin/sh\necho 'boom' >&2\nexit 3\n", encoding="utf-8")
    os.chmod(script, 0o755)

    result = slash_commands.run_cluster_command(["list"], str(script), 5.0)
    assert result.ok is False
    assert result.exit_code == 3
    assert "boom" in result.error


def test_timeout_is_reported_and_the_process_is_killed(tmp_path):
    script = tmp_path / "slow-cli"
    script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    os.chmod(script, 0o755)

    started = time.monotonic()
    result = slash_commands.run_cluster_command(["list"], str(script), 0.5)
    elapsed = time.monotonic() - started

    assert result.ok is False
    assert result.timed_out is True
    # The wrapper must not wait for the child's own sleep to finish.
    assert elapsed < 10.0


def test_output_is_capped_with_an_explicit_marker(tmp_path):
    script = tmp_path / "chatty-cli"
    script.write_text("#!/bin/sh\nprintf 'x%.0s' $(seq 1 5000)\n", encoding="utf-8")
    os.chmod(script, 0o755)

    result = slash_commands.run_cluster_command(["list"], str(script), 5.0, 200)
    assert result.ok is True
    assert len(result.output) <= 200
    assert slash_commands.TRUNCATION_MARKER in result.output


def test_shell_metacharacters_reach_the_cli_literally(tmp_path):
    """A chat message must never be interpreted by a shell.

    The script echoes each argument on its own line, so the assertion proves the
    CLI received the metacharacters as data rather than as syntax.
    """
    script = tmp_path / "echo-cli"
    script.write_text('#!/bin/sh\nfor arg in "$@"; do echo "$arg"; done\n', encoding="utf-8")
    os.chmod(script, 0o755)

    hostile = "; rm -rf /tmp/should-not-exist $(id)"
    result = slash_commands.run_cluster_command(
        ["send", "ep1", "sess1", hostile], str(script), 5.0
    )

    assert result.ok is True
    assert hostile in result.output
    assert "uid=" not in result.output


def test_render_result_reports_failure_as_failure():
    parsed = slash_commands.parse_command("/list")
    result = slash_commands.CliResult(ok=False, error="cluster is down")
    text = slash_commands.render_result(parsed, result, 0)
    assert text.startswith("/list failed:")
    assert "cluster is down" in text


def test_render_result_reports_empty_output():
    parsed = slash_commands.parse_command("/list")
    result = slash_commands.CliResult(ok=True, output="   ")
    assert "no output" in slash_commands.render_result(parsed, result, 0)


def test_render_result_passes_through_a_command_without_a_renderer():
    """A command with no renderer forwards the CLI text unchanged."""
    parsed = slash_commands.parse_command("/info sess-1")
    result = slash_commands.CliResult(ok=True, output="  detail  ")
    assert slash_commands.render_result(parsed, result, 0) == "detail"


def test_render_result_renders_the_listing_document():
    parsed = slash_commands.parse_command("/list")
    document = [
        {
            "endpoint_id": "ep1",
            "provider_session_id": "prov-1",
            "provider_display_name": "worker",
            "state": "running",
        }
    ]
    result = slash_commands.CliResult(ok=True, output=json.dumps(document))
    text = slash_commands.render_result(parsed, result, 0)
    assert "1. worker  [running]" in text
    assert "{" not in text


def test_render_result_reports_malformed_json_as_a_failure():
    """A truncated document must never be forwarded as if it were an answer."""
    parsed = slash_commands.parse_command("/list")
    result = slash_commands.CliResult(ok=True, output='[{"endpoint_id": "ep1"')
    text = slash_commands.render_result(parsed, result, 0)
    assert text.startswith("/list failed: cluster returned invalid JSON")


def test_render_result_caps_the_rendered_reply():
    parsed = slash_commands.parse_command("/list")
    document = [
        {
            "endpoint_id": f"ep{index}",
            "provider_session_id": f"prov-{index}",
            "provider_display_name": "worker" * 20,
            "state": "running",
        }
        for index in range(40)
    ]
    result = slash_commands.CliResult(ok=True, output=json.dumps(document))
    text = slash_commands.render_result(parsed, result, 0, 500)
    assert len(text) <= 500
    assert slash_commands.TRUNCATION_MARKER in text


def test_uncapped_run_keeps_a_document_whole(tmp_path):
    """A parsed document must arrive intact, or the JSON is invalid."""
    script = tmp_path / "json-cli"
    payload = json.dumps([{"endpoint_id": "ep1", "state": "running"}])
    script.write_text(
        f"#!/bin/sh\nprintf '%s' '{payload}'\n", encoding="utf-8"
    )
    os.chmod(script, 0o755)

    capped = slash_commands.run_cluster_command(["list"], str(script), 5.0, 10)
    uncapped = slash_commands.run_cluster_command(
        ["list"], str(script), 5.0, 10, False
    )

    assert slash_commands.TRUNCATION_MARKER in capped.output
    assert uncapped.output == payload
