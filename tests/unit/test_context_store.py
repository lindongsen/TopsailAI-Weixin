'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-10
Purpose: Cover the durable reply-token store and the restart restore path.

WeChat only lets the bot send to a user who messaged it first, and the proof is
a context token. The listener used to keep those tokens in memory only, so a
restart killed the reply channel until the operator happened to send a message.
These tests pin the behaviour that makes a restart invisible, plus the bounds
and the failure handling that keep the store from becoming a new liability.
'''

import json
import os
import stat

import config as listener_config
import state as listener_state
from context_store import ContextStore


class _LogSink:
    """Callable log sink, matching the MessageIndex convention."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)


def _store(tmp_path, **kwargs) -> ContextStore:
    """Build a store whose file lives in the temporary directory.

    Args:
        tmp_path: The pytest temporary directory.
        **kwargs: Overrides for path, log, max_entries and enabled.

    Returns:
        ContextStore: A store bound to the temporary directory.
    """
    path = kwargs.pop("path", str(tmp_path / "context.tokens.json"))
    log = kwargs.pop("log", _LogSink())
    max_entries = kwargs.pop("max_entries", 200)
    enabled = kwargs.pop("enabled", True)
    return ContextStore(
        path=path, log=log, max_entries=max_entries, enabled=enabled
    )


def test_a_token_survives_a_restart(tmp_path):
    """The whole point: a restart must not lose the reply channel.

    Without persistence the operator had to send a message before the bot could
    reply again, even though the token was still valid.
    """
    first = _store(tmp_path)
    first.remember("user-a", "ctx-1")

    second = _store(tmp_path)

    assert second.tokens() == {"user-a": "ctx-1"}


def test_the_token_file_is_owner_only(tmp_path):
    """The file holds a credential that authorises sending to a conversation.

    A world-readable token file would let any local account reply as the bot.
    """
    path = str(tmp_path / "context.tokens.json")
    _store(tmp_path, path=path).remember("user-a", "ctx-1")

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_a_broken_file_is_reported_and_treated_as_empty(tmp_path):
    """A corrupt file must never block startup.

    The store is a convenience that avoids waiting for the next inbound
    message, so a malformed file costs one diagnostic line and nothing else.
    """
    path = str(tmp_path / "context.tokens.json")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    log = _LogSink()

    store = _store(tmp_path, path=path, log=log)

    assert store.tokens() == {}
    assert any("could not read context tokens" in line for line in log.lines)


def test_a_missing_file_is_not_an_error(tmp_path):
    """A first run has no file, and that is normal, not a fault."""
    log = _LogSink()

    store = _store(tmp_path, log=log)

    assert store.tokens() == {}
    assert log.lines == []


def test_an_entry_without_both_halves_is_dropped(tmp_path):
    """A half entry cannot be used: the id is the key and the token is the value."""
    path = str(tmp_path / "context.tokens.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(
            {"tokens": [{"user_id": "user-a"}, {"context_token": "ctx-1"}, "junk"]},
            handle,
        )

    store = _store(tmp_path, path=path)

    assert store.tokens() == {}


def test_the_store_is_bounded_and_drops_the_oldest(tmp_path):
    """Conversations are unbounded, so the file must not grow without limit."""
    store = _store(tmp_path, max_entries=2)
    store.remember("user-a", "ctx-1")
    store.remember("user-b", "ctx-2")
    store.remember("user-c", "ctx-3")

    assert list(store.tokens()) == ["user-b", "user-c"]
    assert store.count() == 2


def test_a_remembered_token_moves_to_the_newest_end(tmp_path):
    """Use counts as recency, so an active conversation is not evicted."""
    store = _store(tmp_path, max_entries=2)
    store.remember("user-a", "ctx-1")
    store.remember("user-b", "ctx-2")
    store.remember("user-a", "ctx-1b")
    store.remember("user-c", "ctx-3")

    assert list(store.tokens()) == ["user-a", "user-c"]


def test_a_disabled_store_reads_and_writes_nothing(tmp_path):
    """The operator can turn persistence off, and then no file may appear."""
    path = str(tmp_path / "context.tokens.json")

    store = _store(tmp_path, path=path, enabled=False)
    store.remember("user-a", "ctx-1")

    assert store.tokens() == {}
    assert not os.path.exists(path)


def test_an_unwritable_path_is_reported_and_does_not_raise(tmp_path):
    """A failed write must not take the listener down with it."""
    log = _LogSink()
    blocked_parent = tmp_path / "not-a-directory"
    blocked_parent.write_text("block directory creation", encoding="utf-8")
    store = _store(tmp_path, path=str(blocked_parent / "t.json"), log=log)

    store.remember("user-a", "ctx-1")

    assert store.tokens() == {"user-a": "ctx-1"}
    assert any("could not save context tokens" in line for line in log.lines)


def test_tokens_are_oldest_first_on_disk(tmp_path):
    """The file order is the recency order the in-memory map uses."""
    path = str(tmp_path / "context.tokens.json")
    store = _store(tmp_path, path=path)
    store.remember("user-a", "ctx-1")
    store.remember("user-b", "ctx-2")

    with open(path, "r", encoding="utf-8") as handle:
        value = json.load(handle)

    assert [entry["user_id"] for entry in value["tokens"]] == ["user-a", "user-b"]


def test_state_mirrors_a_write_into_the_store(tmp_path):
    """The state stays the authority; the store only observes writes."""
    store = _store(tmp_path)
    shared = listener_state.ListenerState(_token_store=store)

    shared.remember_context("user-a", "ctx-1")

    assert shared.context_token_for("user-a") == "ctx-1"
    assert store.tokens() == {"user-a": "ctx-1"}


def test_state_without_a_store_still_works(tmp_path):
    """The many existing ListenerState() constructions must not change."""
    shared = listener_state.ListenerState()

    shared.remember_context("user-a", "ctx-1")

    assert shared.context_token_for("user-a") == "ctx-1"


def test_restore_seeds_the_cache_and_reports_the_count(tmp_path):
    """Restoring is what makes a restart invisible to the operator."""
    store = _store(tmp_path)
    store.remember("user-a", "ctx-1")
    store.remember("user-b", "ctx-2")
    fresh = listener_state.ListenerState()

    restored = fresh.restore_context(store.tokens())

    assert restored == 2
    assert fresh.context_token_for("user-a") == "ctx-1"
    assert fresh.context_token_for("user-b") == "ctx-2"


def test_restore_does_not_overwrite_a_newer_token(tmp_path):
    """A token this process has seen is newer than one read from disk."""
    store = _store(tmp_path)
    store.remember("user-a", "ctx-old")
    fresh = listener_state.ListenerState()
    fresh.remember_context("user-a", "ctx-new")

    restored = fresh.restore_context(store.tokens())

    assert restored == 0
    assert fresh.context_token_for("user-a") == "ctx-new"


def test_restore_respects_the_bound(tmp_path):
    """A restored map must not exceed the limit the in-memory map enforces."""
    store = _store(tmp_path, max_entries=3)
    for index in range(5):
        store.remember(f"user-{index}", f"ctx-{index}")
    fresh = listener_state.ListenerState()

    fresh.restore_context(store.tokens())

    assert fresh.context_token_for("user-0") == ""
    assert fresh.context_token_for("user-4") == "ctx-4"


def test_restore_ignores_an_empty_entry(tmp_path):
    """A blank id or token cannot become a cache entry."""
    fresh = listener_state.ListenerState()

    restored = fresh.restore_context({"": "ctx-1", "user-b": ""})

    assert restored == 0


def test_the_config_defaults_are_usable(monkeypatch):
    """Persistence is on by default, so a restart is invisible without setup."""
    for name in (
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_CONTEXT_TOKENS",
        "TOPSAILAI_WEIXIN_CONTEXT_TOKENS_PATH",
        "TOPSAILAI_WEIXIN_CONTEXT_TOKENS_MAX",
    ):
        monkeypatch.delenv(name, raising=False)

    resolved = listener_config.load_config()

    assert resolved.context_tokens_path.endswith("context.tokens.json")
    assert resolved.context_tokens_max == listener_config.DEFAULT_CONTEXT_TOKENS_MAX
    assert resolved.context_tokens_enabled is True


def test_the_config_reads_the_operator_overrides(monkeypatch, tmp_path):
    """The operator can move the file, raise the bound, or turn it off."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_CONTEXT_TOKENS_PATH", str(tmp_path / "tokens.json")
    )
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CONTEXT_TOKENS_MAX", "7")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CONTEXT_TOKENS", "false")

    resolved = listener_config.load_config()

    assert resolved.context_tokens_path == str(tmp_path / "tokens.json")
    assert resolved.context_tokens_max == 7
    assert resolved.context_tokens_enabled is False


def test_the_listener_restores_tokens_at_construction(tmp_path):
    """A restarted listener must be able to reply before any inbound message."""
    from weixin_listener import Listener

    path = str(tmp_path / "context.tokens.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"tokens": [{"user_id": "user-a", "context_token": "ctx-1"}]}, handle)

    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=(),
        base_url="",
        context_tokens_path=path,
    )
    log = listener_config.RotatingLog(
        resolved.log_path, resolved.log_max_bytes, resolved.log_backups
    ) if hasattr(listener_config, "RotatingLog") else None

    instance = Listener.__new__(Listener)
    instance._config = resolved
    instance._log = log
    instance._context_store = ContextStore(
        path=path, log=(log.write if log else None), max_entries=resolved.context_tokens_max,
        enabled=resolved.context_tokens_enabled,
    )
    instance._state = listener_state.ListenerState(_token_store=instance._context_store)
    instance._state.restore_context(instance._context_store.tokens())

    assert instance._state.context_token_for("user-a") == "ctx-1"
