'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Parse and run WeChat slash commands against the Agent Cluster CLI.

A WeChat message whose first non-whitespace character is `/` is a command, not
agent input. This module owns the whole command side of that rule: detection,
parsing, arity validation, argv construction, the bounded subprocess call, and
output rendering.

It imports nothing from the listener, so it is unit-testable in isolation and
cannot accidentally reach the bot token, the poll cursor, or the shared state.

Two security properties are structural, not incidental:

1. The cluster is invoked with an argv array and `shell=False`. A shell would
   interpret `;`, `|`, `$()`, and backticks arriving from a chat message.
2. An unknown command is rejected here, before any subprocess exists, so it can
   never fall through to the agent as plain text.
'''

import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Callable

from cluster_list import render_endpoint_list, render_session_list
from command_errors import CommandError, parse_json_document

SLASH_PREFIX = "/"

# The bridge refuses text above 8000 characters rather than truncating it, so a
# command result must stay well below that limit. Truncating here turns an
# oversized `list` or `logs` into a usable answer instead of a refusal.
DEFAULT_MAX_OUTPUT_CHARS = 3500

# A machine-readable document is parsed before it is rendered, so it must arrive
# whole. This ceiling is far above any real listing and still bounds a runaway
# CLI, because an unbounded read is a memory problem rather than a reply.
RAW_DOCUMENT_MAX_CHARS = 200_000

TRUNCATION_MARKER = "\n... [output truncated]"

# Bounds passed to the cluster itself. The bridge cap above is the second line
# of defence, because the cluster's own bound is per message or per line.
MESSAGES_MAX_CHARS = 2000
LOGS_MAX_LINES = 100

# How a command is answered. These are separate constants rather than booleans
# because a destructive command is not merely "not local": it must be gated by a
# confirmation code before any subprocess exists.
KIND_LOCAL = "local"
KIND_CLUSTER = "cluster"
KIND_DESTRUCTIVE = "destructive"
# A terminal command is not a cluster subcommand: it is typed verbatim into a
# persistent interactive REPL, so its argument text must survive parsing
# untouched. It is a separate kind because the raw tail, not an argv array, is
# what crosses the boundary.
KIND_TERMINAL = "terminal"
# A passthrough command is not answered by the bridge and runs no cluster
# subprocess: the dispatcher returns None so the message flows through the
# ordinary delivery path and the agent receives it verbatim. The agent decides
# what the text means; the bridge never interprets it.
KIND_PASSTHROUGH = "passthrough"

# The bare code form: an operator may reply with just the code instead of
# `/confirm <code>`, because retyping a command name on a phone is friction.
CONFIRM_COMMAND = "confirm"


@dataclass(frozen=True)
class CommandSpec:
    """One supported slash command and how it maps onto the cluster CLI.

    `kind` separates five behaviours that must not be confused:

    - `local`: the bridge answers it itself and runs no subprocess.
    - `cluster`: one cluster subcommand, run immediately.
    - `destructive`: one cluster subcommand that must not run until a
      confirmation code has been sent back, because it destroys something.
    - `terminal`: the argument text is typed verbatim into a persistent
      interactive REPL, so it is never re-tokenised into an argv array.
    - `passthrough`: the bridge answers nothing and runs no subprocess; the
      dispatcher returns None so the message is delivered to the agent
      verbatim, and the agent decides what the text means.

    `keeps_raw_tail` marks the one command whose argument text must reach the
    boundary exactly as typed. Splitting it into words would destroy the
    spacing, quoting, and `!` payload the operator sent.

    `render` separates the two cluster rendering modes. A pass-through command
    leaves it None and forwards the CLI's human-readable output. A rendered
    command names a function that turns the CLI's documented JSON document into
    readable text, because a fixed-width terminal table is unreadable on a phone.
    """

    name: str
    min_args: int
    max_args: int
    usage: str
    description: str
    build_argv: Callable[[tuple[str, ...]], list[str]] | None
    kind: str = KIND_CLUSTER
    keeps_raw_tail: bool = False
    render: Callable[[object, int], str] | None = None


@dataclass(frozen=True)
class ParsedCommand:
    """A validated command name plus its positional arguments.

    `raw_tail` holds the original text after the command name, with only the
    leading separator removed. It is populated only for a command whose spec
    sets `keeps_raw_tail`, because every other command is re-tokenised into
    argv and has no use for the original spacing.
    """

    name: str
    args: tuple[str, ...]
    raw_tail: str = ""



@dataclass(frozen=True)
class CliResult:
    """Outcome of one cluster invocation.

    The four failure shapes are kept apart because they need different
    operator advice: a non-zero exit is a cluster answer, a timeout is a slow
    cluster, and a missing binary is a deployment problem.
    """

    ok: bool
    output: str = ""
    error: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    missing_binary: bool = False


def _argv_list() -> list[str]:
    """Return the argv for the cluster `list` subcommand.

    `--json` is required because the bridge renders the listing itself. The
    terminal table is a fixed-width layout that wraps into unreadable fragments
    on a phone, and its columns cannot be read back reliably.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["list", "--json"]


def _argv_endpoints() -> list[str]:
    """Return the argv for the cluster `endpoints` subcommand.

    `--json` is required for the same reason as `list`: the bridge renders the
    inventory itself, and the terminal table cannot be read back reliably.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["endpoints", "--json"]


def _argv_info(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `info` subcommand.

    Args:
        args (tuple[str, ...]): The session identifier.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["info", args[0]]


def _argv_messages(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `messages` subcommand.

    Args:
        args (tuple[str, ...]): Endpoint and session identifiers.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return [
        "messages",
        args[0],
        args[1],
        "--max-chars",
        str(MESSAGES_MAX_CHARS),
    ]


def _argv_logs(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `logs` subcommand.

    `--follow` is never passed: a stream would block the listener forever.

    Args:
        args (tuple[str, ...]): Endpoint and session identifiers.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["logs", args[0], args[1], "--lines", str(LOGS_MAX_LINES)]


def _argv_send(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `send` subcommand.

    The message text is the remaining arguments rejoined with one space, so it
    reaches the cluster as a single argv element and is never re-tokenised.

    Args:
        args (tuple[str, ...]): Endpoint, session, then the message words.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["send", args[0], args[1], " ".join(args[2:])]


def _argv_interrupt(args: tuple[str, ...]) -> list[str]:
    """Return the argv for a soft cluster interrupt.

    Only the soft form is exposed. A hard interrupt is not recoverable from a
    chat message, so it is deliberately absent.

    Args:
        args (tuple[str, ...]): Endpoint and session identifiers.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["interrupt", "soft", args[0], args[1]]


def _argv_resume(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `resume` subcommand.

    Args:
        args (tuple[str, ...]): Endpoint and session identifiers.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["resume", args[0], "-s", args[1]]


def _argv_status(args: tuple[str, ...]) -> list[str]:
    """Return the argv for the cluster `status` subcommand.

    Args:
        args (tuple[str, ...]): The command identifier.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["status", args[0]]


def _argv_stop(args: tuple[str, ...]) -> list[str]:
    """Return the argv for a confirmed cluster `stop`.

    The arguments are the already-resolved endpoint, resource id, and
    generation, not the operator's raw token. Resolution happens before the code
    is minted, so the confirmed action cannot drift to a different session.

    `--yes` is required by the cluster, and `--json` is required by the bridge
    because success is judged from the receipt rather than the exit code.

    Args:
        args (tuple[str, ...]): Endpoint, resource id, and generation.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["stop", args[0], args[1], args[2], "--yes", "--json"]


def _argv_clean(args: tuple[str, ...]) -> list[str]:
    """Return the argv for a confirmed cluster `clean`.

    Args:
        args (tuple[str, ...]): Endpoint, resource id, and generation.

    Returns:
        list[str]: The argv tail after the binary path.
    """
    return ["clean", args[0], args[1], args[2], "--yes", "--json"]


# The registry is the single source of truth for what the bridge supports.
# `/help` is rendered from this table, so it can never advertise a command the
# bridge does not implement.
REGISTRY: dict[str, CommandSpec] = {
    "help": CommandSpec(
        name="help",
        min_args=0,
        max_args=0,
        usage="/help",
        description="List the commands this bridge supports.",
        build_argv=None,
        # `/help` is rendered from the registry itself, so it must never reach
        # the cluster path: `build_argv` is None there and would raise.
        kind=KIND_LOCAL,
    ),
    "list": CommandSpec(
        name="list",
        min_args=0,
        max_args=0,
        usage="/list",
        description="List cluster sessions, one block per session.",
        build_argv=lambda args: _argv_list(),
        render=render_session_list,
    ),
    "endpoints": CommandSpec(
        name="endpoints",
        min_args=0,
        max_args=0,
        usage="/endpoints",
        description="Show endpoint connection state and observation time.",
        build_argv=lambda args: _argv_endpoints(),
        render=render_endpoint_list,
    ),
    "info": CommandSpec(
        name="info",
        min_args=1,
        max_args=1,
        usage="/info <session>",
        description="Show detail for one session.",
        build_argv=_argv_info,
    ),
    "messages": CommandSpec(
        name="messages",
        min_args=2,
        max_args=2,
        usage="/messages <endpoint> <session>",
        description="Read one session's conversation, bounded.",
        build_argv=_argv_messages,
    ),
    "logs": CommandSpec(
        name="logs",
        min_args=2,
        max_args=2,
        usage="/logs <endpoint> <session>",
        description="Show bounded session output.",
        build_argv=_argv_logs,
    ),
    "send": CommandSpec(
        name="send",
        min_args=3,
        max_args=-1,
        usage="/send <endpoint> <session> <text>",
        description="Send text to another session.",
        build_argv=_argv_send,
    ),
    "interrupt": CommandSpec(
        name="interrupt",
        min_args=2,
        max_args=2,
        usage="/interrupt <endpoint> <session>",
        description="Soft-interrupt a session; the session survives.",
        build_argv=_argv_interrupt,
    ),
    "resume": CommandSpec(
        name="resume",
        min_args=2,
        max_args=2,
        usage="/resume <endpoint> <session>",
        description="Resume a stopped session.",
        build_argv=_argv_resume,
    ),
    "result": CommandSpec(
        name="result",
        min_args=1,
        max_args=1,
        usage="/result <command-id>",
        description="Show the durable result of a submitted cluster command.",
        build_argv=_argv_status,
    ),
    "status": CommandSpec(
        name="status",
        min_args=0,
        max_args=0,
        usage="/status",
        description="Show the state of the agent this listener launched.",
        build_argv=None,
        kind=KIND_LOCAL,
    ),
    "sessions": CommandSpec(
        name="sessions",
        min_args=0,
        max_args=0,
        usage="/sessions",
        description="Show the most recent agent sessions this bridge launched.",
        build_argv=None,
        kind=KIND_LOCAL,
    ),
    "who": CommandSpec(
        name="who",
        min_args=0,
        max_args=0,
        usage="/who",
        description="Show this machine and its failover role (primary/secondary).",
        build_argv=None,
        kind=KIND_LOCAL,
    ),
    "load": CommandSpec(
        name="load",
        min_args=0,
        max_args=0,
        usage="/load",
        description="Show this machine's load: CPU, memory, swap, disk, pressure.",
        build_argv=None,
        kind=KIND_LOCAL,
    ),
    "stop": CommandSpec(
        name="stop",
        min_args=1,
        max_args=1,
        usage="/stop <session>",
        description="Stop a session. Destructive: needs a confirmation code.",
        build_argv=_argv_stop,
        kind=KIND_DESTRUCTIVE,
    ),
    "clean": CommandSpec(
        name="clean",
        min_args=1,
        max_args=1,
        usage="/clean <session>",
        description="Delete a session's expired artifacts. Destructive: needs a confirmation code.",
        build_argv=_argv_clean,
        kind=KIND_DESTRUCTIVE,
    ),
    "confirm": CommandSpec(
        name="confirm",
        min_args=1,
        max_args=1,
        usage="/confirm <code>",
        description="Confirm a pending destructive command.",
        build_argv=None,
        kind=KIND_LOCAL,
    ),
    "ac": CommandSpec(
        name="ac",
        min_args=1,
        max_args=-1,
        usage="/ac <command>",
        description=(
            "Type a command into the persistent Agent Cluster terminal and "
            "return its visible output."
        ),
        build_argv=None,
        kind=KIND_TERMINAL,
        # The REPL receives the operator's text verbatim, so the tail is kept
        # exactly as typed instead of being re-tokenised into argv.
        keeps_raw_tail=True,
    ),
    "exit": CommandSpec(
        name="exit",
        min_args=0,
        max_args=0,
        usage="/exit",
        description="Send /exit verbatim to the agent; the agent handles it.",
        build_argv=None,
        kind=KIND_PASSTHROUGH,
    ),
}


def is_command(text: str) -> bool:
    """Report whether a message is a slash command.

    Only a leading `/` after leading whitespace counts. A message that merely
    contains a slash later is ordinary text, so a path in the middle of a
    sentence is still delivered to the agent.

    Args:
        text (str): The inbound message text.

    Returns:
        bool: True when the message must be dispatched as a command.
    """
    if not isinstance(text, str):
        return False
    return text.lstrip().startswith(SLASH_PREFIX)


def parse_command(text: str) -> ParsedCommand:
    """Split a slash command into a validated name and arguments.

    A command whose spec sets `keeps_raw_tail` also carries the original text
    after its name. That text is never re-tokenised, because the terminal
    boundary must receive exactly what the operator typed: splitting it would
    collapse repeated spaces, drop quoting, and mangle a `!` payload.

    Args:
        text (str): The inbound message text, including the leading slash.

    Returns:
        ParsedCommand: The validated command.

    Raises:
        CommandError: When the command is unknown, bare, or has the wrong
            number of arguments.
    """
    stripped = text.lstrip()
    if not stripped.startswith(SLASH_PREFIX):
        raise CommandError("not a command")

    body = stripped[len(SLASH_PREFIX):]
    words = body.split()
    if not words:
        raise CommandError(
            "A bare `/` is not a command. Send /help to list the commands."
        )

    name = words[0].lower()
    spec = REGISTRY.get(name)
    if spec is None:
        raise CommandError(
            f"Unknown command `/{words[0]}`. Send /help to list the commands."
        )

    args = tuple(words[1:])
    if len(args) < spec.min_args:
        raise CommandError(f"Usage: {spec.usage}")
    if spec.max_args >= 0 and len(args) > spec.max_args:
        raise CommandError(f"Usage: {spec.usage}")

    raw_tail = ""
    if spec.keeps_raw_tail:
        # Only the separator between the name and the payload is removed. The
        # payload itself, including its internal spacing, is preserved.
        raw_tail = body[len(words[0]):].lstrip()

    return ParsedCommand(name=name, args=args, raw_tail=raw_tail)


def build_argv(parsed: ParsedCommand) -> list[str]:
    """Build the cluster argv tail for a parsed command.

    Args:
        parsed (ParsedCommand): A command returned by `parse_command`.

    Returns:
        list[str]: The argv tail after the binary path.

    Raises:
        CommandError: When the command has no cluster equivalent, such as
            `/help`, which the bridge answers itself.
    """
    spec = REGISTRY[parsed.name]
    if spec.build_argv is None:
        raise CommandError(f"/{parsed.name} is answered by the bridge itself")
    return spec.build_argv(parsed.args)


def help_text() -> str:
    """Render the command list shown by `/help`.

    The text is hand-written from the registry, never generated from the
    cluster's own help, so it cannot advertise a command the bridge does not
    implement.

    Returns:
        str: One line per supported command.
    """
    lines = ["Supported commands:"]
    for spec in REGISTRY.values():
        lines.append(f"{spec.usage} - {spec.description}")
    lines.append(
        "A message starting with `/` is always a command; an unknown command "
        "is an error and is never sent to the agent."
    )
    return "\n".join(lines)


def _kill_process_group(process: subprocess.Popen) -> None:
    """Kill a timed-out subprocess together with its whole process group.

    Killing only the direct child would leave a wrapper's real work running as
    an orphan, still consuming CPU after the bridge gave up on it.

    Args:
        process (subprocess.Popen): The process that exceeded its timeout.
    """
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        # The group is already gone, or the platform has no process groups.
        try:
            process.kill()
        except OSError:
            pass


def run_cluster_command(
    argv: list[str],
    binary_path: str,
    timeout_s: float,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    cap_output: bool = True,
) -> CliResult:
    """Run one cluster subcommand with a bounded timeout and bounded output.

    The argv array is passed straight to the operating system with
    `shell=False`, so shell metacharacters in a chat message stay literal.

    `cap_output` exists because a machine-readable document must never be
    truncated before it is parsed. A capped JSON document is invalid JSON, so a
    rendered command asks for the raw text and caps the rendered reply instead.
    A pass-through command keeps the cap here, because its text is the reply.

    Args:
        argv (list[str]): The argv tail after the binary path.
        binary_path (str): Absolute path of the cluster CLI.
        timeout_s (float): Maximum seconds to wait before killing the group.
        max_output_chars (int): Cap applied to the output when `cap_output` is
            True, and the ceiling applied to a raw document otherwise.
        cap_output (bool): Whether to truncate the output here. False keeps the
            document intact for a caller that parses it.

    Returns:
        CliResult: The classified outcome, never an exception.
    """
    command = [binary_path, *argv]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=True,
        )
    except FileNotFoundError:
        return CliResult(
            ok=False,
            error=f"cluster CLI not found at {binary_path}",
            missing_binary=True,
        )
    except OSError as error:
        return CliResult(
            ok=False,
            error=f"could not start cluster CLI: {error}",
            missing_binary=True,
        )

    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_process_group(process)
        try:
            process.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        return CliResult(
            ok=False,
            error=f"cluster CLI did not answer within {timeout_s:g}s",
            timed_out=True,
        )

    output = _bounded(stdout or "", max_output_chars, cap_output)
    if process.returncode != 0:
        detail = (stderr or "").strip() or (stdout or "").strip()
        return CliResult(
            ok=False,
            output=output,
            error=detail or f"cluster CLI exited {process.returncode}",
            exit_code=process.returncode,
        )

    return CliResult(ok=True, output=output, exit_code=0)


def _bounded(text: str, max_chars: int, cap_output: bool) -> str:
    """Apply the reply cap, or a much larger ceiling for a parsed document.

    A document that will be parsed must arrive whole, but a runaway CLI must
    still not hand the bridge an unbounded string. The ceiling is therefore far
    above any real listing and far below a memory problem.

    Args:
        text (str): The raw stdout.
        max_chars (int): The reply cap used when `cap_output` is True.
        cap_output (bool): Whether this text is the reply itself.

    Returns:
        str: The text, possibly truncated.
    """
    if cap_output:
        return _cap(text, max_chars)
    ceiling = max(max_chars, RAW_DOCUMENT_MAX_CHARS)
    return _cap(text, ceiling)


def _cap(text: str, max_chars: int) -> str:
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


def render_result(
    parsed: ParsedCommand,
    result: CliResult,
    now_ms: int,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> str:
    """Render one command outcome as WeChat text.

    A failure is always rendered as a failure. It is never softened into a
    success-looking message, because the operator acts on this text.

    A rendered command consumes the CLI's documented JSON document and builds a
    phone-friendly reply from it. A malformed document is a failure, never a
    raw forward: the operator would otherwise read a truncated JSON fragment as
    if it were an answer.

    Args:
        parsed (ParsedCommand): The command that ran.
        result (CliResult): The classified outcome.
        now_ms (int): The current time in epoch milliseconds, passed to the
            renderer so relative freshness can be expressed.
        max_output_chars (int): Cap applied to the rendered reply.

    Returns:
        str: Plain text suitable for the WeChat text item.
    """
    if not result.ok:
        return f"/{parsed.name} failed: {result.error}"
    body = (result.output or "").strip()
    if not body:
        return f"/{parsed.name} returned no output."

    spec = REGISTRY[parsed.name]
    if spec.render is None:
        return body

    try:
        document = parse_json_document(body)
        rendered = spec.render(document, now_ms)
    except CommandError as error:
        return f"/{parsed.name} failed: {error}"
    return _cap(rendered, max_output_chars)
