'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Serve `/ac` by driving the persistent Agent Cluster terminal.

The dispatcher must not import the terminal driver, so this module is the seam
between them: it resolves the configured command names, serialises commands, and
renders the outcome as WeChat text.

Three rules are structural:

1. One command at a time. A REPL reads the next line as the answer to whatever it
   is currently doing, so two overlapping `/ac` messages would interleave inside
   one pane and the second would be consumed as the first one's answer.
2. A status line is reported before and after the work, because the operator
   cannot see the terminal and a silent wait looks like a dropped message.
3. A failure is rendered as a failure. A command that never ran must never look
   like a command that ran and produced nothing.
'''

import asyncio

from ac_terminal import (
    AcError,
    AcTerminal,
    TERMINAL_AWAITING_CONFIRMATION,
    TERMINAL_INTERACTIVE,
    TERMINAL_UNKNOWN,
    resolve_executable,
)


class AcCommandService:
    """Own the single `/ac` terminal and answer one command at a time."""

    def __init__(
        self,
        cli_name: str,
        tmux_name: str,
        socket_path: str,
        state_path: str,
        timeout_s: float,
        max_output_chars: int,
        history_limit: int,
        notify=None,
        log=None,
    ) -> None:
        """Store the boundary values and the reporting hooks.

        Args:
            cli_name (str): Configured command name or path for the REPL.
            tmux_name (str): Configured command name or path for tmux.
            socket_path (str): Absolute path of the dedicated tmux socket.
            state_path (str): Absolute path of the durable state record.
            timeout_s (float): Per-command completion budget in seconds.
            max_output_chars (int): Cap applied to the returned visible text.
            history_limit (int): tmux scrollback bound.
            notify (callable, optional): Callable taking (sender, text) that
                queues one status line for the conversation.
            log (optional): Bounded log sink exposing write(text).
        """
        self._cli_name = cli_name
        self._tmux_name = tmux_name
        self._socket_path = socket_path
        self._state_path = state_path
        self._timeout_s = timeout_s
        self._max_output_chars = max_output_chars
        self._history_limit = history_limit
        self._notify = notify
        self._log = log
        # One lock for the whole process: the pane is a single shared resource,
        # so serialisation belongs to the resource, not to the caller.
        self._lock = asyncio.Lock()
        self._terminal = None

    def _write_log(self, text: str) -> None:
        """Write one diagnostic line when a log sink exists.

        Args:
            text (str): The message to record.
        """
        if self._log is not None:
            self._log.write(text)

    def _report(self, sender: str, event: str, detail: str = "") -> None:
        """Queue one status line for the conversation that sent the command.

        Reporting is best effort: a failed status message must never turn a
        completed command into a failure.

        Args:
            sender (str): The WeChat user id.
            event (str): The progress event name.
            detail (str): Optional reason or identifier.
        """
        if self._notify is None or not sender:
            return
        try:
            self._notify(sender, event, detail)
        except Exception as error:  # noqa: BLE001 - reporting is best effort
            self._write_log(f"ac: could not queue status {event}: {error}")

    def _build(self) -> AcTerminal:
        """Resolve the configured commands and build the terminal driver.

        Resolution happens once and is cached, because a name that resolved
        before will resolve again, and repeating a login-shell lookup on every
        message would add latency to the conversation.

        Returns:
            AcTerminal: The driver bound to the resolved absolute paths.

        Raises:
            AcError: When a configured command cannot be resolved.
        """
        if self._terminal is not None:
            return self._terminal
        cli_path = resolve_executable(self._cli_name, log=self._log)
        tmux_path = resolve_executable(self._tmux_name, log=self._log)
        self._terminal = AcTerminal(
            cli_path=cli_path,
            tmux_path=tmux_path,
            socket_path=self._socket_path,
            state_path=self._state_path,
            timeout_s=self._timeout_s,
            max_output_chars=self._max_output_chars,
            history_limit=self._history_limit,
            log=self._log,
        )
        self._write_log(f"ac: resolved {self._cli_name} -> {cli_path}")
        return self._terminal

    async def run(self, sender: str, raw_tail: str) -> str:
        """Type one raw command into the terminal and render the outcome.

        Args:
            sender (str): The WeChat user id, used for status reporting.
            raw_tail (str): The operator's text, exactly as typed.

        Returns:
            str: The reply text, never an exception.
        """
        async with self._lock:
            self._report(sender, "ac_checking")
            try:
                terminal = self._build()
            except AcError as error:
                self._write_log(f"ac: command resolution failed: {error}")
                return f"/ac failed: {error}"

            self._report(sender, "ac_submitted")
            try:
                result = await asyncio.to_thread(terminal.run, raw_tail)
            except Exception as error:  # noqa: BLE001 - never lose the reply
                self._write_log(
                    f"ac: terminal run raised {type(error).__name__}: {error}"
                )
                return f"/ac failed: the terminal driver raised {type(error).__name__}."

            self._report_outcome(sender, result)
            return self._render(result)

    def _report_outcome(self, sender: str, result) -> None:
        """Report the terminal state after one command.

        Args:
            sender (str): The WeChat user id.
            result (AcResult): The classified outcome.
        """
        if result.created:
            self._report(sender, "ac_created")
        if result.timed_out:
            self._report(sender, "ac_timeout")
            return
        if result.terminal_state == TERMINAL_AWAITING_CONFIRMATION:
            self._report(sender, "ac_awaiting_confirmation")
            return
        if result.terminal_state == TERMINAL_INTERACTIVE:
            self._report(sender, "ac_interactive")
            return
        if result.terminal_state == TERMINAL_UNKNOWN:
            self._report(sender, "ac_unknown")
            return
        if result.ok:
            self._report(sender, "ac_completed")
        else:
            self._report(sender, "ac_failed", result.error)

    def _render(self, result) -> str:
        """Render one outcome as WeChat text.

        Args:
            result (AcResult): The classified outcome.

        Returns:
            str: Plain text suitable for the WeChat text item.
        """
        if not result.ok:
            return f"/ac failed: {result.error}"
        body = (result.output or "").strip()
        if not body:
            return "/ac returned no output."
        return body
