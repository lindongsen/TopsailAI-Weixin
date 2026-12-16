'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for the destructive-command confirmation store and resolver.

A destructive command in a chat channel is one typo away from killing a live
session, so these tests assert on every rejection path: wrong sender, wrong
action, wrong target, expiry, replay, and an ambiguous session name.
'''

import pytest

import confirmations
import destructive_commands
from command_errors import CommandError
from confirmations import ConfirmationError, ConfirmationStore, ConfirmationTarget

SENDER = "human-user@im.wechat"
OTHER = "stranger@im.wechat"
NOW = 1_700_000_000_000


def _target(name: str = "sess-1") -> ConfirmationTarget:
    """Build one resolved target for the tests.

    Args:
        name (str): The cluster session id.

    Returns:
        ConfirmationTarget: A fully resolved target.
    """
    return ConfirmationTarget(
        endpoint_id="ep-1",
        resource_id=name,
        generation="gen-7",
        display_name="worker",
    )


def _row(**overrides) -> dict:
    """Build one `list --json` row.

    Args:
        **overrides: Fields to replace.

    Returns:
        dict: A listing row with the measured field names.
    """
    row = {
        "endpoint_id": "ep-1",
        "cluster_session_id": "sess-1",
        "provider_session_id": "provider-1",
        "provider_display_name": "worker",
        "provider_generation": "gen-7",
        "state": "waiting_input",
    }
    row.update(overrides)
    return row


def test_mint_returns_a_code_of_the_documented_shape():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    assert len(pending.code) == confirmations.CODE_LENGTH
    assert all(character in confirmations.CODE_ALPHABET for character in pending.code)


def test_mint_binds_the_sender_action_and_target():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    assert pending.sender == SENDER
    assert pending.action == "stop"
    assert pending.target.resource_id == "sess-1"
    assert pending.target.generation == "gen-7"


def test_consume_returns_the_pending_confirmation():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    honoured = store.consume(SENDER, pending.code, NOW + 1)
    assert honoured.code == pending.code


def test_consume_without_a_pending_code_is_rejected():
    store = ConfirmationStore()
    with pytest.raises(ConfirmationError):
        store.consume(SENDER, "abcdef", NOW)


def test_wrong_sender_is_rejected_and_does_not_consume():
    """A stranger must not be able to cancel the operator's pending action."""
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    with pytest.raises(ConfirmationError):
        store.consume(OTHER, pending.code, NOW + 1)
    assert len(store) == 1
    assert store.consume(SENDER, pending.code, NOW + 2).code == pending.code


def test_wrong_code_is_rejected_and_consumes():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    wrong = "z" * confirmations.CODE_LENGTH
    assert wrong != pending.code
    with pytest.raises(ConfirmationError):
        store.consume(SENDER, wrong, NOW + 1)
    # The attempt consumed the code, so a replay cannot re-run the action.
    assert len(store) == 0


def test_expired_code_is_rejected():
    store = ConfirmationStore(ttl_ms=1000)
    pending = store.mint(SENDER, "stop", _target(), NOW)
    with pytest.raises(ConfirmationError) as error:
        store.consume(SENDER, pending.code, NOW + 1001)
    assert "expired" in str(error.value).lower()


def test_code_cannot_be_replayed():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    store.consume(SENDER, pending.code, NOW + 1)
    with pytest.raises(ConfirmationError):
        store.consume(SENDER, pending.code, NOW + 2)


def test_second_request_replaces_the_first():
    """Only one code is live per conversation, so a second request wins."""
    store = ConfirmationStore()
    first = store.mint(SENDER, "stop", _target("sess-1"), NOW)
    second = store.mint(SENDER, "stop", _target("sess-2"), NOW + 1)

    assert len(store) == 1
    pending = store.peek(SENDER)
    assert pending.code == second.code
    assert pending.code != first.code
    assert pending.target.resource_id == "sess-2"
    assert store.consume(SENDER, second.code, NOW + 2).target.resource_id == "sess-2"


def test_code_is_case_insensitive():
    store = ConfirmationStore()
    pending = store.mint(SENDER, "stop", _target(), NOW)
    honoured = store.consume(SENDER, pending.code.upper(), NOW + 1)
    assert honoured.code == pending.code


def test_resolve_matches_the_provider_session_id():
    target = destructive_commands.resolve_session([_row()], "provider-1")
    assert target.resource_id == "sess-1"
    assert target.generation == "gen-7"
    assert target.endpoint_id == "ep-1"


def test_resolve_matches_the_cluster_session_id():
    target = destructive_commands.resolve_session([_row()], "sess-1")
    assert target.resource_id == "sess-1"


def test_resolve_matches_the_display_name():
    target = destructive_commands.resolve_session([_row()], "worker")
    assert target.resource_id == "sess-1"


def test_resolve_rejects_an_unknown_token():
    with pytest.raises(CommandError) as error:
        destructive_commands.resolve_session([_row()], "absent")
    assert "no session matches" in str(error.value)


def test_resolve_rejects_an_ambiguous_token():
    rows = [_row(), _row(cluster_session_id="sess-2")]
    with pytest.raises(CommandError) as error:
        destructive_commands.resolve_session(rows, "worker")
    assert "matches 2 sessions" in str(error.value)


def test_resolve_rejects_a_missing_generation():
    rows = [_row(provider_generation="")]
    with pytest.raises(CommandError) as error:
        destructive_commands.resolve_session(rows, "sess-1")
    assert "generation" in str(error.value)


def test_resolve_rejects_a_missing_resource_id():
    rows = [_row(cluster_session_id="")]
    with pytest.raises(CommandError) as error:
        destructive_commands.resolve_session(rows, "provider-1")
    assert "cluster session id" in str(error.value)


def test_resolve_rejects_a_malformed_listing():
    with pytest.raises(CommandError):
        destructive_commands.resolve_session({"items": []}, "sess-1")


def test_receipt_verdict_accepts_an_applied_receipt():
    ok, reason = destructive_commands.receipt_verdict(
        {"status": "applied", "effect_certainty": "applied"}
    )
    assert ok is True
    assert reason == "applied"


def test_receipt_verdict_rejects_a_rejected_receipt():
    """Measured: a rejected stop still exits 0, so the receipt decides."""
    ok, reason = destructive_commands.receipt_verdict(
        {
            "status": "rejected",
            "error_code": "target_not_found",
            "effect_certainty": "not_applied",
        }
    )
    assert ok is False
    assert "target_not_found" in reason


def test_receipt_verdict_reads_pascal_case_fields():
    ok, _ = destructive_commands.receipt_verdict(
        {"Status": "applied", "EffectCertainty": "applied"}
    )
    assert ok is True


def test_receipt_verdict_rejects_an_uncertain_effect():
    ok, reason = destructive_commands.receipt_verdict(
        {"status": "applied", "effect_certainty": "unknown"}
    )
    assert ok is False
    assert "unknown" in reason


def test_receipt_verdict_rejects_a_missing_status():
    ok, reason = destructive_commands.receipt_verdict({"command_id": "cmd_1"})
    assert ok is False
    assert "no status" in reason


def test_receipt_verdict_rejects_a_non_object():
    ok, _ = destructive_commands.receipt_verdict(["applied"])
    assert ok is False


def test_confirmation_text_states_that_nothing_ran():
    text = destructive_commands.render_confirmation("stop", _target(), "abc123", 120.0)
    assert "Nothing has run yet" in text
    assert "abc123" in text
    assert "sess-1" in text
    assert "gen-7" in text


def test_receipt_text_reports_failure_clearly():
    text = destructive_commands.render_receipt(
        "stop", {"status": "rejected"}, False, "receipt status is rejected"
    )
    assert "NOT done" in text
    assert "rejected" in text
