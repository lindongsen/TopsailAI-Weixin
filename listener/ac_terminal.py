'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-27
Purpose: Drive one persistent Agent Cluster REPL inside tmux for `/ac`.

The operator wants the interactive `topsailai2 -i` console available from
WeChat, with its scope preserved between messages. A REPL keeps state that a
one-shot subprocess cannot: the selected endpoint, the selected session, and the
row numbers of the last rendered table. That state is the whole value of this
feature, so the terminal must survive between messages and across a listener
restart.

Four measured facts shape this module:

1. `topsailai2 -i` refuses piped stdin, so it needs a real terminal. tmux
   provides one.
2. The prompt is scope dependent: `workspace>`, `endpoint[<host>/<id>]>`,
   `session[<host>/<wa-id>]>`. Matching one literal would hang on the others, so
   a prompt is recognised as the last non-blank line ending in `>`.
3. A confirmation question uses a different prompt, `answer>`. It is not a
   finished command, so it is reported separately and every other command is
   refused until it is answered. Otherwise the next message would be consumed as
   the answer to a question the operator never saw.
4. `send-keys <text>` interprets words such as `Enter` and `C-c` as key names, so
   the text is sent with `-l` (literal) and the newline is a separate `Enter`.

The tmux socket is explicit and lives beside the bridge state. The service
shares the host `/tmp` (`PrivateTmp=no`), so the default `/tmp/tmux-*` socket is
shared with every other tmux server on the host and a second server would
silently appear. An explicit socket keeps the `/ac` terminal a stable identity
across a restart.

Liveness is decided from a public tmux query, never from the state file. The file
is a diagnostic record: a query that fails or times out is reported as unknown
and never authorises a replacement session.
'''

import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass

from ac_pane import (
    CONFIRM_PROMPT,
    SETTLED_PROMPT_PATTERN,
    cap as _cap,
    extract_output as _extract_output,
    last_prompt as _last_prompt,
)

DEFAULT_CLI_NAME = "topsailai2"
DEFAULT_TMUX_NAME = "tmux"
DEFAULT_SESSION_NAME = "topsailai-weixin-ac"
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_MAX_OUTPUT_CHARS = 3500
DEFAULT_HISTORY_LIMIT = 2000

# A narrow pane truncates table cells, so the pane is created wide. The height
# only affects how much is visible at once; the full history is captured.
PANE_WIDTH = 200
PANE_HEIGHT = 50

# Answers accepted while a confirmation question is pending. Anything else is
# refused, because the REPL would read it as the answer.
CONFIRM_ANSWERS = ("y", "yes", "n", "no")

# The REPL documents `empty/cancel` as the way out of an interactive step, so
# this token is sent as the operator's explicit request to leave one.
CANCEL_TOKEN = "cancel"

# tmux reports a missing server or session on stderr. These are the only
# spellings treated as proof of absence; every other failure is uncertainty.
ABSENT_MARKERS = (
    "no server running",
    "can't find session",
    "no such file or directory",
    "error connecting to",
)

STATE_ALIVE = "alive"
STATE_ABSENT = "absent"
STATE_UNKNOWN = "unknown"

# Terminal states recorded in the state file.
TERMINAL_READY = "ready"
TERMINAL_BUSY = "busy"
TERMINAL_AWAITING_CONFIRMATION = "awaiting_confirmation"
TERMINAL_INTERACTIVE = "interactive"
TERMINAL_UNKNOWN = "unknown"


class AcError(Exception):
    """A terminal operation that cannot be honoured, with readable text."""


@dataclass(frozen=True)
class AcResult:
    """Outcome of one `/ac` command.

    The failure shapes are kept apart because they need different operator
    advice: a timeout means the REPL is still working, an unknown state means the
    bridge could not observe the terminal, and a refusal means nothing ran.
    """

    ok: bool
    output: str = ""
    error: str = ""
    terminal_state: str = TERMINAL_READY
    timed_out: bool = False
    awaiting_confirmation: bool = False
    created: bool = False


# Standard system directories, searched when the process PATH does not contain
# them. The service PATH is deliberately minimal and a login profile is not
# guaranteed to add the sbin directories, so a command installed in
# /usr/local/sbin would otherwise be undiscoverable even though it is present.
# These are the conventional POSIX locations, not a path to one program.
SYSTEM_PATH_DIRS = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)


def resolve_executable(name: str, log=None) -> str:
    """Resolve a command name to an absolute executable path.

    The service PATH is minimal, so a bare name is not enough. Four steps are
    tried in order. The standard system directories are searched before a login
    shell, because that search is deterministic and fast, while a login shell
    depends on a profile that may not add the sbin directories at all. No
    absolute path to a specific program is hardcoded, and no different program is
    substituted when the named one is missing.

    Args:
        name (str): A command name, or a path containing a separator.
        log (optional): Bounded log sink exposing write(text).

    Returns:
        str: The absolute path of the executable.

    Raises:
        AcError: When the command cannot be found or is not executable.
    """
    wanted = (name or "").strip()
    if not wanted:
        raise AcError("no command name was configured")

    if os.sep in wanted:
        absolute = os.path.abspath(wanted)
        if os.path.isfile(absolute) and os.access(absolute, os.X_OK):
            return absolute
        raise AcError(f"configured command is not executable: {absolute}")

    found = shutil.which(wanted)
    if found:
        return os.path.abspath(found)

    # The process PATH omits the sbin directories, so the conventional system
    # locations are searched explicitly before giving up.
    augmented = os.pathsep.join(
        [os.environ.get("PATH", "")] + [entry for entry in SYSTEM_PATH_DIRS]
    )
    found = shutil.which(wanted, path=augmented)
    if found:
        return os.path.abspath(found)

    # A login shell reads the profile that may add the installation directory,
    # which the systemd PATH does not contain. The name is quoted so a configured
    # value can never be read as shell syntax.
    try:
        completed = subprocess.run(
            ["bash", "-lc", f"command -v {shlex.quote(wanted)}"],
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        if log is not None:
            log.write(f"ac: login-shell lookup for {wanted} failed: {error}")
        completed = None

    if completed is not None and completed.returncode == 0:
        candidate = (completed.stdout or "").strip().splitlines()
        if candidate:
            path = candidate[0].strip()
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return os.path.abspath(path)

    searched = os.environ.get("PATH", "")
    raise AcError(
        f"command `{wanted}` was not found. It is not on PATH ({searched}), not in "
        f"the standard system directories ({', '.join(SYSTEM_PATH_DIRS)}), and a "
        "login shell could not resolve it either. Set the matching "
        "TOPSAILAI_WEIXIN_AC_* variable to an absolute path."
    )

class AcTerminal:
    """One persistent Agent Cluster REPL inside a dedicated tmux server."""

    def __init__(
        self,
        cli_path: str,
        tmux_path: str,
        socket_path: str,
        state_path: str,
        session_name: str = DEFAULT_SESSION_NAME,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        history_limit: int = DEFAULT_HISTORY_LIMIT,
        log=None,
    ) -> None:
        """Store the resolved boundary and the durable state location.

        Args:
            cli_path (str): Absolute path of the REPL binary.
            tmux_path (str): Absolute path of tmux.
            socket_path (str): Absolute path of the dedicated tmux socket.
            state_path (str): Absolute path of the JSON state record.
            session_name (str): tmux session name.
            timeout_s (float): Per-command completion budget in seconds.
            max_output_chars (int): Cap applied to the returned visible text.
            history_limit (int): tmux scrollback bound.
            log (optional): Bounded log sink exposing write(text).
        """
        self._cli_path = cli_path
        self._tmux_path = tmux_path
        self._socket_path = socket_path
        self._state_path = state_path
        self._session_name = session_name
        self._timeout_s = timeout_s
        self._max_output_chars = max_output_chars
        self._history_limit = history_limit
        self._log = log

    def _write_log(self, text: str) -> None:
        """Write one diagnostic line when a log sink exists.

        Args:
            text (str): The message to record.
        """
        if self._log is not None:
            self._log.write(text)

    def _tmux(self, args: list[str], timeout_s: float = 10.0):
        """Run one tmux subcommand against the dedicated socket.

        The argv array is passed with `shell=False`, so a command text can never
        be interpreted by a shell.

        Args:
            args (list[str]): The tmux arguments after the socket option.
            timeout_s (float): Maximum seconds to wait.

        Returns:
            tuple[int, str, str]: Exit code, stdout, and stderr. A timeout is
                reported as exit code -1 with the reason on stderr.
        """
        command = [self._tmux_path, "-S", self._socket_path, *args]
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
                start_new_session=True,
            )
        except OSError as error:
            return -1, "", f"could not start tmux: {error}"

        try:
            stdout, stderr = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            # Killing only the direct child would leave tmux's real work running.
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.communicate(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            return -1, "", f"tmux did not answer within {timeout_s:g}s"

        return process.returncode, stdout or "", stderr or ""

    def observe(self) -> str:
        """Report whether the terminal session is alive.

        Only a recognised absence message proves the session is gone. Any other
        failure is uncertainty, because a query that did not answer is not
        evidence that nothing is running.

        Returns:
            str: `alive`, `absent`, or `unknown`.
        """
        code, _, stderr = self._tmux(
            ["has-session", "-t", self._session_name], timeout_s=10.0
        )
        if code == 0:
            return STATE_ALIVE
        detail = (stderr or "").strip().lower()
        if any(marker in detail for marker in ABSENT_MARKERS):
            return STATE_ABSENT
        self._write_log(
            f"ac: tmux has-session failed with code {code}: {(stderr or '').strip()}"
        )
        return STATE_UNKNOWN

    def _create(self) -> None:
        """Create the tmux session and start the REPL inside it.

        Raises:
            AcError: When tmux refuses to create the session.
        """
        code, _, stderr = self._tmux(
            [
                "new-session",
                "-d",
                "-s",
                self._session_name,
                "-x",
                str(PANE_WIDTH),
                "-y",
                str(PANE_HEIGHT),
                self._cli_path,
                "-i",
            ],
            timeout_s=15.0,
        )
        if code != 0:
            raise AcError(f"could not start the terminal: {(stderr or '').strip()}")

        # The socket is dedicated to this feature, so a global option is safe and
        # keeps the scrollback bounded instead of growing without limit.
        self._tmux(
            ["set-option", "-g", "history-limit", str(self._history_limit)],
            timeout_s=10.0,
        )
        self._write_log(f"ac: created tmux session {self._session_name}")

    def _capture(self) -> str:
        """Capture the whole pane history with soft wraps rejoined.

        Returns:
            str: The captured text, or an empty string when the capture failed.
        """
        code, stdout, stderr = self._tmux(
            ["capture-pane", "-p", "-J", "-t", self._session_name, "-S", "-"],
            timeout_s=10.0,
        )
        if code != 0:
            self._write_log(
                f"ac: capture-pane failed with code {code}: {(stderr or '').strip()}"
            )
            return ""
        return stdout or ""

    def _wait_for_prompt(self, deadline: float, baseline: str = "") -> str:
        """Poll the pane until it shows a prompt that is not the stale one.

        A prompt alone is not proof that the command finished: the pane still
        shows the previous prompt until the REPL echoes the typed line. Accepting
        that stale prompt would report a running command as complete and let the
        next message be typed into it, so the capture must also differ from the
        baseline taken before the command was sent.

        Args:
            deadline (float): Monotonic time after which polling stops.
            baseline (str): The capture taken before the command was sent.

        Returns:
            str: The prompt line, or an empty string on timeout.
        """
        while time.monotonic() < deadline:
            captured = self._capture()
            if captured and captured != baseline:
                prompt = _last_prompt(captured)
                if prompt:
                    return prompt
            time.sleep(0.25)
        return ""

    def ensure(self) -> tuple[str, bool]:
        """Make sure the terminal exists, creating it only after proven absence.

        Args:
            None.

        Returns:
            tuple[str, bool]: The observed state and whether a session was
                created.

        Raises:
            AcError: When the session must be created but creation fails, or the
                REPL does not reach a prompt.
        """
        state = self.observe()
        if state == STATE_ALIVE:
            return STATE_ALIVE, False
        if state == STATE_UNKNOWN:
            return STATE_UNKNOWN, False

        self._create()
        deadline = time.monotonic() + self._timeout_s
        prompt = self._wait_for_prompt(deadline)
        if not prompt:
            raise AcError(
                "the terminal started but did not reach a prompt within "
                f"{self._timeout_s:g}s"
            )
        self._record(TERMINAL_READY, prompt=prompt)
        return STATE_ALIVE, True

    def _send(self, text: str) -> None:
        """Type one line literally and submit it.

        `send-keys` without `-l` treats words such as `Enter` and `C-c` as key
        names, so the text is sent literally and the newline is a separate key.

        Args:
            text (str): The exact text to type.

        Raises:
            AcError: When tmux refuses either step.
        """
        code, _, stderr = self._tmux(
            ["send-keys", "-l", "-t", self._session_name, "--", text],
            timeout_s=10.0,
        )
        if code != 0:
            raise AcError(f"could not type into the terminal: {(stderr or '').strip()}")

        code, _, stderr = self._tmux(
            ["send-keys", "-t", self._session_name, "Enter"], timeout_s=10.0
        )
        if code != 0:
            raise AcError(f"could not submit the command: {(stderr or '').strip()}")

    def _extract(self, before: str, after: str, text: str) -> str:
        """Return the visible output produced by one command.

        Args:
            before (str): The capture taken before the command was sent.
            after (str): The capture taken after the command finished.
            text (str): The command text that was typed.

        Returns:
            str: The output lines, without the echo and without the prompt.
        """
        return _extract_output(before, after, text)

    def run(self, text: str) -> AcResult:
        """Type one command into the terminal and return its visible output.

        Args:
            text (str): The raw command text from the `/ac` message.

        Returns:
            AcResult: The classified outcome, never an exception.
        """
        command = (text or "").rstrip("\r\n")
        if not command.strip():
            return AcResult(
                ok=False,
                error="Usage: /ac <command>. Send /ac help to see the commands.",
            )

        recorded = self._read_state()
        recorded_state = recorded.get("state")
        answer = command.strip().lower()

        if recorded_state == TERMINAL_AWAITING_CONFIRMATION:
            if answer not in CONFIRM_ANSWERS:
                return AcResult(
                    ok=False,
                    error=(
                        "The terminal is waiting for a confirmation answer. "
                        "Reply /ac y or /ac n before sending another command."
                    ),
                    terminal_state=TERMINAL_AWAITING_CONFIRMATION,
                    awaiting_confirmation=True,
                )

        if recorded_state == TERMINAL_INTERACTIVE:
            # An interactive step reads the next line as its answer, so only the
            # documented cancel token is forwarded. Any other text would be
            # consumed as an endpoint, a folder, or another prompt answer.
            if answer != CANCEL_TOKEN:
                return AcResult(
                    ok=False,
                    error=(
                        "The terminal is inside an interactive step and would read "
                        "the next line as its answer. Reply /ac cancel to leave it."
                    ),
                    terminal_state=TERMINAL_INTERACTIVE,
                )

        try:
            state, created = self.ensure()
        except AcError as error:
            self._record(TERMINAL_UNKNOWN, error=str(error))
            return AcResult(ok=False, error=str(error), terminal_state=TERMINAL_UNKNOWN)

        if state == STATE_UNKNOWN:
            return AcResult(
                ok=False,
                error=(
                    "The terminal state is unknown, so no command was sent and no "
                    "replacement was started. Try again shortly."
                ),
                terminal_state=TERMINAL_UNKNOWN,
            )

        before = self._capture()
        try:
            self._send(command)
        except AcError as error:
            self._record(TERMINAL_UNKNOWN, error=str(error))
            return AcResult(
                ok=False, error=str(error), terminal_state=TERMINAL_UNKNOWN, created=created
            )

        self._record(TERMINAL_BUSY, command=command)
        deadline = time.monotonic() + self._timeout_s
        prompt = self._wait_for_prompt(deadline, baseline=before)
        if not prompt:
            self._record(TERMINAL_BUSY, command=command, error="timed out")
            return AcResult(
                ok=False,
                error=(
                    f"The terminal did not return to a prompt within "
                    f"{self._timeout_s:g}s. The command may still be running, so "
                    "the next /ac is not sent automatically."
                ),
                terminal_state=TERMINAL_BUSY,
                timed_out=True,
                created=created,
            )

        after = self._capture()
        output = _cap(self._extract(before, after, command), self._max_output_chars)

        if prompt == CONFIRM_PROMPT:
            self._record(TERMINAL_AWAITING_CONFIRMATION, command=command, prompt=prompt)
            body = output or "The terminal is waiting for a confirmation answer."
            return AcResult(
                ok=True,
                output=(
                    f"{body}\n\nReply /ac y to confirm or /ac n to cancel. "
                    "No other /ac command is accepted until you answer."
                ),
                terminal_state=TERMINAL_AWAITING_CONFIRMATION,
                awaiting_confirmation=True,
                created=created,
            )

        if not SETTLED_PROMPT_PATTERN.match(prompt):
            # `start` asks for an endpoint, then a folder. Reporting this as a
            # finished command would let the next message be swallowed as that
            # answer, so it is recorded as an interactive step instead.
            self._record(TERMINAL_INTERACTIVE, command=command, prompt=prompt)
            body = output or "The terminal is waiting for input."
            return AcResult(
                ok=True,
                output=(
                    f"{body}\n\nThe terminal is inside an interactive step "
                    f"({prompt}). Reply /ac cancel to leave it. No other /ac "
                    "command is accepted until you do."
                ),
                terminal_state=TERMINAL_INTERACTIVE,
                created=created,
            )

        self._record(TERMINAL_READY, command=command, prompt=prompt)
        if not output:
            return AcResult(
                ok=True,
                output=f"The command completed with no output. Prompt: {prompt}",
                terminal_state=TERMINAL_READY,
                created=created,
            )
        return AcResult(
            ok=True, output=output, terminal_state=TERMINAL_READY, created=created
        )

    def _read_state(self) -> dict:
        """Read the durable state record.

        A missing or malformed record is treated as empty, because the record is
        a diagnostic and must never fail a command.

        Returns:
            dict: The recorded fields, or an empty mapping.
        """
        try:
            with open(self._state_path, "r", encoding="utf-8") as handle:
                document = json.load(handle)
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    def _record(self, state: str, **fields) -> None:
        """Write the durable state record atomically and owner-only.

        Args:
            state (str): The terminal state to record.
            **fields: Additional fields to store, such as the last command.
        """
        now_ms = int(time.time() * 1000)
        document = self._read_state()
        document.update(
            {
                "socket_path": self._socket_path,
                "session_name": self._session_name,
                "state": state,
                "last_observed_at_ms": now_ms,
            }
        )
        if state == TERMINAL_BUSY:
            document["last_command_started_at_ms"] = now_ms
        if state in (TERMINAL_READY, TERMINAL_AWAITING_CONFIRMATION, TERMINAL_INTERACTIVE):
            document["last_command_finished_at_ms"] = now_ms
        document.update({key: value for key, value in fields.items() if value is not None})

        directory = os.path.dirname(self._state_path) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".ac.session.",
                suffix=".tmp",
                delete=False,
            )
            try:
                json.dump(document, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                handle.close()
            os.chmod(handle.name, 0o600)
            os.replace(handle.name, self._state_path)
        except OSError as error:
            # The record is a diagnostic. A failed write is logged and never
            # turns a completed command into a failure.
            self._write_log(f"ac: could not write state record: {error}")
