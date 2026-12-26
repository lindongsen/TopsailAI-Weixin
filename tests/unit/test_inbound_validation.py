'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-03
Purpose: Unit tests for the inbound short-message guard.

The guard exists because the operator sometimes sends one character or one word
by accident. These tests pin the exact predicate, because a blunt length check
would silently break real usage: a slash command, a confirmation code, a yes/no
answer, a numeric menu choice, and a single emoji are all short and all
legitimate.

Two layers are covered:

- the pure predicate, which needs no listener and no WeChat;
- the listener path, which proves the message is refused before it is recorded
  or enqueued, that the reply goes through the send path, and that a failed
  reply never raises into the poll loop.
'''

import asyncio

import config as listener_config
import inbound_validation
from inbound_validation import (
    DEFAULT_BLOCKED_TEXT_REPLY,
    DEFAULT_REJECTION_REPLY,
    REASON_BLOCKED_TEXT,
    REASON_EMPTY,
    REASON_SINGLE_CHARACTER,
    REASON_SINGLE_WORD,
    is_blocked_text,
    is_single_special_character,
    rejection_reason,
    reply_for_reason,
)
from rotating_log import RotatingLog
from weixin_adapter import InboundMessage
from weixin_listener import Listener

SENDER = "operator@im.wechat"
OTHER_SENDER = "stranger@im.wechat"
NOW = 1_700_000_000_000


class RecordingSupervisor:
    """A supervisor that never touches the CLI or the WeChat API."""

    def __init__(self) -> None:
        """Create an empty recorder."""
        self.delivered = []
        self.stopped = False
        self._progress = None

    def set_progress(self, progress) -> None:
        """Accept the listener's stage reporter.

        Args:
            progress (callable): Receives (event, detail).
        """
        self._progress = progress

    async def deliver(self, text: str) -> bool:
        """Record one delivery.

        Args:
            text (str): The inbound message text.

        Returns:
            bool: Always True.
        """
        self.delivered.append(text)
        return True

    def stop(self) -> None:
        """Record that the listener released the agent."""
        self.stopped = True

    async def observe_status(self) -> tuple:
        """Report no recorded session, so `/status` stays local.

        Returns:
            tuple: Empty items, empty session id, empty detail.
        """
        return [], "", ""

    async def observe_session_detail(self, session_id: str) -> tuple:
        """Report no stopped-session document.

        Returns:
            tuple: No document and no failure detail.
        """
        return None, ""


def _listener(
    tmp_path,
    allowed_users=(),
    reply=None,
    guard=True,
    blocked_texts=None,
    blocked_reply=None,
) -> Listener:
    """Build a listener that never binds a socket or polls WeChat.

    Args:
        tmp_path: The pytest temporary directory.
        allowed_users (tuple[str, ...]): The allowlist.
        reply (str | None): An explicit rejection reply, or None for the default.
        guard (bool): Whether the short-message guard is enabled.
        blocked_texts (tuple[str, ...] | None): Blocked texts, or None for the
            default list.
        blocked_reply (str | None): An explicit blocked-text reply, or None for
            the default.

    Returns:
        Listener: A listener whose adapter send is replaced by a recorder.
    """
    resolved = listener_config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024 * 1024,
        log_backups=2,
        allowed_users=allowed_users,
        base_url="",
        short_message_guard=guard,
        short_message_reply=reply or DEFAULT_REJECTION_REPLY,
        blocked_texts=(
            inbound_validation.DEFAULT_BLOCKED_TEXTS
            if blocked_texts is None
            else blocked_texts
        ),
        blocked_text_reply=blocked_reply or DEFAULT_BLOCKED_TEXT_REPLY,
    )
    log = RotatingLog(resolved.log_path, resolved.log_max_bytes, resolved.log_backups)
    listener = Listener(resolved, log, RecordingSupervisor())
    listener.sent = []

    async def record_send(user_id: str, context_token: str, text: str) -> None:
        listener.sent.append((user_id, text))

    listener._adapter.send_text = record_send
    return listener


def _inbound(text: str, user_id: str = SENDER, kind: str = "text") -> InboundMessage:
    """Build one inbound message.

    Args:
        text (str): The message text.
        user_id (str): The WeChat user id.
        kind (str): The message kind reported by the adapter.

    Returns:
        InboundMessage: The normalised message.
    """
    return InboundMessage(
        user_id=user_id,
        text=text,
        kind=kind,
        timestamp_ms=NOW,
        context_token="ctx-1",
    )


def _handle(listener: Listener, message: InboundMessage) -> None:
    """Drive one inbound message through the listener.

    Args:
        listener (Listener): The listener under test.
        message (InboundMessage): The message to handle.
    """
    asyncio.run(listener._handle_inbound(message))


def test_single_cjk_character_is_rejected(tmp_path):
    """One stray Chinese character is the accidental send the operator described.

    `好` is deliberately not used here: it is a yes-answer, so it is exempt.
    """

    listener = _listener(tmp_path)

    _handle(listener, _inbound("啊"))

    assert list(listener._pending) == []
    assert listener._supervisor.delivered == []
    assert listener.sent == [(SENDER, DEFAULT_REJECTION_REPLY)]
    # A stale pending-reply marker would misroute the next agent answer.
    assert listener._state.peek_pending_reply() == ""


def test_single_latin_word_is_rejected(tmp_path):
    """One space-delimited word is short in a language that has words."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("hello"))

    assert list(listener._pending) == []
    assert listener.sent == [(SENDER, DEFAULT_REJECTION_REPLY)]


def test_whitespace_only_is_rejected(tmp_path):
    """A message with no content at all is refused, not delivered."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("   \n\t "))

    assert list(listener._pending) == []
    assert listener.sent == [(SENDER, DEFAULT_REJECTION_REPLY)]


def test_normal_sentence_is_enqueued_unchanged(tmp_path):
    """A real request must reach the agent byte for byte."""

    listener = _listener(tmp_path)
    text = "please restart the listener and check the log"

    _handle(listener, _inbound(text))

    assert list(listener._pending) == [(SENDER, text)]
    assert listener._state.peek_pending_reply() == SENDER
    assert listener.sent == []


def test_slash_command_is_dispatched_not_rejected(tmp_path):
    """A command is short but legitimate, so the dispatcher must win."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("/status"))

    assert list(listener._pending) == []
    assert listener.sent != []
    # The reply is the command answer, never the rejection text.
    assert listener.sent[0][1] != DEFAULT_REJECTION_REPLY


def test_exit_command_is_enqueued_for_the_agent(tmp_path):
    """`/exit` is a passthrough command: the dispatcher answers nothing, so
    the message is enqueued and delivered to the agent verbatim."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("/exit"))

    assert list(listener._pending) == [(SENDER, "/exit")]
    assert listener.sent == []


def test_exit_command_with_surrounding_whitespace_is_enqueued_verbatim(tmp_path):
    """Whitespace around `/exit` is preserved: the original text is queued,
    not the parsed command name, so the agent receives it byte for byte."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("  /exit  "))

    assert list(listener._pending) == [(SENDER, "  /exit  ")]
    assert listener.sent == []


def test_bare_slash_reaches_the_dispatcher_and_gets_its_error(tmp_path):
    """A lone slash is the command prefix, so the dispatcher answers it.

    The lone-special-character filter must not swallow it: the operator gets the
    parser's bare-slash error instead of silence, and no agent turn starts.
    """

    listener = _listener(tmp_path)

    _handle(listener, _inbound("/"))

    assert list(listener._pending) == []
    assert listener._supervisor.delivered == []
    assert listener.sent == [
        (
            SENDER,
            "A bare `/` is not a command. Send /help to list the commands.",
        )
    ]
    assert listener._state.peek_pending_reply() == ""


def test_single_cjk_punctuation_is_silently_ignored(tmp_path):
    """A lone ideographic comma is ignored without starting an agent turn."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("、"))

    assert list(listener._pending) == []
    assert listener._supervisor.delivered == []
    assert listener.sent == []
    assert listener._state.peek_pending_reply() == ""


def test_ignored_special_character_flushes_a_cached_reply(tmp_path):
    """An ignored message still retries the failed-reply cache.

    The ignored message sends nothing of its own, but it proves the
    conversation is reachable, so a reply stranded by a transient send failure
    is delivered instead of waiting for the next real reply attempt.
    """

    listener = _listener(tmp_path)
    listener._state.remember_context(SENDER, "ctx-1")
    listener._state.cache_failed_reply(SENDER, "lost answer")

    _handle(listener, _inbound("、"))

    assert listener.sent == [(SENDER, "lost answer")]
    assert listener._state.reply_cache().count() == 0
    assert list(listener._pending) == []
    assert listener._supervisor.delivered == []
    assert listener._state.peek_pending_reply() == ""


def test_ignored_special_character_keeps_a_cached_reply_when_the_flush_fails(tmp_path):
    """A failed flush keeps the entry cached and never aborts the poll loop."""

    listener = _listener(tmp_path)
    listener._state.remember_context(SENDER, "ctx-1")
    listener._state.cache_failed_reply(SENDER, "lost answer")

    async def failing_send(user_id: str, context_token: str, text: str) -> None:
        raise RuntimeError("prepare failed")

    listener._adapter.send_text = failing_send

    _handle(listener, _inbound("、"))

    assert listener._state.reply_cache().entries() == [(SENDER, "lost answer")]
    assert list(listener._pending) == []
    assert listener._supervisor.delivered == []
    with open(listener._config.log_path, "r", encoding="utf-8") as handle:
        logged = handle.read()
    assert "cached replies still pending" in logged


def test_ignored_special_character_does_not_cache_its_own_context_token(tmp_path):
    """The flush uses the conversation's cached token, not the ignored message."""

    listener = _listener(tmp_path)
    listener._state.cache_failed_reply(SENDER, "lost answer")

    _handle(listener, _inbound("、"))

    assert listener._state.context_token_for(SENDER) == ""
    assert listener.sent == []
    assert listener._state.reply_cache().entries() == [(SENDER, "lost answer")]


def test_single_special_character_log_omits_the_character(tmp_path):
    """The ignore log records the classification but not the message text."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("、"))

    with open(listener._config.log_path, "r", encoding="utf-8") as handle:
        logged = handle.read()

    assert "ignored single special character" in logged
    assert "length=1" in logged
    assert "kind=text" in logged
    assert "、" not in logged


def test_non_allowlisted_single_character_is_dropped_without_a_reply(tmp_path):
    """The allowlist must win, so a stranger never receives any reply."""

    listener = _listener(tmp_path, allowed_users=("someone-else@im.wechat",))

    _handle(listener, _inbound("好", user_id=OTHER_SENDER))

    assert list(listener._pending) == []
    assert listener.sent == []
    assert listener._supervisor.delivered == []


def test_rejection_reply_comes_from_config_when_set(tmp_path):
    """An operator-supplied reply must be used verbatim."""

    listener = _listener(tmp_path, reply="Too short. Send a full sentence.")

    _handle(listener, _inbound("ok"))

    assert listener.sent == [(SENDER, "Too short. Send a full sentence.")]


def test_rejection_reply_defaults_when_unset(monkeypatch):
    """An unset variable must fall back to the built-in wording."""

    monkeypatch.delenv("TOPSAILAI_WEIXIN_SHORT_MESSAGE_REPLY", raising=False)

    resolved = listener_config.load_config()

    assert resolved.short_message_reply == DEFAULT_REJECTION_REPLY
    assert resolved.short_message_reply.startswith("❌ ")


def test_rejection_reply_is_read_from_the_environment(monkeypatch):
    """A configured reply must reach the resolved configuration."""

    monkeypatch.setenv("TOPSAILAI_WEIXIN_SHORT_MESSAGE_REPLY", "  Too short.  ")

    resolved = listener_config.load_config()

    assert resolved.short_message_reply == "Too short."


def test_guard_is_enabled_by_default(monkeypatch):
    """The accident is the normal case, so the guard starts on."""

    monkeypatch.delenv("TOPSAILAI_WEIXIN_SHORT_MESSAGE_GUARD", raising=False)

    assert listener_config.load_config().short_message_guard is True


def test_guard_can_be_disabled(monkeypatch):
    """An operator who wants every keystroke delivered can turn it off."""

    monkeypatch.setenv("TOPSAILAI_WEIXIN_SHORT_MESSAGE_GUARD", "0")

    assert listener_config.load_config().short_message_guard is False


def test_disabled_guard_delivers_a_single_character(tmp_path):
    """With the guard off, the old behaviour must be restored exactly."""

    listener = _listener(tmp_path, guard=False)

    _handle(listener, _inbound("好"))

    assert list(listener._pending) == [(SENDER, "好")]
    assert listener.sent == []


def test_failed_rejection_reply_does_not_raise(tmp_path):
    """A failed reply is recorded, never raised into the poll loop."""

    listener = _listener(tmp_path)

    async def broken_send(user_id, text):
        raise RuntimeError("wechat is down")

    listener._adapter.send_text = broken_send

    _handle(listener, _inbound("ok"))

    snapshot = listener._state.snapshot()
    assert "rejection reply failed" in snapshot["last_error"]
    assert list(listener._pending) == []


def test_rejection_log_records_length_not_text(tmp_path):
    """The log must classify the rejection without quoting the message."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("hello"))

    with open(listener._config.log_path, "r", encoding="utf-8") as handle:
        logged = handle.read()

    assert "rejected short message" in logged
    assert "reason=single-word" in logged
    assert "length=5" in logged
    assert "hello" not in logged


def test_predicate_rejects_one_character_and_one_word():
    """The predicate must name the two shapes it refuses."""

    assert rejection_reason("啊") == REASON_SINGLE_CHARACTER
    assert rejection_reason("a") == REASON_SINGLE_CHARACTER
    assert rejection_reason("hello") == REASON_SINGLE_WORD
    assert rejection_reason("   ") == REASON_EMPTY


def test_predicate_accepts_a_two_character_chinese_word():
    """Chinese has no spaces, so two characters are already a complete word."""

    assert rejection_reason("谢谢") is None
    assert rejection_reason("你好") is None


def test_predicate_accepts_a_multi_word_sentence():
    """Ordinary conversation must never be refused."""

    assert rejection_reason("check the log please") is None
    assert rejection_reason("请检查一下日志") is None


def test_predicate_accepts_control_tokens():
    """The agent's yes/no prompt reads these, so they must survive."""

    for token in ("y", "n", "yes", "no", "是", "否", "好", "确认"):
        assert rejection_reason(token) is None, token


def test_predicate_accepts_a_numeric_menu_choice():
    """A number is a deliberate answer to a numbered menu."""

    assert rejection_reason("1") is None
    assert rejection_reason("42") is None


def test_predicate_accepts_a_single_emoji():
    """One emoji is a deliberate acknowledgement, not a stray keystroke."""

    assert rejection_reason("👍") is None
    assert rejection_reason("🙂") is None


def test_emoji_with_a_variation_selector_is_accepted():
    """A variation selector only modifies the emoji, so it is still one emoji."""

    assert rejection_reason("\u2764\ufe0f") is None
    assert rejection_reason("\u0031\ufe0f\u20e3") is None


def test_emoji_joined_by_a_zero_width_joiner_is_accepted():
    """A ZWJ sequence is one rendered emoji, not several characters."""

    assert rejection_reason("\U0001f469\u200d\U0001f4bb") is None


def test_emoji_separated_by_whitespace_is_accepted():
    """Whitespace between emoji is skipped, so the message is still emoji only."""

    assert rejection_reason("\U0001f44d \U0001f44d") is None


def test_emoji_mixed_with_text_is_not_treated_as_emoji_only():
    """One emoji beside a word is a word message, so the word rule still applies."""

    assert rejection_reason("\U0001f44d ok") is None
    assert rejection_reason("\U0001f44d") is None
    assert rejection_reason("ok \U0001f44d") is None


def test_emoji_detection_rejects_an_empty_string():
    """An empty message holds no emoji, so the helper reports False directly.

    `rejection_reason` classifies an empty message before this helper runs, so
    the branch is only reachable through a direct call.
    """

    assert inbound_validation.is_emoji_only("") is False
    assert inbound_validation.is_emoji_only("   ") is False


def test_single_special_character_predicate_matches_punctuation_and_symbols():
    """Unicode punctuation and symbols are the accidental one-key class."""

    for text in ("、", "。", "#", "+"):
        assert is_single_special_character(text) is True, text


def test_single_special_character_predicate_excludes_the_slash_prefix():
    """A lone slash is the command prefix, so the dispatcher owns it."""

    assert is_single_special_character("/") is False
    assert is_single_special_character(" / ") is False


def test_single_special_character_predicate_preserves_deliberate_inputs():
    """Letters, numbers, CJK, emoji, commands, and longer text stay accepted."""

    for text in ("a", "1", "中", "👍", "/exit", "谢谢", "a+b"):
        assert is_single_special_character(text) is False, text


def test_single_special_character_predicate_ignores_non_text_kinds():
    """A media placeholder is never classified by a plain-text rule."""

    assert is_single_special_character("/", kind="image") is False


def test_predicate_accepts_a_token_with_symbols():
    """A URL, a path, or a version number is deliberate even when it is short."""

    assert rejection_reason("/srv/x") is None
    assert rejection_reason("v1.2") is None
    assert rejection_reason("a+b") is None


def test_predicate_ignores_non_text_kinds():
    """Media carries a placeholder plus a path, so it is never judged."""

    assert rejection_reason("[image message]", kind="image") is None
    assert rejection_reason("ok", kind="image") is None
    assert rejection_reason("", kind="unknown") is None


def test_predicate_accepts_a_quoted_envelope():
    """A quote is flattened into a multi-line envelope, so it is never short."""

    text = "[Quoted message]\nhello\n[End quote]\n\n好"

    assert rejection_reason(text) is None


def test_default_reply_is_marked_and_english():
    """The reply must be distinguishable from the agent's own answer."""

    assert inbound_validation.DEFAULT_REJECTION_REPLY.startswith("❌ ")
    assert "rejected" in inbound_validation.DEFAULT_REJECTION_REPLY


def test_predicate_accepts_a_confirmation_code():
    """A bare code gates a destructive action, so it is never rejected."""

    assert rejection_reason("ugbfjx") is None
    assert rejection_reason("  UGBFJX  ") is None


def test_predicate_rejects_a_word_outside_the_code_alphabet():
    """Only the code alphabet is exempt, so an ordinary word stays rejected."""

    assert rejection_reason("hello") == REASON_SINGLE_WORD


def test_predicate_rejects_each_default_blocked_text():
    """Every configured default text is refused as a blocked text."""

    for text in ("cd", "ls", "list", "lb"):
        assert rejection_reason(text) == REASON_BLOCKED_TEXT


def test_blocked_text_match_ignores_case_and_surrounding_space():
    """A shell command typed with stray case or space is still the same slip."""

    assert rejection_reason("CD") == REASON_BLOCKED_TEXT
    assert rejection_reason("  ls  ") == REASON_BLOCKED_TEXT
    assert rejection_reason("List") == REASON_BLOCKED_TEXT


def test_blocked_text_match_is_exact_not_a_substring():
    """A sentence that mentions a command is a real request and is delivered."""

    assert rejection_reason("please run cd in the shell") is None
    assert rejection_reason("cd /tmp") is None
    assert rejection_reason("list all files") is None
    assert rejection_reason("ls -la") is None


def test_slash_prefixed_text_is_never_matched_by_the_blocked_rule():
    """A command belongs to the dispatcher and is unrelated to this rule."""

    for text in ("/cd", "/ls", "/list", "/lb", "  /cd"):
        assert is_blocked_text(text, inbound_validation.DEFAULT_BLOCKED_TEXTS) is False
        assert rejection_reason(text) is None


def test_blocked_texts_are_configurable():
    """The operator's list replaces the default instead of extending it."""

    assert rejection_reason("foo", "text", ("foo",)) == REASON_BLOCKED_TEXT
    # A default entry is no longer blocked once the operator replaces the list.
    assert rejection_reason("cd", "text", ("foo",)) == REASON_SINGLE_WORD


def test_control_token_wins_over_a_blocked_text():
    """A configured entry must never make the agent's yes/no prompt unanswerable."""

    assert rejection_reason("y", "text", ("y",)) is None


def test_blocked_text_is_ignored_for_non_text_kinds():
    """Media is never judged by a text rule."""

    assert rejection_reason("cd", "image") is None


def test_reply_for_reason_names_the_real_reason():
    """A blocked text is not short, so it must not get the short-message wording."""

    assert reply_for_reason(REASON_BLOCKED_TEXT, "short", "blocked") == "blocked"
    assert reply_for_reason(REASON_SINGLE_WORD, "short", "blocked") == "short"


def test_blocked_text_is_refused_before_it_reaches_the_agent(tmp_path):
    """The listener refuses a blocked text and answers with the blocked reply."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("cd"))

    assert listener._supervisor.delivered == []
    assert listener.sent == [(SENDER, DEFAULT_BLOCKED_TEXT_REPLY)]
    assert list(listener._pending) == []


def test_blocked_text_reply_comes_from_config_when_set(tmp_path):
    """An operator-supplied blocked reply replaces the built-in wording."""

    listener = _listener(tmp_path, blocked_reply="No shell here.")

    _handle(listener, _inbound("ls"))

    assert listener.sent == [(SENDER, "No shell here.")]


def test_blocked_text_log_names_the_reason_without_the_text(tmp_path):
    """The log classifies the refusal and never quotes the message."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("lb"))

    with open(listener._config.log_path, "r", encoding="utf-8") as handle:
        logged = handle.read()

    assert "rejected blocked text" in logged
    assert "reason=blocked-text" in logged
    assert "length=2" in logged
    assert "lb" not in logged


def test_slash_command_still_reaches_the_dispatcher(tmp_path):
    """A slash command is answered by the dispatcher, never by this rule."""

    listener = _listener(tmp_path)

    _handle(listener, _inbound("/status"))

    assert listener._supervisor.delivered == []
    assert listener.sent != []
    assert listener.sent[0][1] != DEFAULT_BLOCKED_TEXT_REPLY


def test_blocked_texts_default_when_unset(monkeypatch):
    """An unset variable keeps the default list instead of blocking nothing."""

    monkeypatch.delenv("TOPSAILAI_WEIXIN_BLOCKED_TEXTS", raising=False)

    resolved = listener_config.load_config()

    assert resolved.blocked_texts == inbound_validation.DEFAULT_BLOCKED_TEXTS


def test_blocked_texts_are_read_from_the_environment(monkeypatch):
    """A comma-separated value becomes the configured list."""

    monkeypatch.setenv("TOPSAILAI_WEIXIN_BLOCKED_TEXTS", " foo , bar ,, ")

    resolved = listener_config.load_config()

    assert resolved.blocked_texts == ("foo", "bar")


def test_empty_blocked_texts_fall_back_to_the_default(monkeypatch):
    """An emptied variable must not silently disable the rule."""

    monkeypatch.setenv("TOPSAILAI_WEIXIN_BLOCKED_TEXTS", "   ")

    resolved = listener_config.load_config()

    assert resolved.blocked_texts == inbound_validation.DEFAULT_BLOCKED_TEXTS


def test_blocked_text_reply_defaults_when_unset(monkeypatch):
    """The operator always gets a readable refusal."""

    monkeypatch.delenv("TOPSAILAI_WEIXIN_BLOCKED_TEXT_REPLY", raising=False)

    resolved = listener_config.load_config()

    assert resolved.blocked_text_reply == DEFAULT_BLOCKED_TEXT_REPLY
    assert resolved.blocked_text_reply.startswith("❌ ")


def test_blocked_text_reply_is_read_from_the_environment(monkeypatch):
    """An explicit reply wins over the built-in wording."""

    monkeypatch.setenv("TOPSAILAI_WEIXIN_BLOCKED_TEXT_REPLY", "Not a request.")

    resolved = listener_config.load_config()

    assert resolved.blocked_text_reply == "Not a request."
