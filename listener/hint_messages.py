'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-25
Purpose: Tell a hint or notification message apart from real body content.

The failed-reply cache exists to keep an answer the operator should read. A
hint message is not that: it reports a stage, a tool call, a context summary, or
a request for input, and replaying it after the channel recovers would only
re-deliver stale noise. The cache therefore refuses hint messages and keeps
only body content.

The classification reuses the convention the messages already carry, so no new
field or marker is invented:

- Listener status lines are rendered by `progress.format_stage`, so they begin
  with one of the four status prefixes and their remainder is one of the
  `STAGE_TEXT` templates (or the unknown-event fallback).
- Hook notices carry a bracketed tag after the identity tag: `[Summary]` from
  `hooks/weixin_summary_notify.py`, `[Tool call]` from
  `hooks/weixin_tool_notify.py`, and `[Input needed]` from
  `hooks/weixin_notice.py`.

A message that merely starts with an emoji is not a hint: the human's rule
gives every WeChat message a leading status symbol, including task results, so
the prefix alone proves nothing. Only a prefix that matches a known stage text,
or a known notice tag, is a hint.
'''

import re

from progress import (
    ERROR_PREFIX,
    PROGRESS_PREFIX,
    STAGE_TEXT,
    STATUS_PREFIX,
    SUCCESS_PREFIX,
)

# The bracketed tags the hook notices put after the identity tag. They are
# literals rather than imports because the hooks are stdlib-only scripts that
# run in a separate process and never import the listener package.
HINT_TAGS = ("[Summary]", "[Tool call]", "[Input needed]")

# Every leading symbol a listener status line can carry.
STATUS_PREFIXES = (
    ERROR_PREFIX,
    SUCCESS_PREFIX,
    PROGRESS_PREFIX,
    STATUS_PREFIX,
)

# The fallback text `format_stage` renders for an event with no template.
UNKNOWN_STAGE_PREFIX = "Status update: "

_TAG_ALTERNATION = "|".join(re.escape(tag) for tag in HINT_TAGS)
_HINT_TAG_PATTERN = re.compile(
    rf"^(?:\S+ )?\[[^\]]+\] (?:{_TAG_ALTERNATION}) "
)


def _matches_stage_text(body: str) -> bool:
    """Report whether a status line's remainder is a known stage text.

    A template that carries `{detail}` matches any detail, because the detail is
    a reason, a session identifier, or a byte count that varies per message.

    Args:
        body (str): The text after the leading status prefix.

    Returns:
        bool: True when the remainder is one of the rendered stage texts.
    """
    if body.startswith(UNKNOWN_STAGE_PREFIX):
        return True
    for template in STAGE_TEXT.values():
        if "{detail}" in template:
            head, _, tail = template.partition("{detail}")
            if body.startswith(head) and body.endswith(tail):
                return True
        elif body == template:
            return True
    return False


def is_hint_message(text: str) -> bool:
    """Report whether one outbound text is a hint or notification message.

    Args:
        text (str): The outbound message text.

    Returns:
        bool: True when the text is a listener status line or a hook notice,
            meaning it must not be cached; False for body content.
    """
    if not isinstance(text, str):
        return False
    stripped = text.lstrip()
    if not stripped:
        return False
    if _HINT_TAG_PATTERN.match(stripped):
        return True
    for prefix in STATUS_PREFIXES:
        if stripped.startswith(prefix):
            return _matches_stage_text(stripped[len(prefix):])
    return False
