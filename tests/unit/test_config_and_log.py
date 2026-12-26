'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for listener configuration and bounded log rotation.

Configuration is read once at the process boundary, so these tests pin the
defaults and the fallback behaviour for invalid values. Rotation tests pin the
bounded disk usage, because an unbounded log eventually fills the disk.
'''

import os

import config
import rotating_log
import weixin_media


def test_defaults_are_usable(monkeypatch):
    for name in (
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET",
        "TOPSAILAI_WEIXIN_TOKEN_PATH",
        "TOPSAILAI_WEIXIN_LOG_PATH",
        "TOPSAILAI_WEIXIN_ALLOWED_USERS",
        "TOPSAILAI_WEIXIN_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)

    resolved = config.load_config()
    assert resolved.socket_path.endswith("bridge.sock")
    assert resolved.token_path.endswith("credentials.json")
    assert resolved.pipe_wait_s == config.DEFAULT_PIPE_WAIT_S
    assert resolved.log_max_bytes == config.DEFAULT_LOG_MAX_BYTES
    assert resolved.log_backups == config.DEFAULT_LOG_BACKUPS
    assert resolved.allowed_users == ()


def test_invalid_numbers_fall_back(monkeypatch):
    monkeypatch.setenv("TOPSAILAI_WEIXIN_PIPE_WAIT_S", "not-a-number")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_LOG_MAX_BYTES", "-5")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_LOG_BACKUPS", "0")

    resolved = config.load_config()
    assert resolved.pipe_wait_s == config.DEFAULT_PIPE_WAIT_S
    assert resolved.log_max_bytes == config.DEFAULT_LOG_MAX_BYTES
    assert resolved.log_backups == config.DEFAULT_LOG_BACKUPS


def test_agent_target_path_is_configurable(monkeypatch):
    """The target record must be relocatable for a test or a second instance."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_AGENT_TARGET_PATH", "/tmp/custom/agent.target.json"
    )

    resolved = config.load_config()
    assert resolved.agent_target_path == "/tmp/custom/agent.target.json"


def test_agent_target_path_defaults_beside_the_state(monkeypatch):
    """Without an override the record lives in the state directory."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_AGENT_TARGET_PATH", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/state-dir")

    resolved = config.load_config()
    assert resolved.agent_target_path == "/tmp/state-dir/agent.target.json"


def test_cli_timeout_is_configurable(monkeypatch):
    """A launch can be slower than one pipe write, so its bound is separate."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CLI_TIMEOUT_S", "45")

    resolved = config.load_config()
    assert resolved.cli_timeout_s == 45.0


def test_cli_timeout_falls_back(monkeypatch):
    """An invalid CLI timeout must not become zero and fail every call."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CLI_TIMEOUT_S", "-1")

    resolved = config.load_config()
    assert resolved.cli_timeout_s == config.DEFAULT_CLI_TIMEOUT_S


def test_graceful_wait_is_configurable(monkeypatch):
    """A slow host may need longer than the default to confirm the exit."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S", "25")

    resolved = config.load_config()
    assert resolved.graceful_wait_s == 25.0


def test_graceful_wait_falls_back(monkeypatch):
    """An invalid wait must not become zero and skip the exit confirmation."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_GRACEFUL_WAIT_S", "0")

    resolved = config.load_config()
    assert resolved.graceful_wait_s == config.DEFAULT_GRACEFUL_WAIT_S


def test_media_max_age_default_is_thirty_days(monkeypatch):
    """A received file must outlive the conversation that produced it.

    One hour destroyed a payload before a human could forward or re-read it, so
    the default is 30 days. The value stays a bound: the store is still pruned.
    """
    monkeypatch.delenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", raising=False)

    resolved = config.load_config()
    assert config.DEFAULT_MEDIA_MAX_AGE_S == 2592000.0
    assert resolved.media_max_age_s == 2592000.0


def test_media_max_age_is_configurable(monkeypatch):
    """The retention stays an operator decision, not a hardcoded constant."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", "60")

    resolved = config.load_config()
    assert resolved.media_max_age_s == 60.0


def test_media_max_age_falls_back_when_not_positive(monkeypatch):
    """A zero or negative age would delete every file on the next write."""
    for raw in ("0", "-1", "not-a-number"):
        monkeypatch.setenv("TOPSAILAI_WEIXIN_MEDIA_MAX_AGE_S", raw)

        resolved = config.load_config()
        assert resolved.media_max_age_s == config.DEFAULT_MEDIA_MAX_AGE_S


def test_media_max_age_default_matches_the_media_store():
    """One fact, one value: the config and the store must not drift apart."""
    assert weixin_media.DEFAULT_MEDIA_MAX_AGE_S == config.DEFAULT_MEDIA_MAX_AGE_S


def test_allowlist_is_parsed_and_trimmed(monkeypatch):
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_ALLOWED_USERS", " user-a , user-b ,, "
    )
    assert config.load_config().allowed_users == ("user-a", "user-b")


def test_lock_path_lives_beside_the_state(tmp_path):
    resolved = config.ListenerConfig(
        state_dir=str(tmp_path),
        socket_path=str(tmp_path / "bridge.sock"),
        token_path=str(tmp_path / "credentials.json"),
        log_path=str(tmp_path / "listener.log"),
        log_max_bytes=1024,
        log_backups=1,
        allowed_users=(),
        base_url="",
    )
    assert resolved.lock_path == str(tmp_path / "listener.lock")


def test_log_rotates_and_keeps_bounded_backups(tmp_path):
    log_path = str(tmp_path / "listener.log")
    log = rotating_log.RotatingLog(log_path, max_bytes=200, backups=2)

    for index in range(60):
        log.write(f"line {index} " + "x" * 20)

    files = sorted(
        name for name in os.listdir(tmp_path) if name.startswith("listener.log")
    )
    assert len(files) <= 3
    assert os.path.getsize(log_path) < 400


def test_log_creates_missing_directory(tmp_path):
    log_path = str(tmp_path / "nested" / "listener.log")
    log = rotating_log.RotatingLog(log_path, max_bytes=1024, backups=1)
    log.write("hello")
    assert os.path.exists(log_path)


def test_log_survives_unwritable_path(tmp_path):
    log = rotating_log.RotatingLog(
        str(tmp_path / "missing-dir" / "x.log"), max_bytes=1024, backups=1
    )
    log._path = str(tmp_path / "no-such-dir" / "x.log")
    log.write("hello")


def test_weixin_env_keeps_complete_hook_bindings():
    """Hook bindings live in weixin.env and keep every option in one value."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()

    expected_keys = (
        "TOPSAILAI_WEIXIN_STATE_DIR,"
        "TOPSAILAI_WEIXIN_BRIDGE_SOCKET,"
        "TOPSAILAI_WEIXIN_TIMEOUT_MS"
    )
    assert (
        'TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER="${TOPSAILAI_HOOK_SCRIPTS_'
        'POST_FINAL_ANSWER:-${_weixin_project_dir}/hooks/weixin_reply.py '
        f'timeout=20 env_keys={expected_keys}}}"'
    ) in env_file
    assert (
        'TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE="${TOPSAILAI_HOOK_SCRIPTS_'
        'BEFORE_INPUT_MESSAGE:-${_weixin_project_dir}/hooks/weixin_notice.py '
        f'timeout=10 env_keys={expected_keys}}}"'
    ) in env_file
    assert (
        'TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES="${TOPSAILAI_HOOK_SCRIPTS_'
        'BEFORE_INPUT_YES:-${_weixin_project_dir}/hooks/weixin_notice.py '
        f'timeout=10 env_keys={expected_keys}}}"'
    ) in env_file
    assert (
        'TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_DECISION="${TOPSAILAI_HOOK_SCRIPTS_'
        'BEFORE_INPUT_DECISION:-${_weixin_project_dir}/hooks/weixin_notice.py '
        f'timeout=10 env_keys={expected_keys}}}"'
    ) in env_file


def test_systemd_unit_keeps_only_host_environment():
    """The unit keeps host plumbing; agent settings live in weixin.env."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    unit_path = os.path.join(project_dir, "deploy", "topsailai-weixin.service")
    with open(unit_path, "r", encoding="utf-8") as handle:
        unit = handle.read()

    for moved in (
        "TOPSAILAI_WEIXIN_WORKSPACE",
        "TOPSAILAI_WEIXIN_STATE_DIR",
        "TOPSAILAI_WEIXIN_TOKEN_PATH",
        "TOPSAILAI_WEIXIN_CONTEXT_TOKENS_PATH",
        "TOPSAILAI_INPUT_PIPE_ENABLED",
        "TOPSAILAI_CHAT_MULTI_LINE",
        "TOPSAILAI_HOOK_SCRIPTS_POST_FINAL_ANSWER",
        "TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_MESSAGE",
        "TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_YES",
        "TOPSAILAI_HOOK_SCRIPTS_BEFORE_INPUT_DECISION",
        "TOPSAILAI_PLUGIN_TOOLS",
    ):
        assert f"Environment={moved}=" not in unit, (
            f"{moved} must live in config/weixin.env, not the systemd unit"
        )

    for host_value in (
        "Environment=HOME=__HOME__",
        "Environment=PATH=__TOPSAILAI_BIN_DIR__:",
        "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent-bus-socket",
        "Environment=TOPSAILAI_CMD_ENV_KEYS=DBUS_SESSION_BUS_ADDRESS",
    ):
        assert host_value in unit, f"host setting missing from the unit: {host_value}"


def test_preflight_sources_the_env_file_before_validating_workspace():
    """Preflight must read the workspace from the env file, not the template."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    preflight_path = os.path.join(project_dir, "scripts", "service-preflight.sh")
    with open(preflight_path, "r", encoding="utf-8") as handle:
        preflight = handle.read()

    assert 'ENV_FILE="${4:-}"' in preflight
    assert '. "${ENV_FILE}"' in preflight
    assert preflight.index('. "${ENV_FILE}"') < preflight.index(
        'WORKSPACE_DIR="${TOPSAILAI_WEIXIN_WORKSPACE:-${PROJECT_DIR}/workspace}"'
    )


def test_installer_passes_the_gateway_env_file_to_preflight():
    """The installer validates the same env file ExecStartPre receives."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    installer_path = os.path.join(project_dir, "scripts", "install-service.sh")
    with open(installer_path, "r", encoding="utf-8") as handle:
        installer = handle.read()

    assert 'ENV_FILE="${GATEWAY_DIR}/weixin.env"' in installer
    assert '"${PROJECT_DIR}" "${TOPSAILAI_BIN_DIR}" "${UV_BIN}" "${ENV_FILE}"' in installer
    assert installer.index('ENV_FILE="${GATEWAY_DIR}/weixin.env"') < installer.index(
        '"${PROJECT_DIR}" "${TOPSAILAI_BIN_DIR}" "${UV_BIN}" "${ENV_FILE}"'
    )
    assert "__WORKSPACE_DIR__" not in installer


def test_operator_user_is_the_first_allowlisted_user(monkeypatch):
    """One operator, one spelling: reuse the allowlist instead of a new key.

    The cluster watch trigger already resolves its recipient as the first
    allowlisted user, so the bridge uses the same convention rather than
    introducing a second configuration key for the same concept.
    """
    monkeypatch.setenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", " user-a , user-b ")
    assert config.load_config().operator_user == "user-a"


def test_operator_user_is_empty_without_an_allowlist(monkeypatch):
    """An empty allowlist accepts everyone, so there is no single operator.

    Returning an empty string keeps the fallback disabled instead of guessing
    the first user who ever messaged the bot.
    """
    monkeypatch.delenv("TOPSAILAI_WEIXIN_ALLOWED_USERS", raising=False)
    assert config.load_config().operator_user == ""


def test_bridge_exclude_session_ids_is_parsed_and_trimmed(monkeypatch):
    """The bridge filter list follows the allowlist csv convention."""
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS",
        " wa-self , wa-other ,, ",
    )
    assert config.load_config().bridge_exclude_session_ids == (
        "wa-self",
        "wa-other",
    )


def test_bridge_exclude_session_ids_defaults_to_empty(monkeypatch):
    """No configuration means no filter, keeping the original behaviour."""
    monkeypatch.delenv(
        "TOPSAILAI_WEIXIN_BRIDGE_EXCLUDE_SESSION_IDS", raising=False
    )
    assert config.load_config().bridge_exclude_session_ids == ()


def test_outbound_media_dirs_default_to_workspace_and_media(monkeypatch, tmp_path):
    """Outbound media defaults must stay within bridge-owned working roots."""
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WORKSPACE", str(workspace))
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", str(state_dir))
    monkeypatch.delenv("TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS", raising=False)
    resolved = config.load_config()
    assert resolved.outbound_media_dirs == (
        str(workspace.resolve()),
        str((state_dir / "media").resolve()),
    )


def test_outbound_media_dirs_are_absolute_deduplicated_paths(monkeypatch, tmp_path):
    """Configured roots are normalised once at the configuration boundary."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_OUTBOUND_MEDIA_DIRS",
        f"{first},{second},{first}",
    )
    resolved = config.load_config()
    assert resolved.outbound_media_dirs == (
        str(first.resolve()),
        str(second.resolve()),
    )


def test_receipt_window_defaults_to_five_minutes(monkeypatch):
    """The receipt throttle is on by default, with a five-minute window."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", raising=False)
    resolved = config.load_config()
    assert resolved.receipt_window_s == config.DEFAULT_RECEIPT_WINDOW_S
    assert config.DEFAULT_RECEIPT_WINDOW_S == 300.0


def test_receipt_window_is_configurable(monkeypatch):
    """The operator can change the window without touching code."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", "45")
    resolved = config.load_config()
    assert resolved.receipt_window_s == 45.0


def test_receipt_window_accepts_zero_to_disable(monkeypatch):
    """Zero is meaningful: it disables the throttle instead of falling back."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", "0")
    resolved = config.load_config()
    assert resolved.receipt_window_s == 0.0


def test_receipt_window_falls_back_when_invalid(monkeypatch):
    """A negative or non-numeric window falls back to the default."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", "-5")
    assert config.load_config().receipt_window_s == config.DEFAULT_RECEIPT_WINDOW_S
    monkeypatch.setenv("TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S", "not-a-number")
    assert config.load_config().receipt_window_s == config.DEFAULT_RECEIPT_WINDOW_S


def test_weixin_env_template_declares_the_receipt_window():
    """The template carries the key with its default, so operators can find it."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    assert (
        'TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S="${TOPSAILAI_WEIXIN_RECEIPT_WINDOW_S:-300}"'
    ) in env_file


def test_watcher_defaults_are_on(monkeypatch):
    """The watcher is on by default, with the documented interval and transition."""
    for name in (
        "TOPSAILAI_WEIXIN_WATCHER_ENABLED",
        "TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S",
        "TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS",
        "TOPSAILAI_WEIXIN_WATCHER_STATE_PATH",
        "TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED",
        "TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR",
        "TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S",
        "TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/state-dir")

    resolved = config.load_config()
    assert resolved.watcher_enabled is True
    assert resolved.watcher_interval_s == config.DEFAULT_WATCHER_INTERVAL_S
    assert resolved.watcher_transitions == config.DEFAULT_WATCHER_TRANSITIONS
    assert resolved.watcher_state_path == "/tmp/state-dir/cluster_watcher.json"
    assert resolved.watcher_hooks_enabled is True
    assert resolved.watcher_hooks_dir == "/tmp/state-dir/state_hooks"
    assert resolved.watcher_hook_timeout_s == config.DEFAULT_WATCHER_HOOK_TIMEOUT_S
    assert resolved.watcher_hook_budget_s == config.DEFAULT_WATCHER_HOOK_BUDGET_S


def test_watcher_is_configurable(monkeypatch):
    """Every watcher key is read from the environment."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_ENABLED", "0")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S", "30")
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS", "running_to_waiting_input,failed_to_running"
    )
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_STATE_PATH", "/tmp/w.json")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED", "0")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR", "/tmp/hooks")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S", "5")
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S", "20")

    resolved = config.load_config()
    assert resolved.watcher_enabled is False
    assert resolved.watcher_interval_s == 30.0
    assert resolved.watcher_transitions == "running_to_waiting_input,failed_to_running"
    assert resolved.watcher_state_path == "/tmp/w.json"
    assert resolved.watcher_hooks_enabled is False
    assert resolved.watcher_hooks_dir == "/tmp/hooks"
    assert resolved.watcher_hook_timeout_s == 5.0
    assert resolved.watcher_hook_budget_s == 20.0

def test_watcher_interval_falls_back_when_invalid(monkeypatch):
    """A non-positive or non-numeric interval falls back to the default."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S", "-5")
    assert config.load_config().watcher_interval_s == config.DEFAULT_WATCHER_INTERVAL_S
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S", "not-a-number")
    assert config.load_config().watcher_interval_s == config.DEFAULT_WATCHER_INTERVAL_S


def test_watcher_transitions_empty_falls_back(monkeypatch):
    """An empty transition value falls back to the default, not to "report nothing"."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS", "   ")
    assert config.load_config().watcher_transitions == config.DEFAULT_WATCHER_TRANSITIONS


def test_weixin_env_template_declares_the_watcher_keys():
    """The template carries the watcher keys and the reaction keys with their defaults."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_ENABLED="${TOPSAILAI_WEIXIN_WATCHER_ENABLED:-1}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S="${TOPSAILAI_WEIXIN_WATCHER_INTERVAL_S:-10}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS="${TOPSAILAI_WEIXIN_WATCHER_TRANSITIONS:-running_to_waiting_input}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_STATE_PATH="${TOPSAILAI_WEIXIN_WATCHER_STATE_PATH:-${TOPSAILAI_WEIXIN_STATE_DIR}/cluster_watcher.json}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED="${TOPSAILAI_WEIXIN_WATCHER_HOOKS_ENABLED:-1}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR="${TOPSAILAI_WEIXIN_WATCHER_HOOKS_DIR:-${TOPSAILAI_WEIXIN_STATE_DIR}/state_hooks}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S="${TOPSAILAI_WEIXIN_WATCHER_HOOK_TIMEOUT_S:-10}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S="${TOPSAILAI_WEIXIN_WATCHER_HOOK_BUDGET_S:-30}"'
    ) in env_file


def test_load_timeout_defaults_and_is_configurable(monkeypatch):
    """`/load` has a short default budget and an operator override."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_LOAD_TIMEOUT_S", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/state-dir")

    resolved = config.load_config()
    assert resolved.load_timeout_s == config.DEFAULT_LOAD_TIMEOUT_S
    assert config.DEFAULT_LOAD_TIMEOUT_S == 2.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_LOAD_TIMEOUT_S", "0.5")
    assert config.load_config().load_timeout_s == 0.5


def test_weixin_env_template_declares_the_load_timeout():
    """The template carries the `/load` budget with its default."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    assert (
        'TOPSAILAI_WEIXIN_LOAD_TIMEOUT_S="${TOPSAILAI_WEIXIN_LOAD_TIMEOUT_S:-2}"'
    ) in env_file


def test_watcher_recheck_delay_defaults_and_is_configurable(monkeypatch):
    """The waiting_input confirmation delay defaults to 30 s and accepts zero."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", "/tmp/state-dir")

    assert config.load_config().watcher_recheck_delay_s == 30.0
    assert config.DEFAULT_WATCHER_RECHECK_DELAY_S == 30.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S", "0")
    assert config.load_config().watcher_recheck_delay_s == 0.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S", "45")
    assert config.load_config().watcher_recheck_delay_s == 45.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S", "-5")
    assert config.load_config().watcher_recheck_delay_s == 30.0

    monkeypatch.setenv("TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S", "not-a-number")
    assert config.load_config().watcher_recheck_delay_s == 30.0


def test_weixin_env_template_declares_the_watcher_recheck_delay():
    """The template carries the confirmation delay with its default."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    assert (
        'TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S="${TOPSAILAI_WEIXIN_WATCHER_RECHECK_DELAY_S:-30}"'
    ) in env_file
def test_connect_marker_defaults_to_on_and_beside_the_state(monkeypatch, tmp_path):
    """The marker check is on by default and the marker lives in the state dir."""
    monkeypatch.delenv("TOPSAILAI_WEIXIN_CONNECT_MARKER", raising=False)
    monkeypatch.delenv("TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH", raising=False)
    monkeypatch.setenv("TOPSAILAI_WEIXIN_STATE_DIR", str(tmp_path))

    resolved = config.load_config()
    assert resolved.connect_marker_enabled is True
    assert resolved.resolved_connect_marker_path == str(tmp_path / "connect.enabled")


def test_connect_marker_switch_and_path_are_configurable(monkeypatch):
    """An explicit switch and path replace the defaults."""
    monkeypatch.setenv("TOPSAILAI_WEIXIN_CONNECT_MARKER", "0")
    monkeypatch.setenv(
        "TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH", "/tmp/custom/connect.marker"
    )

    resolved = config.load_config()
    assert resolved.connect_marker_enabled is False
    assert resolved.resolved_connect_marker_path == "/tmp/custom/connect.marker"


def test_weixin_env_template_declares_the_connect_marker_keys():
    """The template carries the marker keys with their defaults."""
    project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    env_path = os.path.join(project_dir, "config", "weixin.env")
    with open(env_path, "r", encoding="utf-8") as handle:
        env_file = handle.read()
    assert (
        'TOPSAILAI_WEIXIN_CONNECT_MARKER="${TOPSAILAI_WEIXIN_CONNECT_MARKER:-1}"'
    ) in env_file
    assert (
        'TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH="${TOPSAILAI_WEIXIN_CONNECT_MARKER_PATH:-${TOPSAILAI_WEIXIN_STATE_DIR}/connect.enabled}"'
    ) in env_file