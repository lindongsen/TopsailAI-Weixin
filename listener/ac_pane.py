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

# A capped result is cut in the middle, so the head and the tail of a long
# command output both survive. The marker names how many characters were
# dropped, because a shortened result must never look complete.
TRUNCATION_MARKER_TEMPLATE = "\n... [truncated {count} chars] ...\n"

# Used when the budget cannot hold the counted marker plus one character on each
# side; the bare marker still states that text was dropped.
BARE_TRUNCATION_MARKER = "\n... [truncated]"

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


def _counted_marker(dropped: int) -> str:
    """Build the elision marker that names how many characters were dropped.

    Args:
        dropped (int): Number of characters removed from the middle.

    Returns:
        str: The marker text, including its surrounding newlines.
    """
    return TRUNCATION_MARKER_TEMPLATE.format(count=dropped)


def cap(text: str, max_chars: int) -> str:
    """Truncate text to a character budget, keeping its head and its tail.

    A long command output is cut in the middle rather than at the end: the
    operator needs the first lines to see what ran and the last lines to see
    the result, and dropping only the tail hides the answer. The marker names
    how many characters were removed, so a shortened result never looks
    complete. When the budget cannot hold the counted marker plus one character
    on each side, the bare marker is used instead.

    Args:
        text (str): The raw text.
        max_chars (int): Maximum characters to keep.

    Returns:
        str: The original text, or a truncated copy carrying the marker.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text

    # The marker's own length depends on the dropped count, and the dropped
    # count depends on the marker's length. Iterating to a fixed point settles
    # both, and the digit count changes at most a few times.
    dropped = len(text) - max_chars
    marker = _counted_marker(dropped)
    for _ in range(5):
        keep = max_chars - len(marker)
        if keep < 2:
            break
        settled = len(text) - keep
        if settled == dropped:
            break
        dropped = settled
        marker = _counted_marker(dropped)

    keep = max_chars - len(marker)
    if keep < 2:
        # The budget cannot hold the counted marker plus one character on each
        # side. The bare marker is the shortest honest statement that text was
        # dropped, so it is returned alone; a budget smaller than the marker
        # itself still yields the marker rather than a silent cut.
        keep = max_chars - len(BARE_TRUNCATION_MARKER)
        if keep < 0:
            keep = 0
        return text[:keep] + BARE_TRUNCATION_MARKER

    head = keep // 2
    tail = keep - head
    return text[:head] + marker + text[-tail:]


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
