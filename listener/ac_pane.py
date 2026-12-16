'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Interpret a captured tmux pane for the `/ac` terminal.

This module holds the pure text layer: recognising a prompt, deciding whether a
prompt is settled, capping output, and cutting one command's output out of a
pane capture. It has no process, socket, or filesystem dependency, so it can be
reasoned about and tested without a terminal.

Three measured facts shape the rules here:

1. tmux pads every line to the pane width, so trailing whitespace is stripped
   before any comparison.
2. The prompt is scope dependent: `workspace>`, `endpoint[<host>/<id>]>`,
   `session[<host>/<wa-id>]>`. Matching one literal would hang on the others.
3. `start` asks for an endpoint and then a folder on `start.endpoint>` and
   `start.folder>`. Those are interactive steps, not finished commands, so only
   the idle scope prompts count as settled.
'''

import re

TRUNCATION_MARKER = "\n... [output truncated]"

# The REPL asks a confirmation question on this prompt. It is a question, not a
# finished command, so it must never be reported as a result.
CONFIRM_PROMPT = "answer>"

# A prompt is the last non-blank line ending in `>`. The trailing spaces tmux
# renders are stripped before the test.
PROMPT_PATTERN = re.compile(r"^[^\s].*>$")

# Only these prompts mean the REPL is idle and ready for a new command. Every
# other line ending in `>` is an interactive step: `start` asks for an endpoint,
# then a folder, and a command typed there would be consumed as that answer. A
# prompt that is not recognised as settled is therefore treated as busy, never
# as a finished command.
SETTLED_PROMPT_PATTERN = re.compile(
    r"^(?:workspace|endpoint\[[^\]]*\]|session\[[^\]]*\])>$"
)


def strip_line(line: str) -> str:
    """Remove the trailing padding tmux renders on every line.

    Args:
        line (str): One captured line.

    Returns:
        str: The line without trailing whitespace.
    """
    return line.rstrip()


def last_prompt(text: str) -> str:
    """Return the prompt the terminal is currently waiting at.

    Args:
        text (str): A captured pane.

    Returns:
        str: The prompt line, or an empty string when the terminal is not at a
            prompt.
    """
    for line in reversed(text.splitlines()):
        stripped = strip_line(line)
        if not stripped:
            continue
        return stripped if PROMPT_PATTERN.match(stripped) else ""
    return ""


def cap(text: str, max_chars: int) -> str:
    """Truncate text to a character budget with an explicit marker.

    Args:
        text (str): The raw text.
        max_chars (int): Maximum characters to keep.

    Returns:
        str: The original text, or a truncated copy carrying the marker.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    keep = max_chars - len(TRUNCATION_MARKER)
    if keep < 0:
        keep = 0
    return text[:keep] + TRUNCATION_MARKER


def extract_output(before: str, after: str, text: str) -> str:
    """Return the visible output produced by one command.

    The echoed command line is located first, because it marks the exact
    boundary between the previous output and this command's output. When the
    echo cannot be found, the line count of the earlier capture is used as a
    fallback boundary.

    Args:
        before (str): The capture taken before the command was sent.
        after (str): The capture taken after the command finished.
        text (str): The command text that was typed.

    Returns:
        str: The output lines, without the echo and without the prompt.
    """
    lines = after.splitlines()
    wanted = strip_line(text)

    boundary = -1
    for index, line in enumerate(lines):
        stripped = strip_line(line)
        if not stripped.endswith(wanted):
            continue
        prefix = stripped[: len(stripped) - len(wanted)]
        if ">" in prefix:
            boundary = index

    if boundary < 0:
        boundary = len(before.splitlines()) - 1

    body = lines[boundary + 1 :]

    # The trailing prompt is the terminal's own line, not command output.
    while body and not strip_line(body[-1]):
        body.pop()
    if body and PROMPT_PATTERN.match(strip_line(body[-1])):
        body.pop()
    while body and not strip_line(body[-1]):
        body.pop()

    return "\n".join(strip_line(line) for line in body).strip("\n")
