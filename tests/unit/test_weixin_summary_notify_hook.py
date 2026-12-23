"""
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-23
Purpose: Unit tests for the context-summary WeChat notification hook.

TopsailAI reports context-summary checkpoints as Hook Point payloads that carry
metadata only (point_name, outcome, operation_id and, on errors, error_category,
failed_stage and partial_apply_possible). The hook turns them into short English
WeChat lines for the two layers user2agent and agent2llm, and these tests pin the
rules that make that safe: the layer and phase are named, a foreign or malformed
payload stays silent, an apply error carries the extra classification, the
recipient comes from the configured operator, the bridge timeout is capped for
the five second Hook Point deadline, and no bridge failure ever escapes.

A control test fails when the hook is dropped from the package allowlist, so the
suite cannot pass by doing nothing.
"""

import importlib.util
import json
import os

import pytest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HOOK_PATH = os.path.join(PROJECT_DIR, "hooks", "weixin_summary_notify.py")
MAKEFILE_PATH = os.path.join(PROJECT_DIR, "Makefile")
ENV_PATH = os.path.join(PROJECT_DIR, "config", "weixin.env")


def _load_hook():
    """Import the hook module without running main()."""
    spec = importlib.util.spec_from_file_location(
        "weixin_summary_notify_hook", HOOK_PATH
    )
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


def _before(layer, operation_id="op-summary-1"):
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "point_name": f"hook__context__before__summary_generate_{layer}",
        "outcome": "before",
    }


def _after_apply(layer, operation_id="op-summary-1"):
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "point_name": f"hook__context__after__summary_apply_{layer}",
        "outcome": "success",
    }


def _error_generate(layer, operation_id="op-summary-1"):
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "point_name": f"hook__context__error__summary_generate_{layer}",
        "outcome": "error",
        "error_category": "timeout",
        "failed_stage": "generation_request",
    }


def _error_apply(layer, operation_id="op-summary-1"):
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "point_name": f"hook__context__error__summary_apply_{layer}",
        "outcome": "error",
        "error_category": "persistence",
        "failed_stage": "session_write",
        "partial_apply_possible": True,
    }


def _context(payload):
    """Build the hook_context shape TopsailAI hands to a summary Module."""
    return {
        "event_name": payload["point_name"],
        "event_version": payload["schema_version"],
        "operation_id": payload["operation_id"],
        "payload": payload,
    }


def test_before_generate_notifies_start_for_both_layers(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    for layer in ("user2agent", "agent2llm"):
        text = hook.build_notice(_before(layer))
        assert text.startswith(hook.START_EMOJI)
        assert f"[wx-dev]" in text
        assert hook.SUMMARY_TAG in text
        assert f"{layer}: generate started" in text
        assert "outcome=before" in text
        assert "op=op-summary-1" in text


def test_after_apply_notifies_completion(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    text = hook.build_notice(_after_apply("user2agent"))
    assert text.startswith(hook.DONE_EMOJI)
    assert "user2agent: apply succeeded" in text
    assert "outcome=success" in text


def test_error_generate_notifies_with_classification(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    text = hook.build_notice(_error_generate("agent2llm"))
    assert text.startswith(hook.FAILED_EMOJI)
    assert "agent2llm: generate failed" in text
    assert "outcome=error" in text
    assert "category=timeout" in text
    assert "stage=generation_request" in text
    assert "partial_apply_possible" not in text


def test_error_apply_reports_partial_apply_possible(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    text = hook.build_notice(_error_apply("user2agent"))
    assert text.startswith(hook.FAILED_EMOJI)
    assert "user2agent: apply failed" in text
    assert "category=persistence" in text
    assert "stage=session_write" in text
    assert "partial_apply_possible=true" in text


def test_error_apply_with_false_partial_flag_is_explicit(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    payload = _error_apply("agent2llm")
    payload["partial_apply_possible"] = False
    text = hook.build_notice(payload)
    assert "partial_apply_possible=false" in text


def test_foreign_point_name_stays_silent(hook):
    payload = {
        "schema_version": 1,
        "operation_id": "op-1",
        "point_name": "hook__aibase__after__tool_execute",
        "outcome": "success",
    }
    assert hook.build_notice(payload) == ""


def test_unknown_layer_or_action_stays_silent(hook):
    for point_name in (
        "hook__context__before__summary_generate_someone",
        "hook__context__before__summary_unknown_user2agent",
        "hook__context__after__summary_generate_user2agent",
        "hook__other__before__summary_generate_user2agent",
    ):
        payload = {
            "schema_version": 1,
            "operation_id": "op-1",
            "point_name": point_name,
            "outcome": "before",
        }
        assert hook.build_notice(payload) == ""


def test_outcome_that_disagrees_with_phase_stays_silent(hook):
    payload = _before("user2agent")
    payload["outcome"] = "success"
    assert hook.build_notice(payload) == ""


def test_missing_payload_stays_silent(hook):
    assert hook.build_notice({}) == ""
    assert hook.build_notice({"point_name": None}) == ""


def test_hook_context_payload_is_unwrapped(hook, monkeypatch):
    """The summary points pass hook_context, not payload keyword arguments."""
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    context = _context(_before("agent2llm"))
    payload = hook._payload(context)
    assert payload["point_name"] == "hook__context__before__summary_generate_agent2llm"
    assert hook.build_notice(payload).endswith("(outcome=before, op=op-summary-1)")


def test_hook_context_works_when_it_is_a_frozen_mapping(hook, monkeypatch):
    """TopsailAI may hand a Mapping that is not an exact dict."""

    class Frozen(dict):
        pass

    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    context = Frozen(_context(_after_apply("user2agent")))
    result = hook.main(hook_context=context)
    assert "reason" in result


def test_point_name_falls_back_to_event_name(hook, monkeypatch):
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    context = _context(_before("user2agent"))
    del context["payload"]["point_name"]
    payload = hook._payload(context)
    assert payload["point_name"] == "hook__context__before__summary_generate_user2agent"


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
        json.dumps({"agent_role": "worker", "agent_name": "AIMember.wx-dev"})
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOPSAILAI_SESSION_ID", "wa-test")
    assert hook.resolve_identity_label() == "member:wx-dev"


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


def test_timeout_default_is_capped(hook):
    assert hook.resolve_timeout_s() == hook.MAX_TIMEOUT_MS / 1000.0


def test_main_sends_one_send_request(hook, monkeypatch):
    sent = {}

    def fake_call(payload, socket_path, timeout_s):
        sent.update(payload)
        sent["_timeout"] = timeout_s
        return {"ok": True}

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")

    result = hook.main(hook_context=_context(_before("user2agent")))
    assert result["sent"] is True
    assert sent["action"] == "send"
    assert sent["to"] == "user-a"
    assert "user2agent: generate started" in sent["text"]
    assert sent["_timeout"] == hook.MAX_TIMEOUT_MS / 1000.0


def test_main_skips_without_recipient(hook, monkeypatch, capsys):
    monkeypatch.setattr(hook, "call_bridge", lambda *a, **k: {"ok": True})
    result = hook.main(hook_context=_context(_before("user2agent")))
    assert result["sent"] is False
    assert "no recipient configured" in capsys.readouterr().err


def test_main_survives_missing_socket(hook, monkeypatch, capsys):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/does-not-exist-summary.sock"
    )
    result = hook.main(hook_context=_context(_before("user2agent")))
    assert result["sent"] is False
    assert "does not exist" in capsys.readouterr().err


def test_main_survives_a_hanging_bridge(hook, monkeypatch, capsys):
    """A timeout exception is logged and swallowed, never raised to the summary."""
    import socket as socket_module

    def fake_call(payload, socket_path, timeout_s):
        raise socket_module.timeout("timed out")

    monkeypatch.setattr(hook, "call_bridge", fake_call)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")

    result = hook.main(hook_context=_context(_before("user2agent")))
    assert result["sent"] is False
    assert "bridge call failed" in capsys.readouterr().err


def test_main_survives_bridge_refusal(hook, monkeypatch, capsys):
    monkeypatch.setattr(
        hook, "call_bridge", lambda *a, **k: {"ok": False, "error": "no context token"}
    )
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", "user-a")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_BRIDGE_SOCKET", "/tmp/bridge.sock")
    result = hook.main(hook_context=_context(_after_apply("user2agent")))
    assert result["sent"] is False
    assert "not sent" in capsys.readouterr().err


def test_main_never_raises_on_bad_context(hook):
    assert hook.main(hook_context=None)["sent"] is False
    assert hook.main(hook_context="not-a-dict")["sent"] is False
    assert hook.main(hook_context={"payload": "not-a-dict"})["sent"] is False


def test_message_carries_no_summary_body(hook, monkeypatch):
    """The payload has no summary text, and nothing large is invented."""
    monkeypatch.setenv("TOPSAILAI_AGENT_NAME", "wx-dev")
    payload = _after_apply("user2agent")
    payload["summary_text"] = "a summary body that must never be forwarded"
    text = hook.build_notice(payload)
    assert "summary body" not in text
    assert len(text) < 200


def test_control_feature_is_wired_into_the_package_allowlist():
    """Control test: fails when the hook is removed from the package allowlist."""
    assert os.path.isfile(HOOK_PATH)
    with open(MAKEFILE_PATH, "r", encoding="utf-8") as handle:
        makefile = handle.read()
    assert "hooks/weixin_summary_notify.py" in makefile


def test_control_env_template_binds_the_eight_summary_points():
    """Control test: fails when the summary points are dropped from weixin.env."""
    with open(ENV_PATH, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    for layer in ("user2agent", "agent2llm"):
        for point in (
            f"hook__context__before__summary_generate_{layer}",
            f"hook__context__after__summary_apply_{layer}",
            f"hook__context__error__summary_generate_{layer}",
            f"hook__context__error__summary_apply_{layer}",
        ):
            assert f'\\"{point}\\":{{\\"modules\\":[\\"${{_weixin_project_dir}}/hooks/weixin_summary_notify.py\\"]}}' in env_file
    # The hook helper variable must stay a single quoted assignment, and the
    # inherited value must not shadow it in a fresh shell.
    assert 'TOPSAILAI_HOOK_POINTS="${TOPSAILAI_HOOK_POINTS:-${_weixin_hook_points}}"' in env_file
