'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Turn one inbound WeChat message into a command reply or agent input.

This is the single decision point for the slash-command feature. It answers one
question per message: is this a command, and if so what should be sent back?

Three rules are structural:

1. A message that starts with `/` is ALWAYS a command. When it cannot be parsed
   the operator gets an error and the text is never delivered to the agent, which
   is the operator's explicit requirement.
2. A destructive command never runs on the first message. It resolves the exact
   target, mints a code, and runs nothing until the code comes back.
3. A destructive command is reported as done only when its receipt proves the
   effect landed, never because the process exited zero.

The cluster subprocess is blocking, so it runs in a worker thread. A hung CLI
must not stall the long poll that keeps the conversation alive.
'''

import asyncio

from command_errors import CommandError
from confirmations import (
    ConfirmationError,
    ConfirmationStore,
    looks_like_code,
)
from destructive_commands import (
    parse_json_document,
    receipt_verdict,
    render_confirmation,
    render_receipt,
    resolve_session,
)
from slash_commands import (
    CONFIRM_COMMAND,
    DEFAULT_MAX_OUTPUT_CHARS,
    KIND_DESTRUCTIVE,
    KIND_LOCAL,
    KIND_PASSTHROUGH,
    KIND_TERMINAL,
    REGISTRY,
    build_argv,
    help_text,
    is_command,
    parse_command,
    render_result,
    run_cluster_command,
)

# The listing used to resolve a destructive target. `--json` is required because
# the resolver needs the resource id and the generation, which the table hides.
LIST_ARGV = ["list", "--json"]


class CommandDispatcher:
    """Answer slash commands and confirmation codes for one conversation."""

    def __init__(
        self,
        binary_path: str,
        timeout_s: float,
        confirmations: ConfirmationStore,
        status_provider=None,
        sessions_provider=None,
        terminal_provider=None,
        who_provider=None,
        load_provider=None,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        ttl_s: float = 120.0,
    ) -> None:
        """Store the cluster boundary and the confirmation state.

        Args:
            binary_path (str): Absolute path of the Agent Cluster CLI.
            timeout_s (float): Per-command timeout in seconds.
            confirmations (ConfirmationStore): Shared pending-code store.
            status_provider (callable, optional): Async callable returning the
                `/status` reply text. Injected so this module never imports the
                listener or the agent supervisor.
            sessions_provider (callable, optional): Async callable returning the
                `/sessions` reply text. Injected for the same reason.
            terminal_provider (callable, optional): Async callable taking the raw
                `/ac` tail and returning the reply text. Injected so this module
                never imports the terminal driver, and so the single-command
                serialisation lives with the terminal it protects.
            who_provider (callable, optional): Async callable returning the
                `/who` reply text. Injected so this module never reads the host
                or the failover configuration itself.
            load_provider (callable, optional): Async callable returning the
                `/load` reply text. Injected so this module never reads the
                host's kernel counters itself.
            max_output_chars (int): Cap applied to rendered cluster output.
            ttl_s (float): Lifetime of a minted code, for the reply text.
        """
        self._binary_path = binary_path
        self._timeout_s = timeout_s
        self._confirmations = confirmations
        self._status_provider = status_provider
        self._sessions_provider = sessions_provider
        self._terminal_provider = terminal_provider
        self._who_provider = who_provider
        self._load_provider = load_provider
        self._max_output_chars = max_output_chars
        self._ttl_s = ttl_s

    async def handle(self, sender: str, text: str, now_ms: int) -> str | None:
        """Decide what one inbound message means.

        Args:
            sender (str): The WeChat user id, used to bind confirmations.
            text (str): The inbound message text.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            str | None: The reply text, or None when the message is ordinary
                agent input and must be delivered as before.
        """
        if not is_command(text):
            if self._confirmations.peek(sender) is not None and looks_like_code(text):
                return await self._confirm(sender, text.strip(), now_ms)
            return None

        try:
            parsed = parse_command(text)
            spec = REGISTRY[parsed.name]
            if spec.kind == KIND_LOCAL:
                return await self._local(parsed, sender, now_ms)
            if spec.kind == KIND_DESTRUCTIVE:
                return await self._request_confirmation(parsed, sender, now_ms)
            if spec.kind == KIND_TERMINAL:
                return await self._terminal(parsed, sender)
            if spec.kind == KIND_PASSTHROUGH:
                # A passthrough command is delivered verbatim to the agent:
                # the dispatcher answers nothing, so the message flows through
                # the ordinary delivery path and the agent decides what the
                # text means.
                return None
            return await self._run_cluster(parsed, now_ms)
        except CommandError as error:
            # An unknown or malformed command is an error, never agent input.
            # The whole dispatch is covered, not only parsing: a command that
            # fails later must still answer the operator instead of vanishing
            # silently, because a silent drop looks like the agent ignoring them.
            return str(error)

    async def _local(self, parsed, sender: str, now_ms: int) -> str:
        """Answer a command the bridge handles itself.

        Args:
            parsed: The parsed command.
            sender (str): The WeChat user id.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            str: The reply text.
        """
        if parsed.name == "help":
            return help_text()
        if parsed.name == CONFIRM_COMMAND:
            return await self._confirm(sender, parsed.args[0], now_ms)
        if parsed.name == "status":
            return await self._status()
        if parsed.name == "sessions":
            return await self._sessions()
        if parsed.name == "who":
            return await self._who()
        if parsed.name == "load":
            return await self._load()
        # A local command with no handler is a programming defect, not operator
        # input, so it is reported rather than silently answered with nothing.
        return f"/{parsed.name} is not implemented by this bridge."

    async def _status(self) -> str:
        """Render the state of the agent this listener launched.

        Returns:
            str: The reply text.
        """
        if self._status_provider is None:
            return "Agent status is unavailable: this bridge has no status source."
        return await self._status_provider()

    async def _sessions(self) -> str:
        """Render the recent sessions this bridge launched.

        Returns:
            str: The reply text.
        """
        if self._sessions_provider is None:
            return "Session history is unavailable: this bridge has no history source."
        return await self._sessions_provider()

    async def _who(self) -> str:
        """Render which machine this bridge runs on and which role it holds.

        Returns:
            str: The reply text.
        """
        if self._who_provider is None:
            return "Host identity is unavailable: this bridge has no host source."
        return await self._who_provider()

    async def _load(self) -> str:
        """Render the load of the machine this bridge runs on.

        Returns:
            str: The reply text.
        """
        if self._load_provider is None:
            return "Host load is unavailable: this bridge has no load source."
        return await self._load_provider()

    async def _terminal(self, parsed, sender: str) -> str:
        """Type one raw command into the persistent terminal.

        The raw tail is forwarded unchanged, because the REPL must receive
        exactly what the operator typed. The provider owns the single-command
        serialisation, so two messages can never interleave inside one pane.

        Args:
            parsed: The parsed `/ac` command.
            sender (str): The WeChat user id, used for status reporting.

        Returns:
            str: The reply text.
        """
        if self._terminal_provider is None:
            return (
                "The Agent Cluster terminal is unavailable: this bridge has no "
                "terminal driver."
            )
        return await self._terminal_provider(sender, parsed.raw_tail)

    async def _run_cluster(self, parsed, now_ms: int) -> str:
        """Run one read-only cluster subcommand and render its output.

        A rendered command consumes a JSON document, so the cap is applied to
        the rendered reply rather than to the raw document. Capping first would
        truncate the JSON and turn a valid listing into a parse failure.

        Args:
            parsed: The parsed command.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            str: The reply text.
        """
        argv = build_argv(parsed)
        rendered = REGISTRY[parsed.name].render is not None
        result = await asyncio.to_thread(
            run_cluster_command,
            argv,
            self._binary_path,
            self._timeout_s,
            self._max_output_chars,
            not rendered,
        )
        return render_result(parsed, result, now_ms, self._max_output_chars)

    async def _request_confirmation(self, parsed, sender: str, now_ms: int) -> str:
        """Resolve a destructive target and mint a code without running anything.

        Args:
            parsed: The parsed destructive command.
            sender (str): The WeChat user id.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            str: The reply text carrying the code and the exact target.
        """
        try:
            target = await self._resolve(parsed.args[0])
        except CommandError as error:
            return f"/{parsed.name} not started: {error}"

        pending = self._confirmations.mint(sender, parsed.name, target, now_ms)
        return render_confirmation(parsed.name, target, pending.code, self._ttl_s)

    async def _resolve(self, token: str):
        """Resolve one operator token to an exact cluster target.

        The listing is parsed, so it is requested uncapped: a truncated JSON
        document is invalid JSON, and a resolution failure would then look like
        a cluster fault instead of a cap.

        Args:
            token (str): The session token the operator typed.

        Returns:
            ConfirmationTarget: The single resolved target.

        Raises:
            CommandError: When the listing fails or the token is ambiguous.
        """
        result = await asyncio.to_thread(
            run_cluster_command,
            LIST_ARGV,
            self._binary_path,
            self._timeout_s,
            self._max_output_chars,
            False,
        )
        if not result.ok:
            raise CommandError(f"could not list sessions: {result.error}")
        return resolve_session(parse_json_document(result.output), token)

    async def _confirm(self, sender: str, code: str, now_ms: int) -> str:
        """Verify a code and run the destructive command it authorises.

        Args:
            sender (str): The WeChat user id that sent the code.
            code (str): The code the operator sent back.
            now_ms (int): The current time in epoch milliseconds.

        Returns:
            str: The reply text.
        """
        try:
            pending = self._confirmations.consume(sender, code, now_ms)
        except ConfirmationError as error:
            return str(error)

        spec = REGISTRY[pending.action]
        argv = spec.build_argv(
            (
                pending.target.endpoint_id,
                pending.target.resource_id,
                pending.target.generation,
            )
        )
        result = await asyncio.to_thread(
            run_cluster_command,
            argv,
            self._binary_path,
            self._timeout_s,
            self._max_output_chars,
            # The receipt is parsed, so it must arrive whole: a capped receipt
            # would be invalid JSON and a successful kill would be reported as
            # a failure, inviting a second destructive attempt.
            False,
        )
        if not result.ok:
            return render_receipt(pending.action, None, False, result.error)

        try:
            document = parse_json_document(result.output)
        except CommandError as error:
            return render_receipt(pending.action, None, False, str(error))

        ok, reason = receipt_verdict(document)
        return render_receipt(pending.action, document, ok, reason)
