'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Hold the shared error type and the cluster JSON boundary helper.

The parser, the session resolver, the receipt reader, and the inventory renderer
all reject input for the same reason: the operator's message, or the cluster's
answer, cannot be turned into a safe action. They live in separate modules so
each stays small, so the shared pieces live here rather than in one of them,
which would make the others import it in a cycle.
'''

import json


class CommandError(Exception):
    """A command that cannot be dispatched, with operator-readable text."""


def parse_json_document(text: str):
    """Parse one cluster JSON document.

    Args:
        text (str): The raw stdout of a `--json` invocation.

    Returns:
        The parsed document, either a list or a dict.

    Raises:
        CommandError: When the text is not valid JSON.
    """
    try:
        return json.loads(text)
    except (TypeError, ValueError) as error:
        raise CommandError(f"cluster returned invalid JSON: {error}") from error
