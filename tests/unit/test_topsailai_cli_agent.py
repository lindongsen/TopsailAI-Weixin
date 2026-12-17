'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Prove the agent boundary uses only documented public CLI operations.

Every test here runs against a fake CLI runner, so the assertions are on the
exact argv and on the receipt handling rather than on TopsailAI internals. The
boundary matters because the bridge must never touch a FIFO, a pid file or a
process table directly.
'''

import asyncio
import json
import os

import pytest

import session_history
from topsailai_cli_agent import (
    BUSY_REFUSAL_CODES,
    AgentTarget,
    CliAgentConfig,
    TopsailAICliAgent,
)


class RecordingLog:
    """Log sink that keeps every line so a test can assert on it."""

    def __init__(self) -> None:
        self.lines = []

    def write(self, text: str) -> None:
        """Record one log line.

        Args:
            text (str): The line that would be logged.
        """
        self.lines.append(text)


class Receipt:
    """Stand-in for a completed subprocess result."""

    def __init__(self, payload, returncode: int = 0, stderr: str = "") -> None:
        """Store the JSON payload and exit status.

        Args:
            payload (dict): The JSON object the CLI would print.
            returncode (int): Process exit status.
            stderr (str): Captured standard error.
        """
        self.stdout = json.dumps(payload)
        self.returncode = returncode
        self.stderr = stderr


class FakeCli:
    """Dispatch fake CLI calls by their first two arguments."""

    def __init__(self) -> None:
        self.calls = []
        self._handlers = {}

    def on(self, key: str, handler) -> None:
        """Register a handler for one subcommand pair.

        Args:
            key (str): Two leading arguments, for example "workspace agent".
            handler (callable): Receives (argv, kwargs) and returns a Receipt.
        """
        self._handlers[key] = handler

    def __call__(self, argv, **kwargs):
        """Record one call and return the registered receipt.

        Args:
            argv (list[str]): Full command line including the CLI name.
            **kwargs: Subprocess keyword arguments.

        Returns:
            Receipt: The registered response.
        """
        self.calls.append((list(argv), kwargs))
        key = " ".join(argv[1:3])
        handler = self._handlers.get(key)
        if handler is None:
            raise AssertionError(f"unexpected CLI call: {argv}")
        return handler(argv, kwargs)


def _agent(tmp_path, cli, history=None, **overrides) -> TopsailAICliAgent:
    """Build a client wired to the fake CLI.

    Args:
        tmp_path (Path): Temporary directory for the target record.
        cli (FakeCli): The fake runner.
        history (SessionHistory): Optional history sink; kept out of the config
            because it is a collaborator, not a configuration value.
        **overrides: CliAgentConfig overrides.

    Returns:
        TopsailAICliAgent: A client that never touches the real CLI.
    """
    values = {
        "workspace": str(tmp_path),
        "target_path": str(tmp_path / "agent.target.json"),
        "ready_timeout_s": 0.5,
        "command_timeout_s": 5.0,
        "restart_backoff_s": 0.0,
    }
    values.update(overrides)
    return TopsailAICliAgent(
        CliAgentConfig(**values), RecordingLog(), run=cli, history=history
    )


def _session_row(session_id: str, pid: int, **overrides) -> dict:
    """Build one ordinary session row as the CLI reports it.

    Args:
        session_id (str): Session identifier.
        pid (int): Actual agent process id.
        **overrides: Row field overrides.

    Returns:
        dict: A workspace list item.
    """
    row = {
        "session_id": session_id,
        "pid": pid,
        "process_generation": pid * 1000 + 7,
        "status": "input",
        "is_task": False,
        "completed": False,
    }
    row.update(overrides)
    return row


def test_launch_uses_the_documented_non_interactive_argv(tmp_path, monkeypatch):
    """The launch is headless and bounds preparation on the CLI process.

    No `--driver` is sent by default, because that flag outranks the agent
    workspace settings and would pin every deployment to one driver.
    """
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"}
        ),
    )
    monkeypatch.setenv("BRIDGE_INHERITED_VALUE", "kept")
    monkeypatch.delenv("TOPSAILAI_CLI_SCAN_MAX_TOKENS", raising=False)
    agent = _agent(tmp_path, cli)

    session_id = asyncio.run(agent._launch())

    assert session_id == "wa-abc"
    argv, kwargs = cli.calls[0]
    assert argv == [
        "topsailai",
        "workspace",
        "agent",
        "-b",
        "--json",
        "--non-interactive",
        str(tmp_path),
    ]
    assert "--driver" not in argv
    assert kwargs["capture_output"] is True
    assert kwargs["check"] is False
    assert kwargs["env"]["BRIDGE_INHERITED_VALUE"] == "kept"
    assert kwargs["env"]["TOPSAILAI_CLI_SCAN_MAX_TOKENS"] == "0"
    assert "TOPSAILAI_CLI_SCAN_MAX_TOKENS" not in os.environ


def test_launch_sends_the_driver_only_when_one_is_configured(tmp_path):
    """An explicit override is forwarded, so a fixed driver stays possible."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"}
        ),
    )
    agent = _agent(tmp_path, cli, driver="ai-team team_wxbot")

    asyncio.run(agent._launch())

    argv, _ = cli.calls[0]
    assert argv == [
        "topsailai",
        "workspace",
        "agent",
        "-b",
        "--json",
        "--non-interactive",
        "--driver",
        "ai-team team_wxbot",
        str(tmp_path),
    ]


def test_launch_rejects_a_receipt_that_is_not_submitted(tmp_path):
    """A queued or failed submission must not be treated as a started agent."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "queued", "session_id": "wa-abc"}
        ),
    )
    agent = _agent(tmp_path, cli)

    with pytest.raises(RuntimeError):
        asyncio.run(agent._launch())


def test_launch_rejects_a_receipt_without_a_session(tmp_path):
    """A submission without a generated session cannot be followed up."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "submitted"}),
    )
    agent = _agent(tmp_path, cli)

    with pytest.raises(RuntimeError):
        asyncio.run(agent._launch())


def test_a_read_command_without_an_ok_flag_is_accepted(tmp_path):
    """Read commands return a plain document, so a missing `ok` is not a failure.

    Verified against the real CLI: `workspace list` and `runtime info` print a
    document with no `ok` key, while `workspace agent` and `runtime send` do
    print one. Requiring `ok` everywhere rejected every successful query.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 4242)]}),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._discover_target("wa-abc")) == AgentTarget(
        session_id="wa-abc", pid=4242, process_generation=4242007
    )


def test_a_read_command_reporting_ok_false_is_rejected(tmp_path):
    """When the flag is present it is authoritative, so `ok: false` fails."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"ok": False, "error_code": "listing_failed"}),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._discover_target("wa-abc")) is None


def test_discovery_uses_the_session_row_not_the_launcher_pid(tmp_path):
    """The launch pid is the launcher, so the agent pid comes from the listing."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 4242)]}
        ),
    )
    agent = _agent(tmp_path, cli)

    target = asyncio.run(agent._discover_target("wa-abc"))

    assert target == AgentTarget(session_id="wa-abc", pid=4242, process_generation=4242007)
    argv, _ = cli.calls[0]
    assert argv == [
        "topsailai",
        "workspace",
        "list",
        "-s",
        "wa-abc",
        "--json",
        "--include-runtime",
        "--include-session-status",
    ]


def test_discovery_skips_task_rows_and_completed_rows(tmp_path):
    """A task row or a finished session is not the interactive agent."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row("wa-abc", 11, is_task=True),
                    _session_row("wa-abc", 12, completed=True),
                    _session_row("wa-abc", 13, status="done"),
                    _session_row("wa-abc", 14),
                ],
            }
        ),
    )
    agent = _agent(tmp_path, cli)

    target = asyncio.run(agent._discover_target("wa-abc"))

    assert target == AgentTarget(session_id="wa-abc", pid=14, process_generation=14007)


def test_discovery_refuses_an_ambiguous_listing(tmp_path):
    """Two candidate rows mean the bridge cannot know which agent to feed."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 21), _session_row("wa-abc", 22)]}
        ),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._discover_target("wa-abc")) is None


def test_discovery_ignores_a_row_for_another_session(tmp_path):
    """A listing must not leak a different session into this conversation."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-other", 31)]}
        ),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._discover_target("wa-abc")) is None


def test_readiness_accepts_a_listed_live_row(tmp_path):
    """A listed ordinary row for the exact pid is the readiness signal."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)

    state = asyncio.run(agent._discover_state("wa-abc"))

    assert agent._state_matches(state, target) is True
    argv, _ = cli.calls[0]
    assert argv == [
        "topsailai",
        "workspace",
        "list",
        "-s",
        "wa-abc",
        "--json",
        "--include-runtime",
        "--include-session-status",
    ]


def test_readiness_ignores_an_unavailable_runtime_probe(tmp_path):
    """A live chats agent reports endpoint_missing, so that must not block it.

    Measured against the real CLI: an agent sitting at its input prompt with a
    working pipe reports `state: unavailable` and `error_code: endpoint_missing`
    because this driver creates no control socket. `runtime send` still returns
    `pipe_written` for exactly that target, so readiness must come from the
    listing row and never from the runtime probe.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)

    state = asyncio.run(agent._discover_state("wa-abc"))

    assert agent._state_matches(state, target) is True
    assert not any(call[0][1:3] == ["runtime", "info"] for call in cli.calls)


def test_readiness_rejects_a_row_for_another_pid(tmp_path):
    """A restarted agent has a new pid, so the old target is not ready."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 43)]}),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)

    state = asyncio.run(agent._discover_state("wa-abc"))

    assert agent._state_matches(state, target) is False


def test_readiness_rejects_a_missing_target(tmp_path):
    """A target the CLI no longer lists must not be reported as ready."""
    cli = FakeCli()
    cli.on("workspace list", lambda argv, kwargs: Receipt({"items": []}))
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)

    state = asyncio.run(agent._discover_state("wa-abc"))

    assert agent._state_matches(state, target) is False


def test_deliver_requires_pipe_written(tmp_path):
    """Only a written pipe proves the message reached the agent."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 12}
        ),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    argv, kwargs = cli.calls[-1]
    assert argv == [
        "topsailai",
        "runtime",
        "send",
        "-s",
        "wa-abc",
        "-p",
        "42",
        "--stdin",
        "--json",
    ]
    assert kwargs["input"] == "hello agent"


def test_deliver_reports_failure_for_another_delivery_state(tmp_path):
    """A receipt that is not pipe_written is a failure, not a success."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "endpoint_missing"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is False


def test_deliver_fails_when_no_target_can_be_established(tmp_path):
    """A failed launch must not be reported as a delivered message."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt({"error_code": "launch_failed"}, returncode=1),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent.deliver("hello agent")) is False


def test_deliver_uses_btw_for_a_busy_agent(tmp_path):
    """A busy agent cannot read its pipe, so the message must be injected."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row(
                        "wa-abc",
                        42,
                        status="running",
                        session_status={"status": "processing"},
                    )
                ]
            }
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    argv, kwargs = cli.calls[-1]
    assert argv == [
        "topsailai",
        "runtime",
        "btw",
        "-s",
        "wa-abc",
        "-p",
        "42",
        "--stdin",
        "--json",
    ]
    assert kwargs["input"] == "hello agent"


def test_deliver_uses_the_pipe_when_the_agent_is_waiting(tmp_path):
    """A waiting agent reads its pipe, so injection must not be used."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row(
                        "wa-abc",
                        42,
                        status="input",
                        session_status={"status": "idle"},
                    )
                ]
            }
        ),
    )
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 11}
        ),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    assert cli.calls[-1][0][2] == "send"


def test_deliver_uses_btw_when_the_lock_is_free_but_the_agent_is_running(tmp_path):
    """A running agent is mid-turn, so the message must be injected.

    The session lock is opt-in, so a free lock proves nothing about whether a
    turn is in progress. `running` is the state that does, and a pipe write to
    such an agent is not read until the turn ends.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row(
                        "wa-abc",
                        42,
                        status="running",
                        session_status={"status": "idle"},
                    )
                ]
            }
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    assert cli.calls[-1][0][2] == "btw"


def test_deliver_uses_btw_when_no_session_status_is_reported(tmp_path):
    """An absent lock state must not hide a running agent."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    assert cli.calls[-1][0][2] == "btw"


def test_deliver_uses_btw_when_the_session_lock_reports_processing(tmp_path):
    """A held session lock alone proves a turn is in progress."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row(
                        "wa-abc",
                        42,
                        status="input",
                        session_status={"status": "processing"},
                    )
                ]
            }
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is True
    assert cli.calls[-1][0][2] == "btw"


def test_deliver_reports_failure_when_injection_is_not_queued(tmp_path):
    """An unconfirmed injection is a failure, not a delivered message."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row(
                        "wa-abc",
                        42,
                        status="running",
                        session_status={"status": "processing"},
                    )
                ]
            }
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt(
            {"ok": False, "delivery_state": "not_delivered"}, returncode=5
        ),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello agent")) is False


def test_pending_session_is_reused_and_promoted_after_timeout(tmp_path):
    """A delayed launch must not be duplicated on the next delivery retry."""
    cli = FakeCli()
    listings = iter(
        [
            Receipt({"items": []}),
            Receipt({"items": [_session_row("wa-delayed", 42)]}),
        ]
    )
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-delayed"}
        ),
    )
    cli.on("workspace list", lambda argv, kwargs: next(listings))
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 5}
        ),
    )
    agent = _agent(tmp_path, cli, ready_timeout_s=0.01)

    assert asyncio.run(agent.deliver("hello")) is False
    saved = json.loads((tmp_path / "agent.target.json").read_text(encoding="utf-8"))
    assert saved == {"session_id": "wa-delayed"}

    assert asyncio.run(agent.deliver("hello")) is True
    assert sum(call[0][1:3] == ["workspace", "agent"] for call in cli.calls) == 1
    assert agent._target == AgentTarget("wa-delayed", 42, 42007)


def test_pending_session_record_survives_a_restart(tmp_path):
    """A restart must resume the submitted session instead of launching again."""
    cli = FakeCli()
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(json.dumps({"session_id": "wa-pending"}), encoding="utf-8")
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-pending", 43)]}
        ),
    )

    agent = _agent(tmp_path, cli)
    state = asyncio.run(agent._ensure_target())

    assert agent._submitted_session_id == "wa-pending"
    assert state.target == AgentTarget("wa-pending", 43, 43007)
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)


def test_confirmed_absent_pending_session_is_replaced(tmp_path):
    """A persisted submission with no process must not block recovery forever."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(json.dumps({"session_id": "wa-old"}), encoding="utf-8")
    cli = FakeCli()

    def workspace_list(argv, kwargs):
        session_id = argv[argv.index("-s") + 1]
        if session_id == "wa-old":
            return Receipt({"items": []})
        return Receipt({"items": [_session_row("wa-new", 45)]})

    cli.on("workspace list", workspace_list)
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-new"}
        ),
    )
    agent = _agent(tmp_path, cli)

    state = asyncio.run(agent._ensure_target())

    assert state.target == AgentTarget("wa-new", 45, 45007)
    assert sum(call[0][1:3] == ["workspace", "agent"] for call in cli.calls) == 1
    assert json.loads(target_path.read_text(encoding="utf-8")) == {
        "session_id": "wa-new",
        "pid": 45,
        "process_generation": 45007,
    }


def test_uncertain_pending_session_still_blocks_replacement(tmp_path):
    """A failed listing is not evidence that a pending launch is absent."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(json.dumps({"session_id": "wa-pending"}), encoding="utf-8")
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"ok": False, "error_code": "listing_failed"}, returncode=3
        ),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._ensure_target()) is None
    assert agent._submitted_session_id == "wa-pending"
    assert json.loads(target_path.read_text(encoding="utf-8")) == {
        "session_id": "wa-pending"
    }
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)


def test_stop_reconciles_a_pending_session_that_became_live(tmp_path):
    """Shutdown must stop a delayed launch once its generation is public."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(json.dumps({"session_id": "wa-pending"}), encoding="utf-8")
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-pending", 44)]}
        ),
    )
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "signal_sent"}
        ),
    )
    agent = _agent(tmp_path, cli)

    agent.stop()

    assert [call[0][1:3] for call in cli.calls] == [
        ["workspace", "list"],
        ["workspace", "kill"],
        ["workspace", "kill"],
    ]
    assert agent._target is None
    assert agent._submitted_session_id is None
    assert not target_path.exists()

def test_target_record_survives_a_restart(tmp_path):
    """The bridge must remember the session so a restart keeps one conversation."""
    cli = FakeCli()
    agent = _agent(tmp_path, cli)
    agent._save_target(AgentTarget("wa-abc", 4242, 4242007))

    reloaded = _agent(tmp_path, cli)

    assert reloaded._target == AgentTarget(session_id="wa-abc", pid=4242, process_generation=4242007)
    assert not os.path.exists(f"{agent._config.target_path}.tmp")


def test_a_corrupt_target_record_is_ignored(tmp_path):
    """A damaged record must not be trusted as a live agent."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text('{"session_id": "", "pid": -1, "process_generation": -1}', encoding="utf-8")

    agent = _agent(tmp_path, FakeCli())

    assert agent._target is None


def test_a_non_object_target_record_is_ignored(tmp_path):
    """A JSON list is not a target record."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text("[1, 2, 3]", encoding="utf-8")

    agent = _agent(tmp_path, FakeCli())

    assert agent._target is None


def test_a_dead_target_is_forgotten_and_replaced(tmp_path):
    """A recorded agent that no longer answers must be replaced, not reused."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(
        json.dumps({"session_id": "wa-old", "pid": 111, "process_generation": 111007}), encoding="utf-8"
    )

    cli = FakeCli()

    def workspace_list(argv, kwargs):
        session_id = argv[argv.index("-s") + 1]
        if session_id == "wa-old":
            return Receipt({"total": 0, "items": []})
        return Receipt({"items": [_session_row("wa-new", 222)]})

    cli.on("workspace list", workspace_list)
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-new"}
        ),
    )

    agent = _agent(tmp_path, cli)
    state = asyncio.run(agent._ensure_target())

    assert state.target == AgentTarget(session_id="wa-new", pid=222, process_generation=222007)
    saved = json.loads(target_path.read_text(encoding="utf-8"))
    assert saved == {"session_id": "wa-new", "pid": 222, "process_generation": 222007}


def test_listing_failure_retains_the_latest_session_and_blocks_launch(tmp_path):
    """A failed observation is not proof that the latest process is gone."""
    target_path = tmp_path / "agent.target.json"
    target = AgentTarget("wa-latest", 111, 111007)
    target_path.write_text(
        json.dumps(
            {
                "session_id": target.session_id,
                "pid": target.pid,
                "process_generation": target.process_generation,
            }
        ),
        encoding="utf-8",
    )
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"ok": False, "error_code": "listing_failed"}, returncode=3
        ),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._ensure_target()) is None
    assert agent._target == target
    assert json.loads(target_path.read_text(encoding="utf-8"))["session_id"] == "wa-latest"
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)


def test_ambiguous_live_processes_block_a_new_session(tmp_path):
    """Multiple live rows keep the latest session authoritative and unresolved."""
    target_path = tmp_path / "agent.target.json"
    target = AgentTarget("wa-latest", 111, 111007)
    target_path.write_text(
        json.dumps(
            {
                "session_id": target.session_id,
                "pid": target.pid,
                "process_generation": target.process_generation,
            }
        ),
        encoding="utf-8",
    )
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {
                "items": [
                    _session_row("wa-latest", 111),
                    _session_row("wa-latest", 222),
                ]
            }
        ),
    )
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent._ensure_target()) is None
    assert agent._target == target
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)


def test_replacement_process_in_latest_session_is_adopted(tmp_path):
    """A new generation in the latest session is reused, not replaced by launch."""
    target_path = tmp_path / "agent.target.json"
    target_path.write_text(
        json.dumps(
            {"session_id": "wa-latest", "pid": 111, "process_generation": 111007}
        ),
        encoding="utf-8",
    )
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-latest", 222)]}
        ),
    )
    agent = _agent(tmp_path, cli)

    state = asyncio.run(agent._ensure_target())

    assert state.target == AgentTarget("wa-latest", 222, 222007)
    assert agent._target == state.target
    assert json.loads(target_path.read_text(encoding="utf-8")) == {
        "session_id": "wa-latest",
        "pid": 222,
        "process_generation": 222007,
    }
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)


def test_an_invalid_json_receipt_is_a_failure(tmp_path):
    """A CLI that prints something other than JSON must not be trusted."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: type(
            "Broken", (), {"stdout": "not json", "returncode": 0, "stderr": ""}
        )(),
    )
    agent = _agent(tmp_path, cli)

    with pytest.raises(RuntimeError):
        asyncio.run(agent._launch())


def test_a_non_zero_exit_is_a_failure(tmp_path):
    """A failing CLI must surface as an error even when it prints JSON."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"},
            returncode=2,
        ),
    )
    agent = _agent(tmp_path, cli)

    with pytest.raises(RuntimeError):
        asyncio.run(agent._launch())


def test_stop_tries_graceful_first_then_signals(tmp_path):
    """Shutdown must prefer a graceful exit and fall back to the exact signal."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "signal_sent"}
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    assert agent.stop() is None

    graceful, _ = cli.calls[0]
    assert graceful == [
        "topsailai",
        "workspace",
        "kill",
        "wa-abc",
        "-g",
        "42007",
        "--graceful",
        "--json",
    ]
    signal_call, _ = cli.calls[1]
    assert signal_call == [
        "topsailai",
        "workspace",
        "kill",
        "wa-abc",
        "-g",
        "42007",
        "--json",
    ]
    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)


def test_stop_settles_the_target_when_the_agent_leaves_gracefully(tmp_path):
    """A confirmed graceful exit must settle the target without signalling."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 6}
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": []}),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert [call[0][1:3] for call in cli.calls] == [
        ["workspace", "kill"],
        ["workspace", "list"],
    ]
    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)
    assert any("gracefully" in line for line in agent._log.lines)


def test_stop_leaves_a_busy_agent_running_instead_of_signalling_it(tmp_path):
    """A busy refusal proves the agent is mid-task, so it must never be signalled."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: (
            Receipt(
                {
                    "ok": False,
                    "delivery_state": "not_delivered",
                    "error_code": "graceful_agent_not_waiting",
                },
                returncode=3,
            )
            if "--graceful" in argv
            else Receipt({"ok": True, "delivery_state": "signal_sent"})
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert [call[0][1:3] for call in cli.calls] == [["workspace", "kill"]]
    assert "--graceful" in cli.calls[0][0]
    assert agent._target == target
    assert os.path.exists(agent._config.target_path)
    assert any("graceful stop refused" in line for line in agent._log.lines)
    assert any("leaving agent wa-abc/42007 running" in line for line in agent._log.lines)


def test_stop_leaves_a_busy_agent_running_for_every_busy_refusal_code(tmp_path):
    """Every refusal code that proves mid-task state must spare the agent."""
    for code in sorted(BUSY_REFUSAL_CODES):
        cli = FakeCli()
        cli.on(
            "workspace kill",
            lambda argv, kwargs, code=code: (
                Receipt(
                    {"ok": False, "delivery_state": "not_delivered", "error_code": code},
                    returncode=3,
                )
                if "--graceful" in argv
                else Receipt({"ok": True, "delivery_state": "signal_sent"})
            ),
        )
        agent = _agent(tmp_path, cli)
        target = AgentTarget("wa-abc", 42, 42007)
        agent._target = target
        agent._save_target(target)

        agent.stop()

        assert [call[0][1:3] for call in cli.calls] == [["workspace", "kill"]], code
        assert agent._target == target, code
        assert os.path.exists(agent._config.target_path), code


def test_stop_still_signals_when_the_graceful_command_really_fails(tmp_path):
    """A genuine failure is not a busy answer, so the signal fallback must run."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: (
            Receipt(
                {
                    "ok": False,
                    "delivery_state": "not_delivered",
                    "error_code": "graceful_delivery_failed",
                },
                returncode=3,
            )
            if "--graceful" in argv
            else Receipt({"ok": True, "delivery_state": "signal_sent"})
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert [call[0][1:3] for call in cli.calls] == [
        ["workspace", "kill"],
        ["workspace", "kill"],
    ]
    assert "--graceful" not in cli.calls[1][0]
    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)


def test_stop_signals_when_the_agent_ignores_the_exit_message(tmp_path):
    """A written /exit is not an exit, so an agent that stays must be signalled."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: (
            Receipt({"ok": True, "delivery_state": "pipe_written"})
            if "--graceful" in argv
            else Receipt({"ok": True, "delivery_state": "signal_sent"})
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    agent = _agent(tmp_path, cli, graceful_wait_s=0.0)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert any("did not leave after /exit" in line for line in agent._log.lines)
    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)


def test_stop_does_not_read_a_failed_listing_as_an_exit(tmp_path):
    """An unreadable listing is not evidence of exit, so the signal must run."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: (
            Receipt({"ok": True, "delivery_state": "pipe_written"})
            if "--graceful" in argv
            else Receipt({"ok": True, "delivery_state": "signal_sent"})
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"ok": False, "error_code": "boom"}, returncode=3),
    )
    agent = _agent(tmp_path, cli, graceful_wait_s=0.0)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert any(
        "graceful exit confirmation failed" in line for line in agent._log.lines
    )
    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)


def test_stop_clears_an_already_absent_target(tmp_path):
    """The real target_not_alive receipt makes repeated shutdown idempotent."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {
                "ok": False,
                "delivery_state": "not_delivered",
                "error_code": "target_not_alive",
            },
            returncode=3,
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert agent._target is None
    assert not os.path.exists(agent._config.target_path)
    assert any("was already stopped" in line for line in agent._log.lines)


def test_stop_retains_the_target_when_kill_fails(tmp_path):
    """A signal failure must remain diagnosable and retryable."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {
                "ok": False,
                "delivery_state": "not_delivered",
                "error_code": "signal_failed",
            },
            returncode=4,
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert agent._target == target
    assert os.path.exists(agent._config.target_path)
    assert any("could not stop agent" in line for line in agent._log.lines)


def test_stop_retains_the_target_for_an_unexpected_success_state(tmp_path):
    """Only the documented signal_sent success settles the target."""
    cli = FakeCli()
    cli.on(
        "workspace kill",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "queued"}
        ),
    )
    agent = _agent(tmp_path, cli)
    target = AgentTarget("wa-abc", 42, 42007)
    agent._target = target
    agent._save_target(target)

    agent.stop()

    assert agent._target == target
    assert os.path.exists(agent._config.target_path)
    assert any("could not confirm agent stop" in line for line in agent._log.lines)


def test_a_broken_progress_callback_never_breaks_delivery(tmp_path):
    """Reporting is best effort; a reporter bug must not lose a message."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 5}
        ),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    def broken(event, detail=""):
        raise ValueError("reporter exploded")

    agent.set_progress(broken)

    assert asyncio.run(agent.deliver("hello")) is True
    assert any("progress callback failed" in line for line in agent._log.lines)


def test_a_submitted_launch_is_recorded_in_history(tmp_path):
    """A submitted launch must appear in the bounded history."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"}
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    history = session_history.SessionHistory(
        str(tmp_path / "agent.sessions.json"), RecordingLog()
    )
    agent = _agent(tmp_path, cli, history=history)

    asyncio.run(agent._ensure_target())

    records = history.records()
    assert [record.session_id for record in records] == ["wa-abc"]
    assert records[0].pid == 42


def test_history_survives_clearing_the_target(tmp_path):
    """History must outlive the target record, which is deleted on purpose."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"}
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )
    history = session_history.SessionHistory(
        str(tmp_path / "agent.sessions.json"), RecordingLog()
    )
    agent = _agent(tmp_path, cli, history=history)
    asyncio.run(agent._ensure_target())

    agent._clear_target()

    assert not (tmp_path / "agent.target.json").exists()
    assert [record.session_id for record in history.records()] == ["wa-abc"]


def test_a_broken_history_does_not_fail_a_launch(tmp_path):
    """History is an observation, so a write failure must not abort a launch."""
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-abc"}
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": [_session_row("wa-abc", 42)]}),
    )

    class BrokenHistory:
        def record(self, *args, **kwargs):
            raise OSError("disk is full")

    agent = _agent(tmp_path, cli, history=BrokenHistory())

    state = asyncio.run(agent._ensure_target())

    assert state.target == AgentTarget("wa-abc", 42, 42007)
    assert any(
        "could not record session history" in line for line in agent._log.lines
    )


def test_a_freshly_launched_agent_waits_for_its_pipe(tmp_path):
    """The first message must start the first turn, not wait for a second one.

    A launch receipt proves the process exists, not that its input reader has
    created the FIFO. The listing therefore reports `running` for a moment after
    the launch. Injecting at that point queues the message where only an
    already-started turn can drain it, so the human's first message would sit
    until he spoke again. Waiting for the pipe is what turns it into the turn.
    """
    cli = FakeCli()
    listings = iter(
        [
            Receipt({"items": [_session_row("wa-new", 42, status="running")]}),
            Receipt({"items": [_session_row("wa-new", 42, status="input")]}),
        ]
    )
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-new"}
        ),
    )
    cli.on("workspace list", lambda argv, kwargs: next(listings))
    cli.on(
        "runtime send",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "pipe_written", "bytes_written": 9}
        ),
    )
    agent = _agent(tmp_path, cli, ready_timeout_s=5.0)

    assert asyncio.run(agent.deliver("hello")) is True

    assert cli.calls[-1][0][2] == "send"
    assert not any(call[0][1:3] == ["runtime", "btw"] for call in cli.calls)
    assert any("reached its input pipe" in line for line in agent._log.lines)


def test_a_slow_start_falls_back_to_injection_without_losing_the_message(tmp_path):
    """A pipe that never appears must degrade to injection, never drop the text.

    The wait is bounded, so a process that stays `running` past the deadline is
    still fed. The fallback is logged as a warning because it means the first
    turn will not start from this message.
    """
    cli = FakeCli()
    cli.on(
        "workspace agent",
        lambda argv, kwargs: Receipt(
            {"ok": True, "delivery_state": "submitted", "session_id": "wa-slow"}
        ),
    )
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-slow", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli, ready_timeout_s=0.3)

    assert asyncio.run(agent.deliver("hello")) is True

    argv, kwargs = cli.calls[-1]
    assert argv[1:3] == ["runtime", "btw"]
    assert kwargs["input"] == "hello"
    assert any(
        "WARNING" in line and "falling back to injection" in line
        for line in agent._log.lines
    )


def test_a_busy_agent_that_was_not_just_launched_is_injected_immediately(tmp_path):
    """A genuine mid-turn agent must not pay the pipe wait.

    Only a launch creates the window where `running` means "not ready yet". An
    agent already known to be mid-turn is injected at once, so a long turn is
    not delayed by a readiness wait that cannot succeed.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli, ready_timeout_s=5.0)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver("hello")) is True

    assert cli.calls[-1][0][1:3] == ["runtime", "btw"]
    assert sum(call[0][1:3] == ["workspace", "list"] for call in cli.calls) == 1
    assert not any("reached its input pipe" in line for line in agent._log.lines)
def test_deliver_btw_uses_btw_for_a_live_agent(tmp_path):
    """A live agent must be fed through the standard injection path."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello agent")) is True
    argv, kwargs = cli.calls[-1]
    assert argv == [
        "topsailai",
        "runtime",
        "btw",
        "-s",
        "wa-abc",
        "-p",
        "42",
        "--stdin",
        "--json",
    ]
    assert kwargs["input"] == "hello agent"


def test_deliver_btw_never_launches_an_agent(tmp_path):
    """The hard constraint: a side injection must never start a process.

    `deliver` calls `_ensure_target`, which launches an agent when the listing
    proves none is running. `deliver_btw` must refuse instead, because its whole
    purpose is to feed a process that already exists. This test proves the
    refusal by asserting that no `workspace agent` call was recorded.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt({"items": []}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello agent")) is False
    assert not any(call[0][1:3] == ["workspace", "agent"] for call in cli.calls)
    assert any("no running process" in line for line in agent._log.lines)


def test_deliver_btw_refuses_when_no_target_is_recorded(tmp_path):
    """Without a recorded target there is nothing to inject into, and no launch."""
    cli = FakeCli()
    agent = _agent(tmp_path, cli)

    assert asyncio.run(agent.deliver_btw("hello agent")) is False
    assert cli.calls == []
    assert any("no recorded agent target" in line for line in agent._log.lines)


def test_deliver_btw_reports_failure_for_another_delivery_state(tmp_path):
    """A receipt that is not injection_queued is a failure, not a success."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "pipe_written"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello agent")) is False
    assert any("unexpected injection state" in line for line in agent._log.lines)


def test_deliver_btw_adopts_a_replacement_process(tmp_path):
    """A replacement process for the latest session must be adopted, not refused."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 99, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello agent")) is True
    assert agent._target == AgentTarget("wa-abc", 99, 99007)
    argv, kwargs = cli.calls[-1]
    assert argv[6] == "99"
    assert kwargs["input"] == "hello agent"


def test_deliver_btw_rejects_self_to_self_loop(tmp_path):
    """When the sender is the target, the injection is refused automatically.

    This is the core filter that does not require a manual exclude list:
    the bridge forwards the sender's session_id, and the CLI-agent layer
    compares it against the target and rejects when they match.
    """
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello", "wa-abc")) is False
    assert any("self-to-self" in line for line in agent._log.lines)


def test_deliver_btw_allows_different_sender(tmp_path):
    """When the sender differs from the target, the injection proceeds."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello", "wa-other")) is True


def test_deliver_btw_allows_none_sender(tmp_path):
    """When no sender session_id is provided, the injection proceeds (backward compat)."""
    cli = FakeCli()
    cli.on(
        "workspace list",
        lambda argv, kwargs: Receipt(
            {"items": [_session_row("wa-abc", 42, status="running")]}
        ),
    )
    cli.on(
        "runtime btw",
        lambda argv, kwargs: Receipt({"ok": True, "delivery_state": "injection_queued"}),
    )
    agent = _agent(tmp_path, cli)
    agent._target = AgentTarget("wa-abc", 42, 42007)

    assert asyncio.run(agent.deliver_btw("hello")) is True
