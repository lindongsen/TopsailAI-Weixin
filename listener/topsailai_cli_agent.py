'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Operate one TopsailAI agent exclusively through the public CLI.
'''

import asyncio
import json
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Callable

#: Graceful-stop outcomes. A refusal because the agent is mid-task is a state
#: answer, not a command failure, so it is kept apart from a real failure.
_STOP_STOPPED = "stopped"
_STOP_BUSY = "busy"
_STOP_FAILED = "failed"

#: CLI refusal codes that prove the agent is mid-task. `workspace kill
#: --graceful` refuses before delivering anything in these cases, so the agent
#: is alive and working; signalling it would destroy that work.
BUSY_REFUSAL_CODES = frozenset(
    {
        "graceful_agent_not_waiting",
        "graceful_session_busy",
        "graceful_status_unavailable",
    }
)


@dataclass
class CliAgentConfig:
    """Configuration for the public-CLI agent boundary."""

    workspace: str
    target_path: str
    ready_timeout_s: float
    command_timeout_s: float
    restart_backoff_s: float
    graceful_wait_s: float = 10.0
    graceful_poll_s: float = 0.5
    command: str = "topsailai"
    # Empty means "no opinion": the flag is omitted and the launcher resolves
    # the driver from the agent workspace settings. A non-empty value is an
    # explicit override that outranks that configuration.
    driver: str = ""


@dataclass
class AgentTarget:
    """A generated session and exact agent process instance selected by the CLI."""

    session_id: str
    pid: int
    process_generation: int


@dataclass
class AgentState:
    """One live target together with the two states that decide delivery.

    `status` describes the agent process (`input`, `running`, `idle`) and
    `session_status` describes the session lock (`processing` or `idle`). They
    are independent, so both are kept and neither is derived from the other.
    """

    target: AgentTarget
    status: str
    session_status: str | None

    @property
    def is_busy(self) -> bool:
        """Report whether the agent is mid-turn and cannot read its input pipe.

        `status` is the primary signal because it is always published. `input`
        means the process holds its input pipe and is blocked waiting for a
        message, so a pipe write is read immediately. `running` means the
        process is alive with no reader on that pipe, which is what a turn in
        progress looks like; a pipe write to such an agent is not read until the
        turn ends, so the message must be injected instead.

        `session_status` is checked as well because it is the only state that
        proves a turn is in progress when the session lock is enabled. It is
        not sufficient on its own: the lock is opt-in through
        `TOPSAILAI_ENABLE_SESSION_LOCK`, and with the flag off nobody holds the
        lock, so the probe always reports `idle` and a lock-only predicate would
        never fire.

        Injection is safe for a `running` agent because the agent drains its
        injection queue before every LLM call inside a turn, not only once per
        turn, so a queued message reaches the model at the next iteration.

        Returns:
            bool: True when the agent is running a turn or holds the session lock.
        """
        return self.status == "running" or self.session_status == "processing"


@dataclass
class SessionObservation:
    """Public-listing observation for the latest recorded session."""

    state: AgentState | None
    confirmed_absent: bool
    detail: str = ""

    @property
    def is_uncertain(self) -> bool:
        """Report whether the listing cannot prove either life or absence."""
        return self.state is None and not self.confirmed_absent


class CliCommandError(RuntimeError):
    """A public CLI command failed, keeping its stable error code.

    The code is what distinguishes "the agent is mid-task" from "the command
    broke", and the two demand opposite handling: a busy agent must be left
    alone, a broken command may be retried. Collapsing both into a bare message
    loses that distinction, which is how a refused graceful stop used to become
    a SIGTERM.
    """

    def __init__(self, message: str, error_code: str = "") -> None:
        """Keep the diagnostic text and the stable code side by side.

        Args:
            message (str): Human-readable diagnostic.
            error_code (str): Stable CLI error code, empty when none was given.
        """
        super().__init__(message)
        self.error_code = error_code


class TopsailAICliAgent:
    """Launch, observe and feed an agent through documented CLI operations."""

    def __init__(
        self,
        config: CliAgentConfig,
        log,
        run=None,
        progress=None,
        history=None,
    ) -> None:
        """Store configuration and injectable command execution seams.

        Args:
            config (CliAgentConfig): Public CLI configuration.
            log: Bounded log sink exposing write(text).
            run (callable, optional): Synchronous subprocess-compatible runner.
            progress (callable, optional): Receives (event, detail).
            history (SessionHistory, optional): Bounded record of past sessions.
                Recording is an observation, so a missing or broken history must
                never fail a launch.
        """
        self._config = config
        self._log = log
        self._run = run or subprocess.run
        self._progress = progress
        self._history = history
        self._submitted_session_id, self._target = self._load_target()
        self._last_start = 0.0
        # Set when `_ensure_target` submits a brand-new launch during the
        # current call. A fresh process is alive before its input reader exists,
        # so `deliver` must wait for the pipe instead of injecting into a turn
        # that has not started.
        self._launched_now = False

    def set_progress(self, progress) -> None:
        """Attach the existing progress callback.

        Args:
            progress (callable): Receives (event, detail), or None.
        """
        self._progress = progress

    def _emit(self, event: str, detail: str = "") -> None:
        """Report one stage without allowing reporting failures to break chat.

        Args:
            event (str): Existing progress event name.
            detail (str): Optional stage detail.
        """
        if self._progress is None:
            return
        try:
            self._progress(event, detail)
        except Exception as error:
            self._log.write(
                f"progress callback failed for {event}: "
                f"{type(error).__name__}: {error}"
            )

    def _load_target(self) -> tuple[str | None, AgentTarget | None]:
        """Read a submitted session or exact target from the bridge record.

        Returns:
            tuple[str | None, AgentTarget | None]: Submitted session identifier
                and optional exact live target. Existing complete target records
                remain valid.
        """
        try:
            with open(self._config.target_path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
        except (OSError, ValueError, TypeError):
            return None, None
        session_id = value.get("session_id") if isinstance(value, dict) else None
        pid = value.get("pid") if isinstance(value, dict) else None
        generation = value.get("process_generation") if isinstance(value, dict) else None
        if not isinstance(session_id, str) or not session_id:
            return None, None
        if pid is None and generation is None:
            return session_id, None
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None, None
        if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            return None, None
        target = AgentTarget(
            session_id=session_id,
            pid=pid,
            process_generation=generation,
        )
        return session_id, target

    def _record_history(self, session_id: str, target: AgentTarget | None = None) -> None:
        """Add one session to the bounded history, never failing the caller.

        History is an observation, not a delivery guarantee, so a broken history
        file must not abort a launch that already succeeded.

        Args:
            session_id (str): Generated session that owns the launch.
            target (AgentTarget | None): Exact live process identity when known.
        """
        if self._history is None:
            return
        try:
            self._history.record(
                session_id,
                pid=target.pid if target is not None else None,
                process_generation=(
                    target.process_generation if target is not None else None
                ),
            )
        except Exception as error:
            self._log.write(
                f"could not record session history for {session_id}: "
                f"{type(error).__name__}: {error}"
            )

    def _save_state(self, session_id: str, target: AgentTarget | None = None) -> None:
        """Atomically save a submitted session and its optional exact target.

        Args:
            session_id (str): Generated session that owns the launch.
            target (AgentTarget | None): Exact live process identity when known.
        """
        value = {"session_id": session_id}
        if target is not None:
            value.update(
                {
                    "pid": target.pid,
                    "process_generation": target.process_generation,
                }
            )
        directory = os.path.dirname(self._config.target_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        temporary = f"{self._config.target_path}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=True)
            handle.write("\n")
        os.replace(temporary, self._config.target_path)
        # Recorded after the authoritative write succeeds, so history never
        # claims a session the bridge failed to adopt.
        self._record_history(session_id, target)

    def _save_target(self, target: AgentTarget) -> None:
        """Atomically save the exact public process identity from TopsailAI.

        Args:
            target (AgentTarget): Session, PID, and process generation.
        """
        self._save_state(target.session_id, target)

    def _clear_target(self) -> None:
        """Forget invalid bridge state without touching TopsailAI-owned state."""
        self._submitted_session_id = None
        self._target = None
        try:
            os.unlink(self._config.target_path)
            self._log.write(f"deleted stale agent target {self._config.target_path}")
        except FileNotFoundError:
            pass
        except OSError as error:
            self._log.write(f"could not delete stale agent target: {error}")

    def _command(
        self,
        argv: list[str],
        *,
        stdin: str | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> dict:
        """Run one public CLI command and require one JSON object.

        Args:
            argv (list[str]): Arguments after the configured CLI command.
            stdin (str | None): Optional bounded UTF-8 input.
            env_overrides (dict[str, str] | None): Variables applied only to
                this public CLI process.

        Returns:
            dict: Parsed JSON receipt.

        Raises:
            RuntimeError: When execution or JSON validation fails.
        """
        environment = None
        if env_overrides:
            environment = os.environ.copy()
            environment.update(env_overrides)
        try:
            completed = self._run(
                [self._config.command, *argv],
                input=stdin,
                text=True,
                capture_output=True,
                timeout=self._config.command_timeout_s,
                check=False,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"CLI execution failed: {error}") from error
        try:
            receipt = json.loads(completed.stdout)
        except (TypeError, ValueError) as error:
            detail = (completed.stderr or completed.stdout or "empty output").strip()
            raise RuntimeError(f"CLI returned invalid JSON: {detail}") from error
        if not isinstance(receipt, dict):
            raise RuntimeError("CLI returned a non-object JSON value")
        if completed.returncode != 0:
            code = receipt.get("error_code") or ""
            reason = code or receipt.get("message") or "unknown error"
            raise CliCommandError(
                f"CLI failed with exit {completed.returncode}: {reason}", str(code)
            )
        # Only the mutating commands (workspace agent, runtime send) carry an
        # explicit `ok` flag. The read commands (workspace list, runtime info)
        # return a plain document with no `ok` key, so demanding one would
        # reject every successful query. When the flag is present it is
        # authoritative; when it is absent, exit 0 plus a JSON object is the
        # whole contract.
        if "ok" in receipt and receipt["ok"] is not True:
            code = receipt.get("error_code") or ""
            reason = code or receipt.get("message") or "unknown error"
            raise CliCommandError(f"CLI reported failure: {reason}", str(code))
        return receipt

    async def _run_command(
        self,
        argv: list[str],
        *,
        stdin: str | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> dict:
        """Run one blocking CLI request outside the event loop.

        Args:
            argv (list[str]): Arguments after the CLI command.
            stdin (str | None): Optional message text.
            env_overrides (dict[str, str] | None): Variables applied only to
                this public CLI process.

        Returns:
            dict: Parsed JSON receipt.
        """
        return await asyncio.to_thread(
            self._command,
            argv,
            stdin=stdin,
            env_overrides=env_overrides,
        )

    def _state_matches(self, state: AgentState | None, target: AgentTarget) -> bool:
        """Report whether a discovered state is the exact expected target.

        The runtime probe is NOT a readiness signal. A chats agent that is alive
        and accepting input reports `state: unavailable` with `endpoint_missing`
        because no control socket is created for this driver. Measured live: the
        listing row appeared 0.68 s after launch, `runtime send` returned
        `pipe_written` and the agent processed the message, while `runtime info`,
        `is_running` and `heartbeat` were all unavailable at that same moment.
        The listing row is therefore the only reliable liveness signal, and it
        disappears once the process is gone.

        Args:
            state (AgentState | None): State discovered from the listing.
            target (AgentTarget): Session, PID and generation that must match.

        Returns:
            bool: True when the listing still reports this exact live target.
        """
        return state is not None and state.target == target

    def _observe_items(self, items, session_id: str) -> SessionObservation:
        """Classify one successful listing as live, absent, or uncertain.

        Args:
            items: The `items` value from a workspace listing document.
            session_id (str): Latest session whose process state is authoritative.

        Returns:
            SessionObservation: Conservative lifecycle observation.
        """
        if not isinstance(items, list):
            return SessionObservation(None, False, "listing items are not a list")
        candidates = []
        malformed_live_rows = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("is_task") is True or item.get("session_id") != session_id:
                continue
            if item.get("completed") is True:
                continue
            status = item.get("status")
            if status not in ("input", "running"):
                continue
            pid = item.get("pid")
            generation = item.get("process_generation")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                malformed_live_rows += 1
                continue
            if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
                malformed_live_rows += 1
                continue
            candidates.append(
                AgentState(
                    target=AgentTarget(
                        session_id=session_id,
                        pid=pid,
                        process_generation=generation,
                    ),
                    status=status,
                    session_status=self._session_lock_state(item),
                )
            )
        if len(candidates) == 1 and malformed_live_rows == 0:
            return SessionObservation(candidates[0], False)
        if len(candidates) == 0 and malformed_live_rows == 0:
            return SessionObservation(None, True)
        return SessionObservation(
            None,
            False,
            "listing contains ambiguous or malformed live process rows",
        )

    def _select_state(self, items, session_id: str) -> AgentState | None:
        """Select one unambiguous live process state from listing items.

        Args:
            items: The `items` value from a workspace listing document.
            session_id (str): Session the row must belong to.

        Returns:
            AgentState | None: One unambiguous live process, or None.
        """
        return self._observe_items(items, session_id).state

    def _session_lock_state(self, item: dict) -> str | None:
        """Read the session lock state from one listing row.

        Args:
            item (dict): One workspace listing row.

        Returns:
            str | None: The lock state, or None when the row does not report one.
        """
        value = item.get("session_status")
        if not isinstance(value, dict):
            return None
        status = value.get("status")
        return status if isinstance(status, str) else None

    def _select_target(self, items, session_id: str) -> AgentTarget | None:
        """Select the single usable ordinary session row for one session.

        Args:
            items: The `items` value from a workspace listing document.
            session_id (str): Session the row must belong to.

        Returns:
            AgentTarget | None: One usable ordinary session row, or None.
        """
        state = self._select_state(items, session_id)
        return state.target if state is not None else None

    def _list_target(self, session_id: str) -> AgentTarget | None:
        """Resolve the live target synchronously, for the shutdown path.

        Args:
            session_id (str): Session to resolve.

        Returns:
            AgentTarget | None: One unambiguous live target, or None.
        """
        document = self._command(
            [
                "workspace",
                "list",
                "-s",
                session_id,
                "--json",
                "--include-runtime",
            ]
        )
        return self._select_target(document.get("items"), session_id)

    async def _observe_session(self, session_id: str) -> SessionObservation:
        """Observe the latest session without treating query failure as absence.

        Args:
            session_id (str): Latest recorded session identifier.

        Returns:
            SessionObservation: Confirmed live, confirmed absent, or uncertain.
        """
        try:
            document = await self._run_command(
                [
                    "workspace",
                    "list",
                    "-s",
                    session_id,
                    "--json",
                    "--include-runtime",
                    "--include-session-status",
                ]
            )
        except RuntimeError as error:
            self._log.write(f"agent readiness query failed: {error}")
            return SessionObservation(None, False, str(error))
        return self._observe_items(document.get("items"), session_id)

    async def _discover_state(self, session_id: str) -> AgentState | None:
        """Resolve one unambiguous live state through the public listing.

        Args:
            session_id (str): Session returned by the launch receipt.

        Returns:
            AgentState | None: One live state, or None.
        """
        observation = await self._observe_session(session_id)
        return observation.state

    async def _discover_target(self, session_id: str) -> AgentTarget | None:
        """Resolve the actual agent PID for a generated session through the CLI.

        Args:
            session_id (str): Session returned by the launch receipt.

        Returns:
            AgentTarget | None: One usable ordinary session row, or None.
        """
        state = await self._discover_state(session_id)
        return state.target if state is not None else None

    @property
    def latest_session_id(self) -> str:
        """Return the latest session this bridge generated, or an empty string.

        This is the exclusive lifecycle authority recorded in the bridge state,
        so `/status` describes only this session and never a foreign one.

        Returns:
            str: The recorded session identifier, or an empty string.
        """
        return self._submitted_session_id or ""

    async def observe_status(self) -> tuple:
        """Observe the latest session for `/status` without inventing absence.

        The listing is the same public call the readiness path already uses, so
        `/status` reports exactly what the bridge itself would act on.

        Returns:
            tuple: The listing items, the latest session id, and a failure
                detail. A failure detail means the reading is unknown, never
                absent.
        """
        session_id = self.latest_session_id
        if not session_id:
            return [], "", ""
        try:
            document = await self._run_command(
                [
                    "workspace",
                    "list",
                    "-s",
                    session_id,
                    "--json",
                    "--include-runtime",
                    "--include-session-status",
                ]
            )
        except RuntimeError as error:
            self._log.write(f"status query failed: {error}")
            return None, session_id, str(error)
        return document.get("items"), session_id, ""

    async def observe_session_detail(self, session_id: str) -> tuple:
        """Read one stopped session's persisted counters for `/status`.

        A stopped session has no workspace listing row at all, so the listing
        cannot supply its counters. `session info --include-runtime` is the only
        source that still reports them, because they persist in the database
        after the process exits.

        This call is made only after the listing has already proved absence, so
        it can never override the listing's liveness verdict. A failure here is
        reported as a detail string and the caller keeps the absent verdict,
        because the counters are an enrichment and not the answer to whether an
        agent is running.

        Args:
            session_id (str): The latest session this bridge recorded.

        Returns:
            tuple: The `session info` document, or None when it could not be
                read, and a failure detail. An empty detail means success.
        """
        if not session_id:
            return None, ""
        try:
            document = await self._run_command(
                ["session", "info", "--include-runtime", session_id]
            )
        except RuntimeError as error:
            self._log.write(f"session detail query failed: {error}")
            return None, str(error)
        return document, ""

    async def _launch(self) -> str:
        """Submit one non-interactive background launch through the public CLI.

        Returns:
            str: Generated session identifier.

        Raises:
            RuntimeError: When submission is not accepted.
        """
        argv = ["workspace", "agent", "-b", "--json", "--non-interactive"]
        # The driver is omitted unless this bridge was given an explicit
        # override, because `--driver` outranks the agent workspace settings.
        # Sending a default here would pin every deployment to one driver and
        # make `ai_agent_driver` in settings.yaml unreachable.
        if self._config.driver:
            argv.extend(["--driver", self._config.driver])
        argv.append(self._config.workspace)
        receipt = await self._run_command(
            argv,
            # Workspace scanning runs in the launcher before the agent process
            # receives settings.yaml environment values. Disabling the token
            # budget here keeps that preparation off the network while leaving
            # the agent workspace configuration authoritative for agent tools.
            env_overrides={"TOPSAILAI_CLI_SCAN_MAX_TOKENS": "0"},
        )
        session_id = receipt.get("session_id")
        if receipt.get("delivery_state") != "submitted":
            raise RuntimeError("CLI did not report a submitted launch")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError("CLI launch receipt has no session identifier")
        return session_id

    async def _ensure_target(self) -> AgentState | None:
        """Return the latest session's live process, launching only after absence.

        The latest recorded session is exclusive lifecycle authority. A failed or
        ambiguous observation retains it. Only a successful listing that confirms
        no running process may clear a resolved target and authorize one launch.

        `_launched_now` records whether this call submitted a brand-new launch,
        because a fresh process is alive before its input reader creates the
        FIFO. `deliver` uses it to wait for the pipe instead of injecting into a
        turn that has not started.

        Returns:
            AgentState | None: Ready target with its states, or None.
        """
        self._launched_now = False
        if self._target is not None:
            observation = await self._observe_session(self._target.session_id)
            if observation.state is not None:
                if observation.state.target != self._target:
                    self._log.write(
                        f"adopting replacement process for latest session "
                        f"{self._target.session_id}: {observation.state.target.pid}"
                    )
                    self._target = observation.state.target
                    try:
                        self._save_target(observation.state.target)
                    except OSError as error:
                        self._log.write(f"could not save replacement target: {error}")
                return observation.state
            if observation.is_uncertain:
                self._log.write(
                    f"latest session {self._target.session_id} remains authoritative; "
                    f"process state is uncertain: {observation.detail}"
                )
                return None
            self._log.write(
                f"latest session {self._target.session_id} has no running process"
            )
            self._emit("agent_died", str(self._target.pid))
            self._clear_target()

        session_id = self._submitted_session_id
        if session_id is None:
            now = time.monotonic()
            if now - self._last_start < self._config.restart_backoff_s:
                self._emit("agent_backoff")
                return None
            self._last_start = now
            self._emit("agent_starting")
            try:
                session_id = await self._launch()
            except RuntimeError as error:
                self._log.write(f"agent start failed: {error}")
                self._emit("agent_start_failed", str(error))
                return None
            self._submitted_session_id = session_id
            try:
                self._save_state(session_id)
            except OSError as error:
                self._log.write(f"could not save submitted agent session: {error}")
            self._log.write(f"agent launch submitted for generated session {session_id}")
            self._emit("agent_started", session_id)
            self._launched_now = True
        else:
            self._log.write(f"resuming latest submitted session {session_id}")
            observation = await self._observe_session(session_id)
            if observation.state is not None:
                self._target = observation.state.target
                try:
                    self._save_target(observation.state.target)
                except OSError as error:
                    self._log.write(f"could not save agent target: {error}")
                self._emit("pipe_ready")
                return observation.state
            if observation.is_uncertain:
                self._log.write(
                    f"latest submitted session {session_id} remains authoritative; "
                    f"process state is uncertain: {observation.detail}"
                )
                return None
            self._log.write(
                f"latest submitted session {session_id} has no running process"
            )
            self._clear_target()
            return await self._ensure_target()

        self._emit("pipe_waiting")
        deadline = time.monotonic() + self._config.ready_timeout_s
        while time.monotonic() < deadline:
            observation = await self._observe_session(session_id)
            if observation.state is not None:
                self._target = observation.state.target
                try:
                    self._save_target(observation.state.target)
                except OSError as error:
                    self._log.write(f"could not save agent target: {error}")
                self._emit("pipe_ready")
                return observation.state
            await asyncio.sleep(0.2)
        self._log.write(
            f"latest submitted session {session_id} has no confirmed running process yet"
        )
        self._emit("pipe_timeout")
        return None

    async def deliver(self, text: str) -> bool:
        """Send one complete message through the public runtime CLI.

        A busy agent is fed through `runtime btw`, which appends to the
        injection queue the agent drains before each LLM call inside a turn. The
        input pipe is used only when the agent is waiting for input, because a
        pipe write to an agent that is mid-turn is not read until that turn ends.

        A launch is the exception. The process exists before its input reader
        creates the FIFO, so the listing reports `running` while no turn has
        started yet. Injecting at that moment queues the message where only an
        already-started turn can drain it, so the first message would sit until
        the human spoke again. A freshly launched agent therefore waits for its
        pipe, bounded by `ready_timeout_s`, and falls back to injection so the
        message is never lost.

        Args:
            text (str): WeChat message text.

        Returns:
            bool: True only when the CLI confirms the message was accepted.
        """
        state = await self._ensure_target()
        if state is None:
            return False
        if state.is_busy and self._launched_now:
            state = await self._await_pipe_ready(state)
            if state is None:
                return False
        if state.is_busy:
            return await self._deliver_by_injection(state.target, text)
        return await self._deliver_by_pipe(state.target, text)

    async def deliver_btw(self, text: str, sender_session_id: str | None = None) -> bool:
        """Queue one message for the live agent through `runtime btw`, never launching.

        This is the non-launching counterpart of `deliver`. It exists so a local
        producer can reach a running agent through the standard injection path
        without the bridge ever starting a process. `deliver` calls
        `_ensure_target`, which launches an agent when the listing proves none
        is running; that is correct for an inbound message, which must reach the
        operator's agent even when it has exited, but it is wrong for a side
        injection, whose whole purpose is to feed a process that already exists.

        The latest recorded session stays the exclusive lifecycle authority, so
        the target is resolved through the same public listing `deliver` uses.
        An absent or uncertain observation is reported as a refusal, never as a
        launch, because starting a process here would create a second, weaker
        path into the agent lifecycle that the bridge must not own.

        When `sender_session_id` is provided and matches the target's session
        id, the injection is rejected as a self-to-self loop: the sender is
        trying to inject into its own session, which would create an infinite
        notification loop. This is the automatic filter that does not require
        a manual exclude list.

        Args:
            text (str): The message text to inject.
            sender_session_id (str | None): The session id of the agent that
                produced this injection request. When it matches the target's
                session id, the injection is rejected as a self-to-self loop.

        Returns:
            bool: True only when the CLI confirms the message was queued.
        """
        if self._target is None:
            self._log.write(
                "btw injection refused: no recorded agent target; "
                "the bridge never launches an agent for injection"
            )
            return False
        observation = await self._observe_session(self._target.session_id)
        if observation.state is None:
            if observation.is_uncertain:
                self._log.write(
                    f"btw injection refused: process state uncertain for "
                    f"{self._target.session_id}: {observation.detail}"
                )
            else:
                self._log.write(
                    f"btw injection refused: no running process for "
                    f"{self._target.session_id}"
                )
            return False
        state = observation.state
        if state.target != self._target:
            self._log.write(
                f"adopting replacement process for latest session "
                f"{self._target.session_id}: {state.target.pid}"
            )
            self._target = state.target
            try:
                self._save_target(state.target)
            except OSError as error:
                self._log.write(f"could not save replacement target: {error}")

        # Automatic self-to-self filter: reject when the sender is the target.
        if sender_session_id and sender_session_id == state.target.session_id:
            self._log.write(
                f"btw injection refused: self-to-self loop detected "
                f"(sender == target == {state.target.session_id})"
            )
            return False

        return await self._deliver_by_injection(state.target, text)

    async def _await_pipe_ready(self, state: AgentState) -> AgentState | None:
        """Wait for a freshly launched agent to reach its input reader.

        The launch receipt proves the process exists, not that it can read its
        pipe: the FIFO is created lazily by the input reader, so the listing
        keeps reporting `running` until then. Waiting is what turns the first
        message into the first turn.

        The wait is bounded by `ready_timeout_s`. On timeout the caller still
        delivers by injection, so a slow start degrades to the previous
        behaviour instead of losing the message.

        Args:
            state (AgentState): The busy state observed right after the launch.

        Returns:
            AgentState | None: The latest state, or None when the process is
                gone and the caller must not deliver to it.
        """
        deadline = time.monotonic() + self._config.ready_timeout_s
        latest = state
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            observation = await self._observe_session(latest.target.session_id)
            if observation.state is not None:
                latest = observation.state
                if latest.target != self._target:
                    self._target = latest.target
                    try:
                        self._save_target(latest.target)
                    except OSError as error:
                        self._log.write(f"could not save agent target: {error}")
                if not latest.is_busy:
                    self._log.write(
                        f"agent {latest.target.session_id}/{latest.target.pid} "
                        f"reached its input pipe"
                    )
                    self._emit("pipe_ready")
                    return latest
                continue
            if observation.is_uncertain:
                continue
            self._log.write(
                f"agent {latest.target.session_id} exited before reaching its "
                f"input pipe"
            )
            self._emit("agent_died", str(latest.target.pid))
            return None
        self._log.write(
            f"WARNING agent {latest.target.session_id}/{latest.target.pid} did "
            f"not reach its input pipe within {self._config.ready_timeout_s}s; "
            f"falling back to injection so the message is not lost"
        )
        self._emit("pipe_timeout")
        return latest

    async def _deliver_by_pipe(self, target: AgentTarget, text: str) -> bool:
        """Write one message to the input pipe of a waiting agent.

        Args:
            target (AgentTarget): Exact agent process to feed.
            text (str): WeChat message text.

        Returns:
            bool: True only when the CLI reports `pipe_written`.
        """
        try:
            receipt = await self._run_command(
                [
                    "runtime",
                    "send",
                    "-s",
                    target.session_id,
                    "-p",
                    str(target.pid),
                    "--stdin",
                    "--json",
                ],
                stdin=text,
            )
        except RuntimeError as error:
            self._log.write(f"agent delivery failed: {error}")
            self._emit("deliver_failed", str(error))
            return False
        if receipt.get("delivery_state") != "pipe_written":
            detail = f"unexpected delivery state: {receipt.get('delivery_state')}"
            self._log.write(detail)
            self._emit("deliver_failed", detail)
            return False
        written = receipt.get("bytes_written")
        self._log.write(
            f"delivered through CLI to {target.session_id}/{target.pid}: {written} bytes"
        )
        self._emit("delivered", str(written or 0))
        return True

    async def _deliver_by_injection(self, target: AgentTarget, text: str) -> bool:
        """Queue one message for a busy agent through `runtime btw`.

        Args:
            target (AgentTarget): Exact agent process to feed.
            text (str): WeChat message text.

        Returns:
            bool: True only when the CLI reports `injection_queued`.
        """
        try:
            receipt = await self._run_command(
                [
                    "runtime",
                    "btw",
                    "-s",
                    target.session_id,
                    "-p",
                    str(target.pid),
                    "--stdin",
                    "--json",
                ],
                stdin=text,
            )
        except RuntimeError as error:
            self._log.write(f"agent injection failed: {error}")
            self._emit("deliver_failed", str(error))
            return False
        if receipt.get("delivery_state") != "injection_queued":
            detail = f"unexpected injection state: {receipt.get('delivery_state')}"
            self._log.write(detail)
            self._emit("deliver_failed", detail)
            return False
        self._log.write(
            f"queued through CLI to busy agent {target.session_id}/{target.pid}"
        )
        self._emit("delivered", "queued")
        return True

    def stop(self) -> None:
        """Stop the exact bridge-owned agent, preferring a graceful exit.

        Shutdown is best effort: the listener must continue releasing its own
        resources even when the CLI fails. Generation matching prevents a stale
        target record from terminating a replacement process. A submitted
        session is first reconciled through the public listing because it cannot
        be safely stopped until its exact process generation is known.

        A busy agent is left running. The CLI refuses a graceful exit when the
        agent is mid-turn, and that refusal is an answer about the agent's state
        rather than a failure of the command, so it must not be escalated to a
        signal: the signal would destroy the work in progress. The target record
        is kept, so the next listener start adopts the live process.
        """
        target = self._target
        if target is None and self._submitted_session_id is not None:
            try:
                target = self._list_target(self._submitted_session_id)
            except RuntimeError as error:
                self._log.write(f"could not reconcile submitted agent session: {error}")
                return
            if target is None:
                self._log.write(
                    f"submitted agent session {self._submitted_session_id} is not live yet"
                )
                return
            self._target = target
            try:
                self._save_target(target)
            except OSError as error:
                self._log.write(f"could not save reconciled agent target: {error}")
        if target is None:
            return
        outcome = self._stop_gracefully(target)
        if outcome == _STOP_STOPPED:
            return
        if outcome == _STOP_BUSY:
            self._log.write(
                f"leaving agent {target.session_id}/{target.process_generation} "
                "running: it is mid-task, so a signal would destroy its work"
            )
            return
        self._stop_by_signal(target)

    def _stop_gracefully(self, target: AgentTarget) -> str:
        """Ask the agent to exit on its own, then confirm it actually left.

        Args:
            target (AgentTarget): Exact session, PID, and generation.

        Returns:
            str: `_STOP_STOPPED` when the target is confirmed gone and the record
            cleared, `_STOP_BUSY` when the CLI refused because the agent is
            mid-task, `_STOP_FAILED` for every other failure.
        """
        try:
            receipt = self._command(
                [
                    "workspace",
                    "kill",
                    target.session_id,
                    "-g",
                    str(target.process_generation),
                    "--graceful",
                    "--json",
                ]
            )
        except RuntimeError as error:
            code = getattr(error, "error_code", "")
            self._log.write(
                f"graceful stop refused for {target.session_id}/"
                f"{target.process_generation}: {error}"
            )
            if code in BUSY_REFUSAL_CODES:
                return _STOP_BUSY
            return _STOP_FAILED
        state = receipt.get("delivery_state")
        if state != "pipe_written":
            self._log.write(
                f"graceful stop not delivered for {target.session_id}/"
                f"{target.process_generation}: {state}"
            )
            return _STOP_FAILED
        self._log.write(
            f"delivered /exit to {target.session_id}/{target.process_generation}; "
            "waiting for the agent to leave"
        )
        if not self._await_exit(target):
            self._log.write(
                f"agent {target.session_id}/{target.process_generation} did not "
                "leave after /exit"
            )
            return _STOP_FAILED
        self._log.write(
            f"stopped agent {target.session_id}/{target.process_generation} "
            "gracefully through CLI"
        )
        self._clear_target()
        return _STOP_STOPPED

    def _await_exit(self, target: AgentTarget) -> bool:
        """Poll the listing until the exact target stops being reported.

        The listing row is the only reliable liveness signal for this driver, so
        it is also the only acceptable exit confirmation. A failed query is not
        evidence of exit: it returns False so the caller falls back to the
        signal instead of clearing a record for a process that may still run.

        Args:
            target (AgentTarget): Exact target that must disappear.

        Returns:
            bool: True when the listing no longer reports this exact target.
        """
        deadline = time.monotonic() + self._config.graceful_wait_s
        while True:
            try:
                current = self._list_target(target.session_id)
            except RuntimeError as error:
                self._log.write(f"graceful exit confirmation failed: {error}")
                return False
            if current is None:
                return True
            if current != target:
                # A different generation means this exact instance is gone.
                self._log.write(
                    f"agent {target.session_id}/{target.process_generation} was "
                    f"replaced by generation {current.process_generation}"
                )
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(self._config.graceful_poll_s)

    def _stop_by_signal(self, target: AgentTarget) -> None:
        """Signal the exact target, the fallback when a graceful exit fails.

        Args:
            target (AgentTarget): Exact session, PID, and generation.
        """
        try:
            receipt = self._command(
                [
                    "workspace",
                    "kill",
                    target.session_id,
                    "-g",
                    str(target.process_generation),
                    "--json",
                ]
            )
        except RuntimeError as error:
            message = str(error)
            if "target_not_alive" in message or "target_not_found" in message:
                self._log.write(
                    f"agent target {target.session_id}/{target.process_generation} "
                    "was already stopped"
                )
                self._clear_target()
                return
            self._log.write(
                f"could not stop agent {target.session_id}/{target.process_generation}: "
                f"{error}"
            )
            return
        state = receipt.get("delivery_state")
        if state != "signal_sent":
            self._log.write(
                f"could not confirm agent stop for {target.session_id}/"
                f"{target.process_generation}: {state}"
            )
            return
        self._log.write(
            f"stopped agent {target.session_id}/{target.process_generation} through CLI"
        )
        self._clear_target()
