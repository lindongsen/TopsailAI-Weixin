'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Keep a bounded history of the agent sessions this bridge launched.

The bridge records exactly one session as its lifecycle authority in
`agent.target.json`, and that file is deleted on purpose as soon as the session
is gone. History must outlive that deletion, so it lives in its own file and is
never removed by the target cleanup path.

The history is bounded because launches are unbounded: an unbounded list would
grow until the disk or the reader gives up. The newest entry is first, one entry
per session id, and the oldest entry is dropped at the limit.

Every failure here is non-fatal. A history write is an observation, never a
delivery guarantee, so a broken history file must not fail a launch or block a
message.
'''

import json
import os
import time
from dataclasses import dataclass

# Five entries is the operator's requirement: enough to see what came before the
# current session, small enough to read in one WeChat message.
DEFAULT_MAX_ENTRIES = 5


@dataclass(frozen=True)
class SessionRecord:
    """One launched session as the history remembers it."""

    session_id: str
    pid: int | None = None
    process_generation: int | None = None
    session_name: str = ""
    recorded_at_ms: int = 0

    def as_dict(self) -> dict:
        """Return the JSON-ready form stored on disk.

        Returns:
            dict: The record fields, with absent values omitted.
        """
        value = {"session_id": self.session_id, "recorded_at_ms": self.recorded_at_ms}
        if self.pid is not None:
            value["pid"] = self.pid
        if self.process_generation is not None:
            value["process_generation"] = self.process_generation
        if self.session_name:
            value["session_name"] = self.session_name
        return value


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


def _parse_record(value) -> SessionRecord | None:
    """Build one record from a stored dictionary.

    A record without a session id is unusable, because the session id is the
    only field that identifies what was launched.

    Args:
        value: One entry read from the history file.

    Returns:
        SessionRecord | None: The parsed record, or None when unusable.
    """
    if not isinstance(value, dict):
        return None
    session_id = value.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    name = value.get("session_name")
    recorded = value.get("recorded_at_ms")
    return SessionRecord(
        session_id=session_id,
        pid=_positive_int(value.get("pid")),
        process_generation=_positive_int(value.get("process_generation")),
        session_name=name if isinstance(name, str) else "",
        recorded_at_ms=recorded if isinstance(recorded, int) and not isinstance(recorded, bool) else 0,
    )


class SessionHistory:
    """Bounded, newest-first history of launched sessions."""

    def __init__(self, path: str, log, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Load the existing history and remember where it is stored.

        Args:
            path (str): Absolute path of the history file.
            log: Bounded log sink exposing write(text).
            max_entries (int): Maximum number of retained sessions.
        """
        self._path = path
        self._log = log
        self._max_entries = max_entries if max_entries > 0 else DEFAULT_MAX_ENTRIES
        self._records = self._load()

    def _load(self) -> list[SessionRecord]:
        """Read the stored history, tolerating a missing or broken file.

        A malformed file is reported and treated as empty rather than raising,
        because history is an observation and must never block startup.

        Returns:
            list[SessionRecord]: The retained records, newest first.
        """
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError) as error:
            self._log.write(f"could not read session history {self._path}: {error}")
            return []
        entries = value.get("sessions") if isinstance(value, dict) else None
        if not isinstance(entries, list):
            self._log.write(f"session history {self._path} has no usable sessions list")
            return []
        records = []
        for entry in entries:
            record = _parse_record(entry)
            if record is not None:
                records.append(record)
        return records[: self._max_entries]

    def _save(self) -> None:
        """Write the history atomically, logging rather than raising on failure.

        A temporary file plus `os.replace` keeps a reader from observing a
        half-written document, which would be parsed as an empty history.
        """
        value = {"sessions": [record.as_dict() for record in self._records]}
        directory = os.path.dirname(self._path)
        temporary = f"{self._path}.tmp"
        try:
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=True)
                handle.write("\n")
            os.replace(temporary, self._path)
        except OSError as error:
            self._log.write(f"could not save session history {self._path}: {error}")

    def record(
        self,
        session_id: str,
        pid: int | None = None,
        process_generation: int | None = None,
        session_name: str = "",
        now_ms: int | None = None,
    ) -> None:
        """Record one session, moving it to the front and keeping the bound.

        A session is recorded twice in its life: once when the launch is
        submitted, when only the identifier is known, and again when the exact
        process is resolved. The second observation must update the first entry
        instead of adding a duplicate, so the identifier is the identity.

        Args:
            session_id (str): Generated session identifier.
            pid (int | None): Actual agent process id, when known.
            process_generation (int | None): CLI-reported process generation.
            session_name (str): Human-readable session name, when known.
            now_ms (int | None): Observation time in epoch milliseconds.
        """
        if not isinstance(session_id, str) or not session_id:
            return
        stamp = now_ms if isinstance(now_ms, int) and not isinstance(now_ms, bool) else int(time.time() * 1000)
        previous = next(
            (record for record in self._records if record.session_id == session_id),
            None,
        )
        # A later observation may know more than the earlier one, so each field
        # keeps the newest value it has seen instead of being reset to empty.
        record = SessionRecord(
            session_id=session_id,
            pid=pid if pid is not None else (previous.pid if previous else None),
            process_generation=(
                process_generation
                if process_generation is not None
                else (previous.process_generation if previous else None)
            ),
            session_name=session_name or (previous.session_name if previous else ""),
            recorded_at_ms=stamp,
        )
        remaining = [item for item in self._records if item.session_id != session_id]
        self._records = [record, *remaining][: self._max_entries]
        self._save()

    def records(self) -> list[SessionRecord]:
        """Return the retained records, newest first.

        Returns:
            list[SessionRecord]: A copy, so a caller cannot mutate the store.
        """
        return list(self._records)
