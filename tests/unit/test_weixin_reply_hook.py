'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for the post-final-answer reply hook.

The hook runs after every final answer, so the tests pin the two behaviours that
keep it safe: it must not send when no WeChat conversation is waiting, and it
must never fail the agent turn when the bridge is unreachable.
'''

import importlib.util
import json
import os

import pytest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HOOK_PATH = os.path.join(PROJECT_DIR, "hooks", "weixin_reply.py")


def _load_hook():
    """Import the hook script as a module without running main()."""
    spec = importlib.util.spec_from_file_location("weixin_reply_hook", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="hook")
def hook_fixture():
    return _load_hook()


def test_extract_text_returns_plain_string(hook):
    assert hook.extract_text("hello there") == "hello there"


def test_extract_text_reads_message_object(hook):
    raw = json.dumps({"role": "assistant", "content": "the answer"})
    assert hook.extract_text(raw) == "the answer"


def test_extract_text_reads_content_parts(hook):
    raw = json.dumps({"content": [{"text": "part one"}, {"text": "part two"}]})
    assert hook.extract_text(raw) == "part one\npart two"


def test_extract_text_handles_empty(hook):
    assert hook.extract_text("") == ""
    assert hook.extract_text("   ") == ""


def test_extract_text_keeps_unparsable_brace_text(hook):
    assert hook.extract_text("{not json") == "{not json"


def test_clamp_text_keeps_short_text(hook):
    assert hook.clamp_text("short") == "short"


def test_clamp_text_truncates_long_text(hook):
    result = hook.clamp_text("x" * (hook.MAX_TEXT_CHARS + 100))
    assert len(result) == hook.MAX_TEXT_CHARS
    assert result.endswith(hook.TRUNCATION_MARKER)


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


def test_resolve_timeout_rejects_non_positive(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_TIMEOUT_MS", "0")
    assert hook.resolve_timeout_s() == hook.DEFAULT_TIMEOUT_MS / 1000.0


def test_main_skips_without_answer(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/does-not-exist.sock")
    assert hook.main() == 0


def test_main_survives_missing_bridge(hook, monkeypatch, capsys):
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "hello")
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/definitely-missing-bridge.sock"
    )
    assert hook.main() == 0
    assert "does not exist" in capsys.readouterr().err


def test_main_sends_through_bridge(hook, monkeypatch):
    captured = {}

    def fake_call_bridge(payload, socket_path, timeout_s):
        captured["payload"] = payload
        captured["socket_path"] = socket_path
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call_bridge)
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "the answer")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert captured["payload"]["action"] == "reply_agent"
    assert captured["payload"]["text"] == "the answer"
    assert captured["payload"]["agent_id"]
    assert captured["socket_path"] == "/tmp/bridge.sock"


def test_main_reports_skipped_reply(hook, monkeypatch, capsys):
    monkeypatch.setattr(
        hook,
        "call_bridge",
        lambda payload, socket_path, timeout_s: {
            "ok": True,
            "sent": False,
            "reason": "no pending weixin reply",
        },
    )
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "unrelated")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert "skipped" in capsys.readouterr().err


def test_main_survives_bridge_error(hook, monkeypatch, capsys):
    def boom(payload, socket_path, timeout_s):
        raise ConnectionResetError("listener restarted")

    monkeypatch.setattr(hook, "call_bridge", boom)
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "hello")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert "ConnectionResetError" in capsys.readouterr().err


def test_resolve_agent_id_uses_the_task_id_for_a_member(hook, monkeypatch):
    """A member is identified by its task id, which the hook already receives."""
    monkeypatch.setenv("TOPSAILAI_TASK_ID", "20261211195828-33")
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")

    assert hook.resolve_agent_id() == "wx-dev:20261211195828-33"


def test_resolve_agent_id_falls_back_to_manager_without_a_task_id(hook, monkeypatch):
    """The manager has no task id, so it must still get a stable identity.

    Without this the manager would send an empty agent id and the bridge would
    refuse the answer.
    """
    monkeypatch.delenv("TOPSAILAI_TASK_ID", raising=False)
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "TopsailAI")

    assert hook.resolve_agent_id() == "TopsailAI"


def test_resolve_agent_id_never_returns_empty(hook, monkeypatch):
    """An unreadable environment must still produce a usable identity."""
    monkeypatch.delenv("TOPSAILAI_TASK_ID", raising=False)
    monkeypatch.delenv("TOPSAILAI_AGENT_NAME", raising=False)
    monkeypatch.setattr(hook, "_ancestor_agent_name", lambda: "")

    assert hook.resolve_agent_id() == "manager"


def test_resolve_agent_id_ignores_the_empty_agent_role(hook, monkeypatch):
    """TOPSAILAI_AGENT_ROLE is empty for both roles, so it must not be used.

    Measured on the live manager and a live member: both carry an empty value.
    Keying identity on it would collapse every agent into one sender.
    """
    monkeypatch.delenv("TOPSAILAI_TASK_ID", raising=False)
    monkeypatch.delenv("TOPSAILAI_AGENT_NAME", raising=False)
    monkeypatch.setenv("TOPSAILAI_AGENT_ROLE", "")
    monkeypatch.setattr(hook, "_ancestor_agent_name", lambda: "")

    assert hook.resolve_agent_id() == "manager"


def test_resolve_agent_id_reads_the_name_from_an_ancestor(hook, monkeypatch):
    """The agent name is not forwarded, so it is read from the parent chain."""
    monkeypatch.delenv("TOPSAILAI_TASK_ID", raising=False)
    monkeypatch.delenv("TOPSAILAI_AGENT_NAME", raising=False)
    monkeypatch.setattr(hook, "_ancestor_agent_name", lambda: "wx-ops")

    assert hook.resolve_agent_id() == "wx-ops"


def test_main_sends_the_agent_identity_for_a_member(hook, monkeypatch):
    """The member's identity must reach the bridge, not just the text."""
    captured = {}

    def fake_call_bridge(payload, socket_path, timeout_s):
        captured["payload"] = payload
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call_bridge)
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "member answer")
    monkeypatch.setenv("TOPSAILAI_TASK_ID", "20261211195828-33")
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert captured["payload"]["agent_id"] == "wx-dev:20261211195828-33"


def test_main_sends_the_manager_identity_without_a_task_id(hook, monkeypatch):
    """The manager's answer must carry an identity so it is not refused."""
    captured = {}

    def fake_call_bridge(payload, socket_path, timeout_s):
        captured["payload"] = payload
        return {"ok": True, "sent": True, "to": "user-a"}

    monkeypatch.setattr(hook, "call_bridge", fake_call_bridge)
    monkeypatch.setenv("TOPSAILAI_FINAL_ANSWER", "manager answer")
    monkeypatch.delenv("TOPSAILAI_TASK_ID", raising=False)
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "TopsailAI")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    assert hook.main() == 0
    assert captured["payload"]["agent_id"] == "TopsailAI"
