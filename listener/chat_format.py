'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-28
Purpose: One formatting vocabulary shared by every human-facing bridge reply.

Two replies describe the same sessions: `/status` describes the one session this
listener launched, and `/list` describes the cluster inventory. If each grew its
own abbreviation, short-path, and clock rules, the same number would render two
ways in the same conversation and the operator could not compare them. The rules
therefore live here once and both renderers import them.

The rules are deliberately plain text. WeChat renders a proportional font, so
space-padded columns do not line up; readability comes from grouping and one
fact per line, never from padding.
'''

# The one spelling used whenever a field the source did not report is shown.
# A missing value is named, never rendered as zero, because zero is a real
# measurement and would be a fabricated reading.
NOT_REPORTED = "not reported"

# The separator used between facts on one line. It lives here so every reply
# that groups facts on a line reads the same way.
SEP = " · "

# Ordered from the largest unit down, so the first match is the right unit.
_COUNT_UNITS = (
    (1_000_000_000, "B"),
    (1_000_000, "M"),
    (1_000, "K"),
)


def _is_count(value) -> bool:
    """Report whether a value is a usable non-negative integer count.

    Args:
        value: The candidate value read from JSON.

    Returns:
        bool: True for a non-negative int that is not a bool.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def one_line(text: str) -> str:
    """Collapse every whitespace run in a field to a single space.

    A display name is derived from the task text an operator typed, so it can
    contain newlines. Rendered verbatim, a name such as `evil\\n2. victim` would
    forge a second block and mislead the operator about what exists. The layout
    is the bridge's, so a field may never introduce a line of its own.

    Args:
        text (str): The raw field value.

    Returns:
        str: The value on one line, with runs of whitespace collapsed.
    """
    return " ".join(text.split())


def short_workspace(path: str) -> str:
    """Reduce a workspace path to its last two components.

    A full absolute path is long enough to wrap on a phone, and the trailing
    components are what identify the project. The leading marker keeps it
    obvious that the path was shortened rather than being the whole path.

    Args:
        path (str): The workspace path reported by the provider.

    Returns:
        str: The shortened path, or an empty string when none was reported.
    """
    if not path:
        return ""
    parts = [part for part in path.split("/") if part]
    if len(parts) <= 2:
        return path
    return ".../" + "/".join(parts[-2:])


def clock(ms: int | None) -> str:
    """Render an epoch-millisecond timestamp as a local time of day.

    A time of day answers how fresh a reading is, which is the question the
    operator asks of a listing; the date is noise in a chat message.

    Args:
        ms (int | None): Milliseconds since the Unix epoch.

    Returns:
        str: `HH:MM:SS`, or an empty string when no usable time was reported.
    """
    if not _is_count(ms):
        return ""
    import datetime

    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")


def abbreviate_count(value) -> str:
    """Render a token or call count in a short, stable form.

    The rule is fixed so two renderings of the same number never disagree:
    below 1000 the exact integer, otherwise one decimal plus `K`, `M`, or `B`.
    A trailing `.0` is dropped, and a value that rounds up to 1000 of its unit
    is promoted to the next unit, so 999950 renders `1M` and never `1000K`.

    Args:
        value: The count read from JSON.

    Returns:
        str: The abbreviated count, or `not reported` when unusable.
    """
    if not _is_count(value):
        return NOT_REPORTED
    if value < 1000:
        return str(value)
    for index, (scale, suffix) in enumerate(_COUNT_UNITS):
        if value < scale:
            continue
        text = _scaled(value, scale)
        if float(text) >= 1000 and index > 0:
            larger_scale, larger_suffix = _COUNT_UNITS[index - 1]
            return _scaled(value, larger_scale) + larger_suffix
        return text + suffix
    return str(value)


def _scaled(value: int, scale: int) -> str:
    """Render one count divided by a unit, with a trailing `.0` removed.

    Args:
        value (int): The count.
        scale (int): The unit divisor.

    Returns:
        str: One decimal place, without a redundant `.0`.
    """
    text = f"{value / scale:.1f}"
    return text[:-2] if text.endswith(".0") else text


def percent(part, whole) -> str:
    """Render one count as a percentage of another, to one decimal place.

    The formula matches the CLI's own `cache_hit_rate`, so a rate computed here
    and a rate printed by `topsailai session list` agree exactly.

    Args:
        part: The numerator count.
        whole: The denominator count.

    Returns:
        str: The percentage, or `not reported` when it cannot be computed.
    """
    if not _is_count(part) or not _is_count(whole) or whole <= 0:
        return NOT_REPORTED
    return f"{part / whole * 100:.1f}%"
