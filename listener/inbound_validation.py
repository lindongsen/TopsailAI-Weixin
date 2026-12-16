'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-03
Purpose: Decide whether an inbound message is too short to be a real request.

The operator sometimes mistypes one character or one word and sends it by
accident. Such a message costs a full agent turn and produces an answer to a
question nobody asked, so the bridge rejects it and says so.

The rule is deliberately narrow. A blunt length check would break real usage,
because several legitimate inputs are short:

- a slash command, including a bare `/`, which the dispatcher already answers;
- a confirmation code, which is one word and gates a destructive command;
- a yes/no answer such as `y`, `n`, `是`, or `好`, which the agent's own
  confirmation prompt reads;
- a numeric menu choice such as `1`;
- a single emoji the operator uses as a deliberate acknowledgement.

Commands are answered by the dispatcher before this module runs, so a command never
reaches it. A confirmation code is different: the dispatcher answers a bare code
only for the sender that owns the pending confirmation, so a stranger's code does
reach this module and must be exempted here. The remaining exemptions are encoded
below.

Two languages need two different notions of "short", and conflating them is the
main trap:

- A space-delimited language has words, so one word is short. `ok` and `hello`
  are rejected.
- Chinese has no spaces, and a two-character token is often a complete word
  (`谢谢`, `你好`), so only a single character is short. `谢谢` is accepted.

A token that carries digits, punctuation, or symbols is deliberate rather than a
stray keystroke, so a URL, a path, or a version number is accepted even when it
is one token.

A second, independent rule refuses a configured list of literal texts. The
operator sometimes types a shell command such as `cd` or `ls` into WeChat, where
the agent has no shell to run it in, so the turn is spent explaining that instead
of answering a real request. The list is exact, never a substring, so a sentence
that merely mentions a command is still delivered. A slash command is never
matched by this rule: the dispatcher answers every `/`-prefixed message before
this module runs, and the matcher repeats the exclusion so it holds regardless of
call order.
'''

from confirmations import looks_like_code
from progress import STATUS_PREFIX
from slash_commands import SLASH_PREFIX

# Reasons reported in the log. They are short classifications, never the message
# text, because the text may be sensitive and the length is enough to diagnose.
REASON_EMPTY = "empty"
REASON_SINGLE_CHARACTER = "single-character"
REASON_SINGLE_WORD = "single-word"
REASON_BLOCKED_TEXT = "blocked-text"

# Texts the operator never wants delivered. A shell command typed into WeChat is
# almost always a slip: the agent has no shell to run it in, so the turn is spent
# explaining that instead of answering a real request. The list is literal and
# exact, never a substring, because "please run cd in the shell" is a real
# request and must still be delivered.
DEFAULT_BLOCKED_TEXTS = ("cd", "ls", "list", "lb")

# Answers an existing flow depends on. The agent's yes/no prompt reads these, so
# rejecting one would leave the operator unable to answer it from WeChat.
CONTROL_TOKENS = frozenset(
    {
        "y",
        "n",
        "yes",
        "no",
        "是",
        "否",
        "好",
        "不",
        "对",
        "确认",
        "取消",
    }
)

DEFAULT_REJECTION_REPLY = (
    f"{STATUS_PREFIX}Message rejected: it was too short to be a real request. "
    "Please send a complete sentence."
)

# A blocked text is not short, so the short-message wording would be a lie. The
# operator gets a reply that names the real reason instead.
DEFAULT_BLOCKED_TEXT_REPLY = (
    f"{STATUS_PREFIX}Message rejected: it looks like a command, not a request. "
    "Please describe what you want done."
)

# Emoji live in a few well-known ranges. A single emoji is a deliberate
# acknowledgement, not a stray keystroke, so it is never rejected.
_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),  # pictographs, emoticons, flags, transport, symbols
    (0x2600, 0x27BF),  # miscellaneous symbols and dingbats
    (0x2B00, 0x2BFF),  # miscellaneous symbols and arrows
    (0x2190, 0x21FF),  # arrows
)
# A variation selector and a zero-width joiner only modify an emoji, so they are
# accepted as part of one.
_EMOJI_MODIFIERS = frozenset({0xFE0F, 0x200D, 0x20E3})


def _is_emoji_character(character: str) -> bool:
    """Report whether one character belongs to an emoji range.

    Args:
        character (str): A single character.

    Returns:
        bool: True when the character is an emoji or an emoji modifier.
    """
    code = ord(character)
    if code in _EMOJI_MODIFIERS:
        return True
    return any(low <= code <= high for low, high in _EMOJI_RANGES)


def is_emoji_only(text: str) -> bool:
    """Report whether a message consists only of emoji.

    Args:
        text (str): The message text.

    Returns:
        bool: True when at least one emoji is present and nothing else is.
    """
    stripped = text.strip()
    if not stripped:
        return False
    seen = False
    for character in stripped:
        if character.isspace():
            continue
        if not _is_emoji_character(character):
            return False
        seen = True
    return seen


def _is_space_delimited_word(token: str) -> bool:
    """Report whether one token is a word of a space-delimited language.

    Only letters count, and CJK is excluded because it is not space-delimited:
    a two-character CJK token is a complete word, not a fragment.

    Args:
        token (str): One whitespace-free token.

    Returns:
        bool: True when every character is a non-CJK letter.
    """
    return all(
        character.isalpha() and ord(character) < 0x2E80 for character in token
    )


def is_blocked_text(text: str, blocked_texts: tuple[str, ...]) -> bool:
    """Report whether a message is exactly one of the configured blocked texts.

    The comparison is exact after trimming and case folding, never a substring:
    "please run cd in the shell" is a real request and must be delivered, while
    a bare "cd" is a shell command typed into the wrong window.

    A slash command is excluded here, not only by the caller's ordering. The
    dispatcher answers every `/`-prefixed message before this module runs, so a
    command never reaches it; the check is repeated locally so the exclusion
    stays true even if the call order changes, and so it can be tested directly.

    Args:
        text (str): The inbound message text.
        blocked_texts (tuple[str, ...]): Configured texts to refuse.

    Returns:
        bool: True when the message must be refused as a blocked text.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    # A command is the dispatcher's business and is never matched by this rule.
    if stripped.startswith(SLASH_PREFIX):
        return False
    folded = stripped.casefold()
    return any(folded == blocked.casefold() for blocked in blocked_texts)


def reply_for_reason(
    reason: str, short_message_reply: str, blocked_text_reply: str
) -> str:
    """Choose the reply that matches why a message was refused.

    A blocked text is not short, so answering it with the short-message wording
    would tell the operator something untrue about their own message.

    Args:
        reason (str): The classification produced by the predicate.
        short_message_reply (str): Reply used for a too-short message.
        blocked_text_reply (str): Reply used for a blocked text.

    Returns:
        str: The reply text to send.
    """
    if reason == REASON_BLOCKED_TEXT:
        return blocked_text_reply
    return short_message_reply


def rejection_reason(
    text: str,
    kind: str = "text",
    blocked_texts: tuple[str, ...] = DEFAULT_BLOCKED_TEXTS,
) -> str | None:
    """Classify a message as too short or blocked, or accept it.

    Args:
        text (str): The inbound message text.
        kind (str): The message kind reported by the adapter.
        blocked_texts (tuple[str, ...]): Configured texts to refuse.

    Returns:
        str | None: A short reason when the message must be rejected, or None
            when it is legitimate agent input.
    """
    # Only a plain text message is judged. Media carries a placeholder plus a
    # local path, and an unrecognised kind is never rejected: refusing content
    # the bridge does not understand would drop a real message.
    if kind != "text":
        return None

    stripped = text.strip() if isinstance(text, str) else ""
    if not stripped:
        return REASON_EMPTY

    # A control token, a numeric menu choice, and an emoji are all deliberate
    # short inputs that an existing flow depends on. The control token wins over
    # a blocked text on purpose: a configured entry must never make the agent's
    # own yes/no prompt unanswerable.
    if stripped.lower() in CONTROL_TOKENS:
        return None
    # A configured blocked text is refused before the shape checks, so the log
    # and the reply name the real reason instead of calling "cd" a short word.
    if is_blocked_text(stripped, blocked_texts):
        return REASON_BLOCKED_TEXT
    if stripped.isdigit():
        return None
    if is_emoji_only(stripped):
        return None
    # A confirmation code is one word and gates a destructive command, so it must
    # always reach the dispatcher. The shape is shared with the dispatcher, so a
    # code can never be rejected here and left impossible to confirm.
    if looks_like_code(stripped):
        return None

    tokens = stripped.split()
    if len(tokens) > 1:
        return None

    token = tokens[0]
    if len(token) == 1:
        return REASON_SINGLE_CHARACTER
    if _is_space_delimited_word(token):
        return REASON_SINGLE_WORD
    return None
