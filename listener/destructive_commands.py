'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Resolve a destructive command's target and judge its receipt.

`/stop` and `/clean` destroy something, so two questions must be answered before
the operator is told anything: which exact session will be destroyed, and whether
the receipt proves the destruction happened.

Both answers are pure functions over cluster JSON, so they are unit-testable
without a subprocess and without a live cluster.

Two measured facts shape this module:

1. `stop` needs the resource id and the generation together, while the operator
   types a name. The pair is therefore resolved once and frozen into the pending
   confirmation; resolving again at confirm time would let the action drift to a
   different session.
2. `--yes --json stop` on a nonexistent target exits 0 while the receipt reports
   `status: rejected` with `error_code: target_not_found`. The exit code alone
   would report a failed kill as success, so success is read from the receipt.
'''

from command_errors import CommandError, parse_json_document
from confirmations import ConfirmationTarget

# A destructive command is only reported as done when the receipt proves the
# effect landed.
APPLIED_STATUSES = ("applied", "succeeded", "completed")

# Any of these means the receipt does not prove the effect, so the operator must
# not be told the action happened.
UNCERTAIN_EFFECTS = ("not_applied", "unknown", "unconfirmed")


def _row_text(row: dict, key: str) -> str:
    """Read one string field from a listing row.

    Args:
        row (dict): One listing row.
        key (str): The field name.

    Returns:
        str: The value, or an empty string when absent or not a string.
    """
    value = row.get(key)
    return value if isinstance(value, str) else ""


def resolve_session(items, token: str) -> ConfirmationTarget:
    """Resolve an operator's session token to one exact cluster target.

    The token is matched against the provider session id, the cluster session
    id, and the display name, because the operator types whichever one they
    remember. An ambiguous match is refused rather than guessed: killing the
    wrong session is not recoverable from a chat message.

    Args:
        items: The `list --json` document, a list of rows.
        token (str): The operator's session token.

    Returns:
        ConfirmationTarget: The single resolved target.

    Raises:
        CommandError: When the listing is malformed, no row matches, several
            rows match, or the matched row carries no generation.
    """
    if not isinstance(items, list):
        raise CommandError("cluster listing is not a list of sessions")

    wanted = token.strip()
    if not wanted:
        raise CommandError("a session name is required")

    matches = []
    for row in items:
        if not isinstance(row, dict):
            continue
        candidates = (
            _row_text(row, "provider_session_id"),
            _row_text(row, "cluster_session_id"),
            _row_text(row, "provider_display_name"),
        )
        if wanted in [value for value in candidates if value]:
            matches.append(row)

    if not matches:
        raise CommandError(f"no session matches `{wanted}`")
    if len(matches) > 1:
        raise CommandError(
            f"`{wanted}` matches {len(matches)} sessions; use the cluster "
            "session id or a more specific name"
        )

    row = matches[0]
    resource_id = _row_text(row, "cluster_session_id")
    generation = _row_text(row, "provider_generation")
    endpoint_id = _row_text(row, "endpoint_id")
    if not resource_id:
        raise CommandError(
            f"`{wanted}` has no cluster session id, so it cannot be addressed"
        )
    if not generation:
        raise CommandError(
            f"`{wanted}` has no provider generation, so it cannot be addressed"
        )
    if not endpoint_id:
        raise CommandError(f"`{wanted}` has no endpoint, so it cannot be addressed")

    return ConfirmationTarget(
        endpoint_id=endpoint_id,
        resource_id=resource_id,
        generation=generation,
        display_name=_row_text(row, "provider_display_name") or wanted,
    )


def _receipt_field(document: dict, name: str) -> str | None:
    """Read one receipt field in either spelling.

    The receipt carries both PascalCase and snake_case keys, so reading only one
    spelling would silently miss a field on some builds.

    Args:
        document (dict): The parsed receipt.
        name (str): The snake_case field name.

    Returns:
        str | None: The value, or None when absent or not a string.
    """
    pascal = "".join(part.capitalize() for part in name.split("_"))
    for key in (name, pascal):
        value = document.get(key)
        if isinstance(value, str):
            return value
    return None


def receipt_verdict(document) -> tuple[bool, str]:
    """Decide whether a destructive receipt proves the effect landed.

    Args:
        document: The parsed `--yes --json` receipt.

    Returns:
        tuple[bool, str]: Whether the action is proven done, and a reason.
    """
    if not isinstance(document, dict):
        return False, "receipt is not a JSON object"

    status = _receipt_field(document, "status")
    if status is None:
        return False, "receipt reports no status"

    error_code = _receipt_field(document, "error_code")
    error_message = _receipt_field(document, "error_message")
    reason = error_code or error_message or ""

    if status not in APPLIED_STATUSES:
        detail = f"receipt status is {status}"
        if reason:
            detail = f"{detail}: {reason}"
        return False, detail

    certainty = _receipt_field(document, "effect_certainty")
    if certainty is not None and certainty in UNCERTAIN_EFFECTS:
        detail = f"receipt status is {status} but the effect is {certainty}"
        if reason:
            detail = f"{detail}: {reason}"
        return False, detail

    return True, status


def render_confirmation(
    action: str, target: ConfirmationTarget, code: str, ttl_s: float
) -> str:
    """Render the first step of a destructive command.

    Nothing has run at this point, and the text says so, because an operator who
    believes the action already happened will not send the code.

    Args:
        action (str): The command name, such as `stop`.
        target (ConfirmationTarget): The exact resolved target.
        code (str): The minted confirmation code.
        ttl_s (float): Lifetime of the code in seconds.

    Returns:
        str: Plain text suitable for the WeChat text item.
    """
    return "\n".join(
        [
            f"/{action} is waiting for confirmation. Nothing has run yet.",
            f"session: {target.display_name}",
            f"endpoint: {target.endpoint_id}",
            f"resource: {target.resource_id}",
            f"generation: {target.generation}",
            f"code: {code}",
            f"Send /confirm {code} within {ttl_s:g}s to run it.",
        ]
    )


def render_receipt(action: str, document, ok: bool, reason: str) -> str:
    """Render a destructive command's receipt as WeChat text.

    Args:
        action (str): The command name, such as `stop`.
        document: The parsed receipt, or None when it could not be parsed.
        ok (bool): Whether the receipt proved the effect landed.
        reason (str): Why the action is not proven done.

    Returns:
        str: Plain text suitable for the WeChat text item.
    """
    lines = [f"/{action} {'done' if ok else 'NOT done'}"]
    if isinstance(document, dict):
        command_id = _receipt_field(document, "command_id")
        status = _receipt_field(document, "status")
        certainty = _receipt_field(document, "effect_certainty")
        if command_id:
            lines.append(f"command id: {command_id}")
        if status:
            lines.append(f"status: {status}")
        if certainty:
            lines.append(f"effect: {certainty}")
    if not ok:
        lines.append(f"reason: {reason}")
        lines.append("The action is not proven to have taken effect.")
    return "\n".join(lines)
