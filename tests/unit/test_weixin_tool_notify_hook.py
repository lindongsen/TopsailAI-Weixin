"""
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-21
Purpose: Unit tests for the tool-execute WeChat notification hook.

The hook turns the tool-execute Hook Point payload into one English WeChat
message for the mutating actions of operate_task_pool and execute_ac_command.
The tests pin the rules that make it safe: query-only actions stay silent, wait
notifies on the before phase, the message carries metadata only, and a bridge
failure never breaks the tool call. A control test fails when the feature is
removed, so the suite cannot pass by doing nothing.
"""

import importlib.util
import json
import os

import pytest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HOOK_PATH = os.path.join(PROJECT_DIR, "hooks", "weixin_tool_notify.py")
MAKEFILE_PATH = os.path.join(PROJECT_DIR, "Makefile")


def _load_hook():
    """Import the hook module without running main()."""
    spec = importlib.util.spec_from_file_location("weixin_tool_notify_hook", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="hook")
def hook_fixture():
    return _load_hook()


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    """Remove inherited identity and WeChat variables for deterministic tests."""
    for name in (
        "TOPSAILAI_SESSION_ID",
        "TOPSAILAI_AGENT_NAME",
        "TOPSAILAI_WEIXIN_ALLOWED_USERS",
        "TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT",
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
        "TOPSAILAI_WEIXIN_TIMEOUT_MS",
    ):
        monkeypatch.delenv(name, raising=False)


def _task_pool(action, **extra):
    values = {"action": action}
    values.update(extra)
    return {"tool_name": "ai_team_tool-operate_task_pool", "argument_values": values}


def _ac(argv):
    return {"tool_name": "ac_tool-execute_ac_command", "argument_values": {"argv": argv}}


def test_task_pool_submit_notifies_after(hook):
    payload = _task_pool(
        "submit",
        requests=[{"member_id": "wx-dev", "task": "do the thing"}],
    )
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert text
    assert "submit 1 task to wx-dev" in text
    assert "do the thing" not in text


def test_task_pool_wait_notifies_before_only(hook):
    before = hook.build_notice(_task_pool("wait"))
    after = _task_pool("wait")
    after["duration_sec"] = 1.0
    assert before
    assert hook.build_notice(after) == ""


def test_task_pool_query_actions_stay_silent(hook):
    for action in ("status", "detail", "list_members"):
        payload = _task_pool(action)
        payload["duration_sec"] = 0.1
        assert hook.build_notice(payload) == ""
        assert hook.build_notice(_task_pool(action)) == ""


def test_task_pool_btw_and_cancel_notify_after(hook):
    btw = _task_pool("btw", task_id="task-7")
    btw["duration_sec"] = 0.1
    cancel = _task_pool("cancel", task_ids=["task-7", "task-8"])
    cancel["duration_sec"] = 0.1
    assert "btw task task-7" in hook.build_notice(btw)
    assert "cancel task task-7, task-8" in hook.build_notice(cancel)


def test_ac_mutating_commands_notify_after(hook):
    for argv, expected in (
        (["stop", "ac.topsail", "res_abc"], "ac stop ac.topsail res_abc"),
        (["btw", "ac.topsail", "res_abc", "hello world"], "ac btw ac.topsail res_abc"),
        (["send", "ac.topsail", "res_abc", "hello world"], "ac send ac.topsail res_abc"),
    ):
        payload = _ac(argv)
        payload["duration_sec"] = 0.1
        text = hook.build_notice(payload)
        assert expected in text
        assert "hello world" not in text


def test_ac_start_names_the_launch_not_the_placeholder(hook):
    """The start notice names folder and task, never the placeholder or the ID.

    The second positional of start is a compatibility resource identifier the
    CLI ignores, so printing it made the notice read like the command was
    ignored and hid every parameter that identifies the launch. The launch
    profile ID is an opaque Cluster resource ID, so it names nothing to the
    operator and is never printed either.
    """
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "res_5e008617bdff66ddb4a97da1741921de",
        "--profile-revision", "topsailai-launch-v1",
        "--folder", "/opt/git/ai/lindongsen/work/workspace",
        "--task", "optimize the tool call notice",
        "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert "ac start ac.topsail" in text
    assert "ignored" not in text
    assert ".../work/workspace" in text
    assert "res_5e008617bdff66ddb4a97da1741921de" not in text
    assert "profile" not in text
    assert "task: optimize the tool call notice" in text
    assert "topsailai-launch-v1" not in text


def test_ac_start_names_a_readable_profile(hook):
    """A profile value that is not a Cluster resource ID is still named."""
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "topsailai-default",
        "--folder", "/a/b", "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert "profile topsailai-default" in text


def test_ac_start_task_from_stdin_is_named(hook):
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "res_x", "--folder", "/a/b", "--task", "-", "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert "task from stdin" in text


def test_ac_start_task_summary_is_bounded_and_one_line(hook):
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "res_x", "--folder", "/a/b",
        "--task", "line one\nline two " + "x" * 200, "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    task_line = [line for line in text.splitlines() if "task:" in line][0]
    summary = task_line.split("task:", 1)[1].strip()
    assert len(summary) <= hook.TASK_SUMMARY_CHARS
    assert summary.endswith(hook.TASK_SUMMARY_ELLIPSIS)
    assert "line one line two" in summary


def test_ac_start_without_task_omits_the_task_line(hook):
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "res_x", "--folder", "/a/b", "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert "task" not in text


def test_ac_read_only_commands_stay_silent(hook):
    for argv in (
        ["--json", "list"],
        ["--json", "messages", "ac.topsail", "wa-00c5596a9212", "-c", "3000"],
        ["logs", "ac.topsail", "res_abc"],
        ["info", "ac.topsail", "res_abc"],
        ["show", "ac.topsail", "res_abc"],
        ["profile", "list"],
        ["help", "exec"],
    ):
        payload = _ac(argv)
        payload["duration_sec"] = 0.1
        assert hook.build_notice(payload) == ""


def test_ac_command_skips_global_option_values(hook):
    payload = _ac(["--json", "start", "ac.topsail", "res_abc"])
    payload["duration_sec"] = 0.1
    assert "ac start ac.topsail" in hook.build_notice(payload)


def test_ac_argv_accepts_json_string(hook):
    payload = {
        "tool_name": "ac_tool-execute_ac_command",
        "argument_values": {"argv": json.dumps(["btw", "ac.topsail", "res_abc", "hi"])},
        "duration_sec": 0.1,
    }
    assert "ac btw ac.topsail res_abc" in hook.build_notice(payload)


def test_ac_before_phase_stays_silent(hook):
    assert hook.build_notice(_ac(["start", "ac.topsail", "res_abc"])) == ""


def test_error_phase_does_not_notify(hook):
    payload = _task_pool("submit", requests=[{"member_id": "wx-dev", "task": "x"}])
    payload["error_category"] = "ValueError"
    assert hook.build_notice(payload) == ""


def test_unknown_tool_stays_silent(hook):
    payload = {"tool_name": "file_tool-read_file", "argument_values": {"file_path": "/x"}}
    payload["duration_sec"] = 0.1
    assert hook.build_notice(payload) == ""


def test_notice_text_is_english_and_labelled(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "TopsailAI")
    payload = _task_pool("wait")
    text = hook.build_notice(payload)
    assert text.startswith(hook.WAIT_EMOJI)
    assert "[TopsailAI]" in text
    assert hook.NOTICE_TAG in text
    assert hook.WAIT_SENTENCE in text


def test_identity_reads_manager_role_from_session_meta(hook, monkeypatch, tmp_path):
    meta_dir = tmp_path / ".topsailai" / "workspace" / "task"
    meta_dir.mkdir(parents=True)
    (meta_dir / f"wa-test.{os.getpid()}.session.meta").write_text(
        json.dumps({"agent_role": "manager", "agent_name": "TopsailAI"})
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    assert hook.resolve_identity_label() == "manager"


def test_identity_reads_member_role_from_session_meta(hook, monkeypatch, tmp_path):
    meta_dir = tmp_path / ".topsailai" / "workspace" / "task"
    meta_dir.mkdir(parents=True)
    (meta_dir / f"wa-test.{os.getpid()}.session.meta").write_text(
        json.dumps({"agent_role": "worker", "agent_name": "AIMember.wx-ops"})
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    assert hook.resolve_identity_label() == "member:wx-ops"


def test_identity_falls_back_to_unknown(hook):
    assert hook.resolve_identity_label() == hook.UNKNOWN_LABEL


def test_recipient_is_first_allowed_user(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a,user-b")
    assert hook.resolve_recipient() == "user-a"


def test_recipient_override_wins(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_NOTIFY_RECIPIENT", "user-z")
    assert hook.resolve_recipient() == "user-z"


def test_recipient_is_empty_without_configuration(hook):
    assert hook.resolve_recipient() == ""


def test_timeout_is_capped_for_the_hook_deadline(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "15000")
    assert hook.resolve_timeout_s() == hook.MAX_TIMEOUT_MS / 1000.0


def test_main_sends_one_send_request(hook, monkeypatch):
    sent = {}

    def fake_call(payload, socket_path, timeout_s):
        sent.update(payload)
        return {"ok": True}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    result = hook.main(**_task_pool("wait"))
    assert result["sent"] is True
    assert sent["action"] == "send"
    assert sent["to"] == "user-a"
    assert hook.WAIT_SENTENCE in sent["text"]


def test_main_skips_without_recipient(hook, monkeypatch, capsys):
    monkeypatch.setattr(hook, "call_bridge", lambda *a, **k: {"ok": True})
    result = hook.main(**_task_pool("wait"))
    assert result["sent"] is False
    assert "no recipient configured" in capsys.readouterr().err


def test_main_survives_missing_socket(hook, monkeypatch, capsys):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/does-not-exist.sock")
    result = hook.main(**_task_pool("wait"))
    assert result["sent"] is False
    assert "does not exist" in capsys.readouterr().err


def test_main_survives_bridge_refusal(hook, monkeypatch, capsys):
    monkeypatch.setattr(
        hook, "call_bridge", lambda *a, **k: {"ok": False, "error": "no context token"}
    )
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")
    result = hook.main(**_task_pool("wait"))
    assert result["sent"] is False
    assert "not sent" in capsys.readouterr().err


def test_main_never_raises_on_bad_payload(hook):
    assert hook.main(tool_name=None, argument_values="not-a-dict")["sent"] is False


def test_control_feature_is_wired_into_the_package_allowlist():
    """Control test: fails when the hook is removed from the package allowlist.

    Without this check the suite would still pass if the hook file were deleted
    or dropped from PAYLOAD_HOOKS, because every other test imports the file
    directly. The package target refuses to build when a hooks/*.py file is not
    listed, so the allowlist is the single place that proves the feature ships.
    """
    assert os.path.isfile(HOOK_PATH)
    with open(MAKEFILE_PATH, "r", encoding="utf-8") as handle:
        makefile = handle.read()
    assert "hooks/weixin_tool_notify.py" in makefile


def test_control_wait_notifies_before_and_not_after(hook):
    """Control test: fails when the before-phase wait rule is removed."""
    before = hook.build_notice(_task_pool("wait"))
    after = _task_pool("wait")
    after["duration_sec"] = 1.0
    assert before != ""
    assert hook.build_notice(after) == ""


def test_control_start_notice_reports_the_launch_parameters(hook, monkeypatch):
    """Control test: fails when the start summary reverts to the argv prefix.

    The old summary printed the first three argv tokens, so the placeholder
    "ignored" was the only thing the operator saw and every parameter that
    identifies the launch was dropped. Restoring that behaviour must fail here.
    """
    payload = _ac([
        "start", "ac.topsail", "ignored",
        "--profile", "res_x", "--folder", "/opt/git/ai/lindongsen/work/workspace",
        "--task", "optimize the tool call notice", "--yes",
    ])
    payload["duration_sec"] = 0.1
    text = hook.build_notice(payload)
    assert "ignored" not in text
    assert ".../work/workspace" in text
    assert "task: optimize the tool call notice" in text

    def old_summary(command, argv):
        positionals = hook._ac_positionals(argv, command)
        parts = [command] + positionals[:2]
        return " ".join(parts)

    monkeypatch.setattr(hook, "_ac_summary", old_summary)
    reverted = hook.build_notice(payload)
    assert "ignored" in reverted
    assert ".../work/workspace" not in reverted
