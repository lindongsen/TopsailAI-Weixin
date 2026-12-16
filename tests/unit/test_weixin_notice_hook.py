'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the before-input notice hook.

The hook runs immediately before the agent reads one complete message, so the
tests pin the two behaviours that keep it safe: it must not send when no WeChat
conversation is waiting, and it must never fail the agent turn when the bridge is
unreachable. They also pin the blank-prompt fallback, because every real call
site passes no tips.
'''

import importlib.util
import os

import pytest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HOOK_PATH = os.path.join(PROJECT_DIR, "hooks", "weixin_notice.py")


def _load_hook():
    """Import the hook script as a module without running main()."""
    spec = importlib.util.spec_from_file_location("weixin_notice_hook", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="hook")
def hook_fixture():
    return _load_hook()


@pytest.fixture(autouse=True)
def isolate_session_env(monkeypatch):
    """Remove the inherited session id so identity resolution is deterministic.

    pytest runs inside an agent process, so TOPSAILAI_SESSION_ID is present and
    would make the label depend on the machine that runs the suite. Tests that
    exercise identity set the value explicitly.
    """
    monkeypatch.delenv("TOPSAILAI_SESSION_ID", raising=False)


def test_resolve_notice_text_keeps_real_prompt(hook):
    assert hook.resolve_notice_text(">>> Your Turn: (pid=1) ", "manager") == (
        f"{hook.ACTION_EMOJI} [manager] {hook.ACTION_TAG} >>> Your Turn: (pid=1)"
    )


def test_notice_prefix_asks_for_input_not_status(hook):
    assert hook.ACTION_PREFIX == f"{hook.ACTION_EMOJI} {hook.ACTION_TAG} "
    assert "[Status]" not in hook.ACTION_PREFIX
    assert hook.FALLBACK_TEXT.startswith(f"{hook.ACTION_EMOJI} [")


def test_notice_text_carries_the_identity_label(hook):
    assert hook.resolve_notice_text("", "manager") == (
        f"{hook.ACTION_EMOJI} [manager] {hook.ACTION_TAG} {hook.FALLBACK_SENTENCE}"
    )
    assert hook.resolve_notice_text("", "member:wx-ops") == (
        f"{hook.ACTION_EMOJI} [member:wx-ops] {hook.ACTION_TAG} "
        f"{hook.FALLBACK_SENTENCE}"
    )


def test_notice_text_defaults_to_unknown_label(hook):
    assert hook.resolve_notice_text("") == hook.FALLBACK_TEXT
    assert hook.UNKNOWN_LABEL in hook.FALLBACK_TEXT


def test_resolve_notice_text_falls_back_on_empty(hook):
    assert hook.resolve_notice_text("") == hook.FALLBACK_TEXT


def test_resolve_notice_text_falls_back_on_whitespace(hook):
    assert hook.resolve_notice_text("   \n\t ") == hook.FALLBACK_TEXT


def test_resolve_notice_text_falls_back_on_none(hook):
    assert hook.resolve_notice_text(None) == hook.FALLBACK_TEXT


def test_clamp_text_keeps_short_text(hook):
    assert hook.clamp_text("short") == "short"


def test_clamp_text_truncates_long_text(hook):
    result = hook.clamp_text("x" * (hook.MAX_TEXT_CHARS + 100))
    assert len(result) == hook.MAX_TEXT_CHARS
    assert result.endswith(hook.TRUNCATION_MARKER)


def test_identity_label_is_unknown_without_session_id(hook, monkeypatch):
    monkeypatch.delenv("TOPSAILAI_SESSION_ID", raising=False)
    assert hook.resolve_identity_label() == hook.UNKNOWN_LABEL


def test_identity_label_is_unknown_when_meta_is_missing(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-does-not-exist")
    assert hook.resolve_identity_label() == hook.UNKNOWN_LABEL


def test_identity_label_reads_manager_role(hook, monkeypatch, tmp_path):
    (tmp_path / "wa-test.4242.session.meta").write_text(
        '{"agent_role": "manager", "agent_name": "TopsailAI"}'
    )
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    monkeypatch.setattr(hook, "find_agent_pid", lambda start_pid, max_hops=12: 4242)
    monkeypatch.setattr(hook, "session_meta_dir", lambda: str(tmp_path))

    assert hook.resolve_identity_label() == "manager"


def test_identity_label_reads_member_role(hook, monkeypatch, tmp_path):
    (tmp_path / "wa-test.4242.session.meta").write_text(
        '{"agent_role": "worker", "agent_name": "AIMember.wx-ops"}'
    )
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    monkeypatch.setattr(hook, "find_agent_pid", lambda start_pid, max_hops=12: 4242)
    monkeypatch.setattr(hook, "session_meta_dir", lambda: str(tmp_path))

    assert hook.resolve_identity_label() == "member:wx-ops"


def test_identity_label_is_unknown_for_unexpected_role(hook, monkeypatch, tmp_path):
    (tmp_path / "wa-test.4242.session.meta").write_text(
        '{"agent_role": "observer", "agent_name": "someone"}'
    )
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    monkeypatch.setattr(hook, "find_agent_pid", lambda start_pid, max_hops=12: 4242)
    monkeypatch.setattr(hook, "session_meta_dir", lambda: str(tmp_path))

    assert hook.resolve_identity_label() == hook.UNKNOWN_LABEL


def test_identity_label_is_unknown_when_no_agent_ancestor(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    monkeypatch.setattr(hook, "find_agent_pid", lambda start_pid, max_hops=12: 0)
    assert hook.resolve_identity_label() == hook.UNKNOWN_LABEL


def test_find_agent_pid_skips_the_shell_parent(hook, monkeypatch):
    """The hook's direct parent is a shell, so the walk must skip it."""
    parents = {100: 200, 200: 300, 300: 1}
    names = {100: "python3", 200: "sh", 300: "python3"}
    monkeypatch.setattr(hook, "read_ppid", lambda pid: parents.get(pid, 0))
    monkeypatch.setattr(hook, "read_comm", lambda pid: names.get(pid, ""))

    assert hook.find_agent_pid(100) == 300


def test_find_agent_pid_returns_zero_when_nothing_matches(hook, monkeypatch):
    parents = {100: 200, 200: 1}
    names = {100: "python3", 200: "systemd"}
    monkeypatch.setattr(hook, "read_ppid", lambda pid: parents.get(pid, 0))
    monkeypatch.setattr(hook, "read_comm", lambda pid: names.get(pid, ""))

    assert hook.find_agent_pid(100) == 0


def test_main_labels_the_notice_with_the_resolved_identity(hook, monkeypatch):
    sent = {}

    def fake_call(payload, socket_path, timeout_s):
        sent.update(payload)
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setattr(hook, "resolve_identity_label", lambda: "member:wx-dev")
    monkeypatch.delenv("TOPSAILAI_INPUT_TIPS", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert sent["text"] == (
        f"{hook.ACTION_EMOJI} [member:wx-dev] {hook.ACTION_TAG} "
        f"{hook.FALLBACK_SENTENCE}"
    )


def test_resolve_socket_path_uses_state_dir(hook, monkeypatch):
    monkeypatch.delenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/weixin-state")
    assert hook.resolve_socket_path() == "/tmp/weixin-state/bridge.sock"


def test_resolve_socket_path_prefers_explicit(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/custom.sock")
    assert hook.resolve_socket_path() == "/tmp/custom.sock"


def test_resolve_timeout_falls_back_on_garbage(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "not-a-number")
    assert hook.resolve_timeout_s() == hook.DEFAULT_TIMEOUT_MS / 1000.0


def test_resolve_timeout_falls_back_on_zero(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "0")
    assert hook.resolve_timeout_s() == hook.DEFAULT_TIMEOUT_MS / 1000.0


def test_resolve_timeout_reads_milliseconds(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "2500")
    assert hook.resolve_timeout_s() == 2.5


def test_main_sends_fallback_when_tips_blank(hook, monkeypatch, capsys):
    sent = {}

    def fake_call(payload, socket_path, timeout_s):
        sent.update(payload)
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.delenv("TOPSAILAI_INPUT_TIPS", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert sent["action"] == "notify_pending"
    assert sent["text"] == hook.FALLBACK_TEXT
    assert "sent to user-a" in capsys.readouterr().err


def test_main_forwards_real_prompt(hook, monkeypatch):
    sent = {}

    def fake_call(payload, socket_path, timeout_s):
        sent.update(payload)
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_INPUT_TIPS", ">>> Your Turn: (pid=42) ")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert sent["text"] == (
        f"{hook.ACTION_EMOJI} [{hook.UNKNOWN_LABEL}] {hook.ACTION_TAG} "
        ">>> Your Turn: (pid=42)"
    )


def test_main_reports_skip_without_failing(hook, monkeypatch, capsys):
    def fake_call(payload, socket_path, timeout_s):
        return {"ok": True, "sent": False, "reason": "no pending weixin reply"}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_INPUT_TIPS", "waiting")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert "skipped" in capsys.readouterr().err


def test_main_survives_missing_socket(hook, monkeypatch, capsys):
    monkeypatch.setenv("TOPSAILAI_INPUT_TIPS", "waiting")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/does-not-exist.sock")

    assert hook.main() == 0
    assert "does not exist" in capsys.readouterr().err


def test_main_survives_bridge_error(hook, monkeypatch, capsys):
    def boom(payload, socket_path, timeout_s):
        raise ConnectionResetError("listener restarted")

    monkeypatch.setattr(hook, "call_bridge", boom)
    monkeypatch.setenv("TOPSAILAI_INPUT_TIPS", "waiting")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert "ConnectionResetError" in capsys.readouterr().err


def test_main_survives_rejected_request(hook, monkeypatch, capsys):
    def fake_call(payload, socket_path, timeout_s):
        return {"ok": False, "error": "text is longer than 8000 characters"}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_INPUT_TIPS", "waiting")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert "not sent" in capsys.readouterr().err
