'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Hold the single-use confirmation codes that gate destructive commands.

`/stop` and `/clean` destroy something, so neither runs on the first message. The
first message mints a short random code and runs nothing; the second message
carries the code back and only then does the bridge act.

A pending confirmation is bound to four things and is rejected when any differs:

- the sender, so one operator cannot confirm another operator's request;
- the action, so a code minted for `clean` cannot run `stop`;
- the exact resolved target, meaning endpoint, resource id, and generation, so a
  code cannot be redirected at a different session;
- a short TTL, after which the code is dead.

Only one confirmation is pending per conversation, so a second `/stop` replaces
the first instead of leaving two live codes.

A sender mismatch does NOT consume the pending confirmation. Consuming it would
let a stranger who guessed a code cancel the operator's own pending action, which
is a denial of service against the legitimate operator. Every other mismatch
consumes the code, so a replay can never re-run a destructive action.
'''

import secrets
from dataclasses import dataclass

# Unambiguous alphabet: no 0/O, no 1/I/l. The operator retypes this code from a
# phone, so a character that can be misread is a real failure mode.
CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
CODE_LENGTH = 6

# Short enough that a stale code cannot linger, long enough to retype.
DEFAULT_TTL_MS = 120_000


class ConfirmationError(Exception):
    """A confirmation that cannot be honoured, with operator-readable text."""


@dataclass(frozen=True)
class ConfirmationTarget:
    """The exact cluster target a destructive command will act on."""

    endpoint_id: str
    resource_id: str
    generation: str
    display_name: str = ""


@dataclass(frozen=True)
class PendingConfirmation:
    """One live code, bound to its sender, action, target, and expiry."""

    code: str
    sender: str
    action: str
    target: ConfirmationTarget
    created_ms: int
    expires_ms: int


def _mint_code() -> str:
    """Generate one short random code from the unambiguous alphabet.

    Returns:
        str: A code of `CODE_LENGTH` characters.
    """
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def looks_like_code(text: str) -> bool:
    """Report whether a message is shaped like a confirmation code.

    The shape lives beside the alphabet that defines it, so the dispatcher and
    the short-message guard agree on what a code is. A guard that rejected a
    code would make a destructive action impossible to confirm from WeChat.

    Args:
        text (str): The inbound message text.

    Returns:
        bool: True when the text has the code length and alphabet.
    """
    candidate = text.strip().lower()
    if len(candidate) != CODE_LENGTH:
        return False
    return all(character in CODE_ALPHABET for character in candidate)


class ConfirmationStore:
    """One pending destructive confirmation per conversation."""

    def __init__(self, ttl_ms: int = DEFAULT_TTL_MS) -> None:
        """Create an empty store.

        Args:
            ttl_ms (int): Lifetime of a minted code in milliseconds.
        """
        self._ttl_ms = ttl_ms
        self._pending: dict[str, PendingConfirmation] = {}

    def mint(
        self,
        sender: str,
        action: str,
        target: ConfirmationTarget,
        now_ms: int,
    ) -> PendingConfirmation:
        """Create a code for one sender, action, and resolved target.

        Any earlier pending confirmation for the same sender is replaced, so a
        second request never leaves two live codes.

        Args:
            sender (str): The WeChat user id that requested the action.
            action (str): The command name, such as `stop` or `clean`.
            target (ConfirmationTarget): The exact resolved cluster target.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            PendingConfirmation: The newly minted code.
        """
        pending = PendingConfirmation(
            code=_mint_code(),
            sender=sender,
            action=action,
            target=target,
            created_ms=now_ms,
            expires_ms=now_ms + self._ttl_ms,
        )
        self._pending[sender] = pending
        return pending

    def peek(self, sender: str) -> PendingConfirmation | None:
        """Return the pending confirmation for one sender without consuming it.

        Args:
            sender (str): The WeChat user id.

        Returns:
            PendingConfirmation | None: The pending code, or None.
        """
        return self._pending.get(sender)

    def consume(self, sender: str, code: str, now_ms: int) -> PendingConfirmation:
        """Verify a code and consume it, so it can never be replayed.

        Args:
            sender (str): The WeChat user id that sent the code.
            code (str): The code the operator sent back.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            PendingConfirmation: The confirmation that was honoured.

        Raises:
            ConfirmationError: When no code is pending, the sender does not
                match, the code is wrong, or the code has expired.
        """
        pending = self._pending.get(sender)
        if pending is None:
            raise ConfirmationError(
                "No destructive action is waiting for confirmation. "
                "Send /stop <session> or /clean <session> first."
            )

        # A sender mismatch must not consume the operator's pending action,
        # otherwise a stranger who guessed a code could cancel it.
        if pending.sender != sender:
            raise ConfirmationError("This confirmation belongs to another sender.")

        # From here the attempt consumes the code, whether it succeeds or fails,
        # so a replay cannot re-run a destructive action.
        del self._pending[sender]

        if not secrets.compare_digest(pending.code, code.strip().lower()):
            raise ConfirmationError(
                "That confirmation code is wrong. Send the command again to get a new code."
            )
        if now_ms > pending.expires_ms:
            raise ConfirmationError(
                "That confirmation code has expired. Send the command again to get a new code."
            )
        return pending

    def clear(self, sender: str) -> None:
        """Drop any pending confirmation for one sender.

        Args:
            sender (str): The WeChat user id.
        """
        self._pending.pop(sender, None)

    def __len__(self) -> int:
        """Return the number of live pending confirmations.

        Returns:
            int: Count of pending confirmations.
        """
        return len(self._pending)
