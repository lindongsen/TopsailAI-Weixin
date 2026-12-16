'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-10
Purpose: Keep the per-conversation reply tokens across a listener restart.

WeChat only lets the bot send to a user who messaged it first, and the proof is
a context token that arrives with each inbound message. The listener cached
those tokens in memory only, so every restart threw them away and the reply
channel stayed dead until the operator happened to send a message. The cluster
watch trigger hit the same wall: its `send` failed with "no conversation with
<user>" after a restart, because `send` reads the same cache.

The tokens are worth keeping. They were observed to stay valid for hours: one
token cached at 07:55 was still sending successfully at 10:41, with no inbound
message in between, and a full day of traffic produced no expiry error at all.
Persisting them is what makes a restart invisible to the operator.

The store is bounded for the same reason as every other map here: conversations
are unbounded, so an unbounded file would grow until the disk gives up. Entries
are kept oldest first, which is the recency order the in-memory map uses, so a
restored map evicts the same conversation the previous process would have.

Every failure here is non-fatal. A token is a convenience that avoids waiting
for the next inbound message, never a delivery guarantee, so a broken file must
not fail a login or block a message.
'''

import json
import os
import tempfile
from collections import OrderedDict

# Matches the in-memory bound in state.py. The file must not outgrow the map it
# restores, or a restart would silently change which conversation is evicted.
DEFAULT_MAX_ENTRIES = 200


def _parse_entry(value) -> tuple[str, str] | None:
    """Build one token pair from a stored dictionary.

    A pair without both halves is unusable: the user id is the lookup key and
    the token is the only thing the lookup returns.

    Args:
        value: One entry read from the token file.

    Returns:
        tuple[str, str] | None: The user id and token, or None when unusable.
    """
    if not isinstance(value, dict):
        return None
    user_id = value.get("user_id")
    token = value.get("context_token")
    if not isinstance(user_id, str) or not user_id:
        return None
    if not isinstance(token, str) or not token:
        return None
    return user_id, token


class ContextStore:
    """Bounded, persistent map from a WeChat user id to its reply token."""

    def __init__(
        self,
        path: str,
        log=None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        enabled: bool = True,
    ) -> None:
        """Load the existing tokens and remember where they are stored.

        Args:
            path (str): Absolute path of the token file.
            log: Callable sink receiving one diagnostic line, or None.
            max_entries (int): Maximum number of retained conversations.
            enabled (bool): When False the store reads and writes nothing.
        """
        self._path = path
        self._log = log or (lambda message: None)
        self._max_entries = max_entries if max_entries > 0 else DEFAULT_MAX_ENTRIES
        self._enabled = enabled
        self._tokens: OrderedDict = self._load()

    def _load(self) -> OrderedDict:
        """Read the stored tokens, tolerating a missing or broken file.

        A malformed file is reported and treated as empty rather than raising,
        because a token is an observation and must never block startup.

        Returns:
            OrderedDict: The retained tokens, oldest first.
        """
        tokens: OrderedDict = OrderedDict()
        if not self._enabled or not self._path:
            return tokens
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except FileNotFoundError:
            return tokens
        except (OSError, ValueError, TypeError) as error:
            self._log(f"could not read context tokens {self._path}: {error}")
            return tokens
        entries = value.get("tokens") if isinstance(value, dict) else None
        if not isinstance(entries, list):
            self._log(f"context tokens {self._path} has no usable tokens list")
            return tokens
        for entry in entries:
            pair = _parse_entry(entry)
            if pair is None:
                continue
            user_id, token = pair
            tokens[user_id] = token
            tokens.move_to_end(user_id)
        while len(tokens) > self._max_entries:
            tokens.popitem(last=False)
        return tokens

    def _save(self) -> None:
        """Write the tokens atomically, logging rather than raising on failure.

        A temporary file plus `os.replace` keeps a reader from observing a
        half-written document, which would be parsed as an empty map. The file
        holds a credential that authorises sending to a conversation, so it is
        created owner-only.
        """
        if not self._enabled or not self._path:
            return
        value = {
            "tokens": [
                {"user_id": user_id, "context_token": token}
                for user_id, token in self._tokens.items()
            ]
        }
        directory = os.path.dirname(self._path)
        temporary = ""
        try:
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{os.path.basename(self._path)}.",
                suffix=".tmp",
                dir=directory or ".",
                text=True,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=True)
                handle.write("\n")
            os.replace(temporary, self._path)
            temporary = ""
        except OSError as error:
            self._log(f"could not save context tokens {self._path}: {error}")
            if temporary:
                try:
                    os.unlink(temporary)
                    self._log(f"deleted incomplete context token file {temporary}")
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    self._log(
                        f"could not delete incomplete context token file "
                        f"{temporary}: {cleanup_error}"
                    )

    def remember(self, user_id: str, context_token: str) -> None:
        """Record one token, moving it to the newest end and keeping the bound.

        Args:
            user_id (str): The WeChat user id of the conversation.
            context_token (str): The token echoed from an inbound message.
        """
        if not self._enabled or not user_id or not context_token:
            return
        self._tokens[user_id] = context_token
        self._tokens.move_to_end(user_id)
        while len(self._tokens) > self._max_entries:
            self._tokens.popitem(last=False)
        self._save()

    def tokens(self) -> OrderedDict:
        """Return the retained tokens, oldest first.

        Returns:
            OrderedDict: A copy, so a caller cannot mutate the store.
        """
        return OrderedDict(self._tokens)

    def count(self) -> int:
        """Return how many conversations are retained.

        Returns:
            int: The number of stored tokens.
        """
        return len(self._tokens)
