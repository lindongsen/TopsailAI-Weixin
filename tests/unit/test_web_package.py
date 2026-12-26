'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Unit tests for the web channel's own deb package.

The web channel ships as a separate package with its own unit, its own config
template and its own lifecycle, so the properties worth pinning are the ones
that decide whether an install ends with a running service and whether the
listener package stays untouched:

1. The package declares the listener as a dependency, installs under its own
   root, and declares its config template as a conffile.
2. The unit loads the environment the same way the listener unit does: bash
   sources the gateway weixin.env first and the web template second, so the
   listen address and the port come from the file and are never hardcoded.
3. postinst enables and starts the unit, and runs as the listener's account,
   because the bridge socket is mode 0600 and owned by that account.
4. prerm stops and removes the unit on remove and purge, and leaves it alone on
   upgrade.
5. The listener package no longer ships `web/`: the channel has one owner.

The environment-loading tests run the real bash line from the unit, so the
`${VAR:-default}` semantics are exercised rather than asserted as text.
'''

import os
import re
import shutil
import subprocess

import pytest

import web_config

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MAKEFILE_PATH = os.path.join(PROJECT_DIR, "Makefile")
CONTROL_PATH = os.path.join(PROJECT_DIR, "deploy", "deb-web", "control")
CONFFILES_PATH = os.path.join(PROJECT_DIR, "deploy", "deb-web", "conffiles")
POSTINST_PATH = os.path.join(PROJECT_DIR, "deploy", "deb-web", "postinst")
PRERM_PATH = os.path.join(PROJECT_DIR, "deploy", "deb-web", "prerm")
UNIT_PATH = os.path.join(PROJECT_DIR, "deploy", "topsailai-weixin-web.service")
WEB_ENV_PATH = os.path.join(PROJECT_DIR, "config", "weixin-web.env")
LISTENER_ENV_PATH = os.path.join(PROJECT_DIR, "config", "weixin.env")

WEB_PACKAGE = "topsailai-weixin-web"
WEB_INSTALL_DIR = "/opt/topsailai-weixin-web"
UNIT_NAME = "topsailai-weixin-web.service"


def _read(path: str) -> str:
    """Return one file's content as text.

    Args:
        path (str): Absolute path of the file.

    Returns:
        str: The file content.
    """
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _directives(text: str) -> str:
    """Return the non-comment lines of a unit or script.

    A comment that explains why a value is absent must not read as the value
    itself, so the assertions look at the effective lines only.

    Args:
        text (str): The file content.

    Returns:
        str: The content with comment lines removed.
    """
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _exec_start(unit: str) -> str:
    """Return the ExecStart command line of the unit template.

    Args:
        unit (str): The unit template content.

    Returns:
        str: The command after `ExecStart=`.
    """
    line = next(
        line for line in unit.splitlines() if line.startswith("ExecStart=")
    )
    return line[len("ExecStart="):]


def _render_exec_start(tmp_path, gateway_env: str, web_env: str) -> str:
    """Render the unit's ExecStart against temporary directories.

    The command is rewritten so it prints the environment instead of starting
    the server, which is what proves the sourcing order and the defaults.

    Args:
        tmp_path: The pytest temporary directory.
        gateway_env (str): Content of the gateway weixin.env, or "" for none.
        web_env (str): Content of the web template.

    Returns:
        str: The rendered command line.
    """
    web_dir = tmp_path / "web-install"
    listener_dir = tmp_path / "listener-install"
    gateway_dir = tmp_path / "gateway"
    (web_dir / "config").mkdir(parents=True)
    listener_dir.mkdir()
    gateway_dir.mkdir()
    (web_dir / "config" / "weixin-web.env").write_text(web_env, encoding="utf-8")
    if gateway_env:
        (gateway_dir / "weixin.env").write_text(gateway_env, encoding="utf-8")

    command = _exec_start(_read(UNIT_PATH))
    command = command.replace("__WEB_DIR__", str(web_dir))
    command = command.replace("__LISTENER_DIR__", str(listener_dir))
    command = command.replace("__GATEWAY_DIR__", str(gateway_dir))
    command = command.replace(
        "exec /usr/bin/python3 web/web_server.py", "env"
    )
    return command


def _run_env(tmp_path, gateway_env: str, web_env: str, extra_env=None) -> dict:
    """Run the unit's environment line and return the resulting environment.

    Args:
        tmp_path: The pytest temporary directory.
        gateway_env (str): Content of the gateway weixin.env, or "" for none.
        web_env (str): Content of the web template.
        extra_env (dict | None): Variables exported before the command runs.

    Returns:
        dict: The environment the server would have received.
    """
    command = _render_exec_start(tmp_path, gateway_env, web_env)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    env.update(extra_env or {})
    result = subprocess.run(
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    parsed = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            parsed[name] = value
    return parsed


def test_package_control_declares_the_listener_dependency():
    """The web package depends on the listener, because the socket is its own."""
    control = _read(CONTROL_PATH)

    assert f"Package: {WEB_PACKAGE}" in control
    depends = next(
        line for line in control.splitlines() if line.startswith("Depends:")
    )
    for name in ("topsailai-weixin", "python3", "systemd", "bash"):
        assert name in depends, f"{name} missing from Depends: {depends}"
    assert "Version: __VERSION__" in control
    assert "Architecture: __ARCH__" in control
    assert "__INSTALL_DIR__" in control


def test_package_conffiles_declares_the_web_template():
    """The operator's web settings must survive an upgrade."""
    conffiles = _read(CONFFILES_PATH)

    assert conffiles.strip() == "__INSTALL_DIR__/config/weixin-web.env"


def test_unit_runs_the_system_interpreter_without_uv():
    """The channel is stdlib-only, so the unit needs no virtualenv."""
    unit = _directives(_read(UNIT_PATH))

    assert "exec /usr/bin/python3 web/web_server.py" in unit
    assert "uv " not in unit
    assert "WorkingDirectory=__WEB_DIR__" in unit
    assert "User=__USER__" in unit
    assert "Environment=HOME=__HOME__" in unit
    assert "Restart=always" in unit
    assert "WantedBy=multi-user.target" in unit
    assert "SyslogIdentifier=topsailai-weixin-web" in unit
    assert "PrivateTmp=no" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "After=network-online.target topsailai-weixin.service" in unit


def test_unit_sources_the_gateway_env_before_the_web_template():
    """The gateway file wins over the web template's defaults."""
    command = _exec_start(_read(UNIT_PATH))

    assert "set -a" in command
    assert "set +a" in command
    gateway_index = command.index("__GATEWAY_DIR__/weixin.env")
    web_index = command.index("__WEB_DIR__/config/weixin-web.env")
    assert gateway_index < web_index, "the gateway env must be sourced first"
    assert "if [ -f __GATEWAY_DIR__/weixin.env ]" in command


def test_unit_hardcodes_neither_the_host_nor_the_port():
    """Both values come from the env file, so the unit names neither."""
    unit = _directives(_read(UNIT_PATH))

    assert "TOPSAILAI_WEIXIN_WEB_HOST" not in unit
    assert "TOPSAILAI_WEIXIN_WEB_PORT" not in unit
    assert "8787" not in unit
    assert "127.0.0.1" not in unit


def test_web_env_template_declares_the_channel_keys_with_code_defaults():
    """Every web key is declared with the default the code itself uses."""
    template = _read(WEB_ENV_PATH)

    expected = {
        "TOPSAILAI_WEIXIN_WEB_HOST": web_config.DEFAULT_HOST,
        "TOPSAILAI_WEIXIN_WEB_PORT": str(web_config.DEFAULT_PORT),
        "TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES": str(web_config.DEFAULT_MAX_MESSAGES),
        "TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS": ",".join(
            web_config.DEFAULT_ALLOWED_HOSTS
        ),
    }
    for name, default in expected.items():
        line = f'{name}="${{{name}:-{default}}}"'
        assert line in template, f"missing declaration: {line}"


def test_listener_env_no_longer_declares_the_web_keys():
    """One owner per setting: the web keys live in the web template only."""
    listener_env = _read(LISTENER_ENV_PATH)

    for name in (
        "TOPSAILAI_WEIXIN_WEB_HOST",
        "TOPSAILAI_WEIXIN_WEB_PORT",
        "TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES",
        "TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS",
    ):
        assert f'{name}="' not in listener_env, (
            f"{name} must live in config/weixin-web.env, not config/weixin.env"
        )


def test_unit_environment_yields_the_code_defaults(tmp_path):
    """An empty gateway file still starts the channel on the code defaults."""
    env = _run_env(tmp_path, "", _read(WEB_ENV_PATH))

    assert env["TOPSAILAI_WEIXIN_WEB_HOST"] == web_config.DEFAULT_HOST
    assert env["TOPSAILAI_WEIXIN_WEB_PORT"] == str(web_config.DEFAULT_PORT)
    assert env["TOPSAILAI_WEIXIN_WEB_MAX_MESSAGES"] == str(
        web_config.DEFAULT_MAX_MESSAGES
    )
    assert env["TOPSAILAI_WEIXIN_WEB_ALLOWED_HOSTS"] == ",".join(
        web_config.DEFAULT_ALLOWED_HOSTS
    )


def test_unit_environment_lets_the_gateway_file_override_the_port(tmp_path):
    """A port set in the gateway file wins over the web template's default."""
    gateway_env = 'TOPSAILAI_WEIXIN_WEB_PORT="${TOPSAILAI_WEIXIN_WEB_PORT:-9999}"\n'
    env = _run_env(tmp_path, gateway_env, _read(WEB_ENV_PATH))

    assert env["TOPSAILAI_WEIXIN_WEB_PORT"] == "9999"
    assert env["TOPSAILAI_WEIXIN_WEB_HOST"] == web_config.DEFAULT_HOST


def test_unit_environment_lets_an_exported_value_win(tmp_path):
    """An explicit export stays authoritative over both files."""
    env = _run_env(
        tmp_path,
        "",
        _read(WEB_ENV_PATH),
        extra_env={"TOPSAILAI_WEIXIN_WEB_PORT": "9123"},
    )

    assert env["TOPSAILAI_WEIXIN_WEB_PORT"] == "9123"


def test_unit_environment_does_not_leak_the_shell_helpers(tmp_path):
    """PROJECT_DIR and GATEWAY_DIR are shell variables, not exported ones."""
    env = _run_env(tmp_path, "", _read(WEB_ENV_PATH))

    assert "PROJECT_DIR" not in env
    assert "GATEWAY_DIR" not in env


def test_postinst_enables_and_starts_the_unit():
    """Installing the package must leave the channel running."""
    postinst = _read(POSTINST_PATH)

    assert 'UNIT_NAME="topsailai-weixin-web.service"' in postinst
    assert 'UNIT_TARGET="/etc/systemd/system/${UNIT_NAME}"' in postinst
    assert "systemctl daemon-reload" in postinst
    assert 'systemctl enable "${UNIT_NAME}"' in postinst
    assert 'systemctl start "${UNIT_NAME}"' in postinst
    assert 'systemctl restart "${UNIT_NAME}"' in postinst
    assert 'systemctl is-active --quiet "${UNIT_NAME}"' in postinst


def test_postinst_runs_as_the_listener_account():
    """The bridge socket is mode 0600, so the channel needs the same account."""
    postinst = _read(POSTINST_PATH)

    assert 'LISTENER_UNIT="/etc/systemd/system/topsailai-weixin.service"' in postinst
    assert "sed -n 's/^User=//p'" in postinst
    assert 'RUN_USER="root"' in postinst
    assert "getent passwd" in postinst


def test_postinst_renders_every_placeholder():
    """A placeholder left in the installed unit would break the service."""
    postinst = _read(POSTINST_PATH)
    unit = _read(UNIT_PATH)

    placeholders = set(re.findall(r"__[A-Z_]+__", unit))
    assert placeholders, "the unit template carries no placeholder"
    for placeholder in placeholders:
        assert placeholder in postinst, f"postinst does not substitute {placeholder}"


def test_prerm_stops_and_removes_the_unit_on_remove():
    """A unit that outlives its package fails at every boot."""
    prerm = _read(PRERM_PATH)

    assert "remove|purge|deconfigure)" in prerm
    assert 'systemctl stop "${UNIT_NAME}"' in prerm
    assert 'systemctl disable "${UNIT_NAME}"' in prerm
    assert 'rm -f "${UNIT_TARGET}"' in prerm
    assert "systemctl daemon-reload" in prerm


def test_prerm_leaves_the_unit_alone_on_upgrade():
    """An upgrade restarts the service in postinst, so prerm must not stop it."""
    prerm = _read(PRERM_PATH)

    upgrade_branch = prerm.split("upgrade|failed-upgrade", 1)[1]
    assert "systemctl stop" not in upgrade_branch.split("esac", 1)[0]


def test_makefile_builds_the_web_package_separately():
    """The web package has its own staging tree, deb and verify target."""
    makefile = _read(MAKEFILE_PATH)

    assert f"WEB_PACKAGE := {WEB_PACKAGE}" in makefile
    assert "WEB_INSTALL_DIR := /opt/$(WEB_PACKAGE)" in makefile
    assert "package-web:" in makefile
    assert "deb-web: package-web" in makefile
    assert "verify-web-package: deb-web" in makefile
    assert "deploy-web: verify-web-package" in makefile


def test_makefile_web_payload_carries_the_channel_and_its_bridge_client():
    """The channel imports the shared bridge client, so it must ship with it."""
    makefile = _read(MAKEFILE_PATH)
    channel_payload = makefile.split("PAYLOAD_WEB :=", 1)[1].split("\n\n", 1)[0]
    web_payload = makefile.split("WEB_PAYLOAD :=", 1)[1].split("\n\n", 1)[0]

    for path in (
        "web/web_config.py",
        "web/web_bridge.py",
        "web/web_page.py",
        "web/web_server.py",
    ):
        assert path in channel_payload, f"{path} missing from PAYLOAD_WEB"
    assert "$(PAYLOAD_WEB)" in web_payload
    for path in (
        "plugin_weixin/weixin_bridge.py",
        "config/weixin-web.env",
        "deploy/topsailai-weixin-web.service",
    ):
        assert path in web_payload, f"{path} missing from WEB_PAYLOAD"


def test_listener_payload_no_longer_ships_the_web_channel():
    """The channel has one owner: installing the listener ships no second process."""
    makefile = _read(MAKEFILE_PATH)
    payload_line = next(
        line for line in makefile.splitlines() if line.startswith("PAYLOAD :=")
    )

    assert "$(PAYLOAD_WEB)" not in payload_line


def test_rendered_unit_passes_systemd_analyze(tmp_path):
    """The rendered unit must be accepted by systemd itself."""
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze is not installed")

    rendered = _read(UNIT_PATH)
    for placeholder, value in (
        ("__WEB_DIR__", WEB_INSTALL_DIR),
        ("__LISTENER_DIR__", "/opt/topsailai-weixin"),
        ("__GATEWAY_DIR__", "/var/lib/topsailai/gateway/topsailai-weixin"),
        ("__USER__", "root"),
        ("__HOME__", "/var/lib/topsailai"),
    ):
        rendered = rendered.replace(placeholder, value)
    unit_file = tmp_path / UNIT_NAME
    unit_file.write_text(rendered, encoding="utf-8")

    result = subprocess.run(
        [analyze, "verify", str(unit_file)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
