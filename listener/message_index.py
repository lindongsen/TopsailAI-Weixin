'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Resolve a quoted WeChat message by the msg_id the quote carries.

A quote does not always repeat the quoted body. When the operator quotes a
message the bot itself sent, the wire message carries a bare pointer: only
``msg_id``, ``type``, two timestamps and two empty lists, with no content field
anywhere. The protocol exposes no fetch-by-msg_id operation, so the only way to
recover that body is to remember what was already seen on this conversation.

The index is therefore a local record of every message id the bridge has
observed, mapped to the text that message carried. It is populated from the
long poll only, which delivers both user messages and the bot's own echoes. A
bot-authored body is visible through that echo alone, because the send response
is not recorded: the outbound boundary checks the status and discards the body.

The index is persistent because a restart must not lose the ability to resolve a
quote of a message sent before the restart. It is bounded because conversations
are unbounded: an unbounded map would grow until the disk or the reader gives
up. The newest entry is first and the oldest is dropped at the limit.

Every failure here is non-fatal. The index is a convenience for quote rendering,
never a delivery guarantee, so a broken index file must not fail a poll or block
a message.
'''

import json
import os
import time

# Enough to cover a long conversation, small enough that the file stays cheap to
# rewrite on every poll that carries a message.
DEFAULT_MAX_ENTRIES = 200


def _positive_int(value) -> int | None:
    """Return a positive integer, or None for anything else.

    Args:
        value: The candidate value read from disk.

    Returns:
        int | None: The value when it is a usable positive integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _parse_entry(value) -> dict | None:
    """Build one entry from a stored dictionary.

    An entry without a message id or without text is unusable: the id is the
    lookup key and the text is the only thing the index exists to return.

    Args:
        value: One entry read from the index file.

    Returns:
        dict | None: The parsed entry, or None when unusable.
    """
    if not isinstance(value, dict):
        return None
    msg_id = value.get("msg_id")
    text = value.get("text")
    if not isinstance(msg_id, str) or not msg_id:
        return None
    if not isinstance(text, str) or not text:
        return None
    kind = value.get("kind")
    recorded = value.get("recorded_at_ms")
    return {
        "msg_id": msg_id,
        "text": text,
        "kind": kind if isinstance(kind, str) else "",
        "recorded_at_ms": (
            recorded if isinstance(recorded, int) and not isinstance(recorded, bool) else 0
        ),
    }


class MessageIndex:
    """Bounded, persistent map from a WeChat message id to its text."""

    def __init__(self, path: str, log, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Load the existing index and remember where it is stored.

        Args:
            path (str): Absolute path of the index file.
            log: Callable sink receiving one diagnostic line, or None.
            max_entries (int): Maximum number of retained messages.
        """
        self._path = path
        self._log = log or (lambda message: None)
        self._max_entries = max_entries if max_entries > 0 else DEFAULT_MAX_ENTRIES
        self._entries = self._load()

    def _load(self) -> list[dict]:
        """Read the stored index, tolerating a missing or broken file.

        A malformed file is reported and treated as empty rather than raising,
        because the index is an observation and must never block startup.

        Returns:
            list[dict]: The retained entries, newest first.
        """
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError) as error:
            self._log(f"could not read message index {self._path}: {error}")
            return []
        entries = value.get("messages") if isinstance(value, dict) else None
        if not isinstance(entries, list):
            self._log(f"message index {self._path} has no usable messages list")
            return []
        parsed = []
        for entry in entries:
            record = _parse_entry(entry)
            if record is not None:
                parsed.append(record)
        return parsed[: self._max_entries]

    def _save(self) -> None:
        """Write the index atomically, logging rather than raising on failure.

        A temporary file plus `os.replace` keeps a reader from observing a
        half-written document, which would be parsed as an empty index. The file
        holds conversation text, so it is created owner-only.
        """
        value = {"messages": self._entries}
        directory = os.path.dirname(self._path)
        temporary = f"{self._path}.tmp"
        try:
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=True)
                handle.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._path)
        except OSError as error:
            self._log(f"could not save message index {self._path}: {error}")

    def record(self, msg_id: str, text: str, kind: str = "", now_ms: int | None = None) -> None:
        """Record one message, moving it to the front and keeping the bound.

        A message id is the identity, so a later observation of the same id
        updates the existing entry instead of adding a duplicate.

        Args:
            msg_id (str): The WeChat message id, as a string.
            text (str): The text that message carried.
            kind (str): Short kind name, when known.
            now_ms (int | None): Observation time in epoch milliseconds.
        """
        if not isinstance(msg_id, str) or not msg_id:
            return
        if not isinstance(text, str) or not text:
            return
        stamp = (
            now_ms
            if isinstance(now_ms, int) and not isinstance(now_ms, bool)
            else int(time.time() * 1000)
        )
        entry = {
            "msg_id": msg_id,
            "text": text,
            "kind": kind if isinstance(kind, str) else "",
            "recorded_at_ms": stamp,
        }
        remaining = [item for item in self._entries if item["msg_id"] != msg_id]
        self._entries = [entry, *remaining][: self._max_entries]
        self._save()

    def lookup(self, msg_id: str) -> str | None:
        """Return the text recorded for one message id.

        Args:
            msg_id (str): The WeChat message id, as a string.

        Returns:
            str | None: The recorded text, or None when the id is unknown.
        """
        if not isinstance(msg_id, str) or not msg_id:
            return None
        for entry in self._entries:
            if entry["msg_id"] == msg_id:
                return entry["text"]
        return None

    def entries(self) -> list[dict]:
        """Return the retained entries, newest first.

        Returns:
            list[dict]: A copy, so a caller cannot mutate the store.
        """
        return [dict(entry) for entry in self._entries]
