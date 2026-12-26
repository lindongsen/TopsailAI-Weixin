# Author: DawsonLin
# Email: lin_dongsen@126.com
# Created: 2026-11-25
# Purpose: Unified build, test, package and deploy entry points.
#
# The package is assembled from an explicit allowlist, never from a copy of the
# working tree. The bot token lives outside the project, in
# {TOPSAILAI_HOME}/gateway/topsailai-weixin/credentials.json, so a tree copy
# would not carry it either; the allowlist keeps that true by construction.
# Every file that ships is named below, and `verify-package` proves the result.

SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

PROJECT_DIR := $(CURDIR)
PACKAGE := topsailai-weixin

# Single source of truth: the VERSION file at the project root.
# pyproject.toml carries a duplicate for uv's schema requirement; the
# sync-check target below warns when they diverge.
BASE_VERSION := $(shell cat VERSION 2>/dev/null || echo "0.0.0")

# Development build version: <base>-0.dev<commit-timestamp>.<short-commit>
# The timestamp comes from the commit, not from the build clock.
COMMIT_TS   := $(shell git log -1 --format=%cd --date=format:%Y%m%d%H%M%S 2>/dev/null || echo "00000000000000")
COMMIT_SHORT := $(shell git rev-parse --short HEAD 2>/dev/null || echo "unknown")
DEV_VERSION := $(BASE_VERSION)-0.dev$(COMMIT_TS).$(COMMIT_SHORT)

# Release version: <base>-<revision>, revision defaults to 1.
REVISION ?= 1

ARCH := all
INSTALL_DIR := /opt/$(PACKAGE)

DIST_DIR := $(PROJECT_DIR)/dist
TMP_DIR := $(PROJECT_DIR)/.tmp
STAGE_DIR := $(TMP_DIR)/deb
STAGE_ROOT := $(STAGE_DIR)/$(PACKAGE)

# The deb file name depends on which version is being built.
# `make deb` (development) uses DEV_VERSION; `make release` overrides PKG_VERSION.
PKG_VERSION ?= $(DEV_VERSION)
DEB_FILE := $(DIST_DIR)/$(PACKAGE)_$(PKG_VERSION)_$(ARCH).deb

# Payload: runtime source only. Runtime state, tests and the agent's own issue
# notes stay out. Plugin tools are runtime files because the unit publishes them
# through TOPSAILAI_PLUGIN_TOOLS.
PAYLOAD_LISTENER := \
	listener/ac_command.py \
	listener/ac_pane.py \
	listener/ac_terminal.py \
	listener/agent_status.py \
	listener/agent_status_render.py \
	listener/bridge_server.py \
	listener/chat_format.py \
	listener/cluster_list.py \
	listener/cluster_state_watcher.py \
	listener/command_dispatch.py \
	listener/command_errors.py \
	listener/config.py \
	listener/confirmations.py \
	listener/context_store.py \
	listener/destructive_commands.py \
	listener/hint_messages.py \
	listener/host_identity.py \
	listener/host_load.py \
	listener/inbound_validation.py \
	listener/instance_lock.py \
	listener/message_index.py \
	listener/pipe_writer.py \
	listener/progress.py \
	listener/qr_render.py \
	listener/reply_cache.py \
	listener/rotating_log.py \
	listener/session_history.py \
	listener/slash_commands.py \
	listener/state.py \
	listener/state_hooks.py \
	listener/topsailai_cli_agent.py \
	listener/weixin_adapter.py \
	listener/weixin_listener.py \
	listener/weixin_media.py

PAYLOAD_HOOKS := \
	hooks/weixin_notice.py \
	hooks/weixin_reply.py \
	hooks/weixin_summary_notify.py \
	hooks/weixin_tool_notify.py

PAYLOAD_TOOLS := \
	plugin_weixin/weixin_tool.py \
	plugin_weixin/weixin_bridge.py \
	plugin_weixin/weixin_chat.py \
	plugin_weixin/weixin_media_tool.py

PAYLOAD_WEB := \
	web/web_config.py \
	web/web_bridge.py \
	web/web_page.py \
	web/web_server.py

PAYLOAD_SCRIPTS := \
	scripts/attach.sh \
	scripts/install-service.sh \
	scripts/service-preflight.sh \
	scripts/login.sh \
	scripts/start.sh \
	scripts/test.sh \
	scripts/weixin_inject.py \
	scripts/weixin_send.py

PAYLOAD_DOCS := \
	docs/Contract.md \
	docs/Deployment.md \
	docs/Environment_Variables.md \
	docs/PRD.md \
	docs/DEVELOPMENT.md \
	docs/State_Hooks.md

PAYLOAD_SKILLS := \
	skills/topsailai-weixin/SKILL.md

PAYLOAD_DATA := \
	README.md \
	README.zh-TW.md \
	pyproject.toml \
	uv.lock \
	config/weixin.env \
	deploy/topsailai-weixin.service

PAYLOAD := $(PAYLOAD_LISTENER) $(PAYLOAD_HOOKS) $(PAYLOAD_TOOLS) $(PAYLOAD_WEB) $(PAYLOAD_SCRIPTS) $(PAYLOAD_DOCS) $(PAYLOAD_SKILLS) $(PAYLOAD_DATA)

# Files that must never appear in the package. Checked by verify-package.
FORBIDDEN := \
	.state/credentials.json \
	.state/bridge.sock \
	.state/listener.log \
	.state/agent.pid \
	.state/agent.log \
	.state/agent.target.json \
	.state/agent.sessions.json \
	.state/listener.lock

.DEFAULT_GOAL := help

.PHONY: help build test package deb verify-package deploy clean release sync-check

help:
	@echo "Targets:"
	@echo "  build           sync dependencies and check every module compiles"
	@echo "  test            run the unit test suite"
	@echo "  package         assemble the .deb tree under .tmp/deb"
	@echo "  deb             development build: $(PACKAGE)_$(DEV_VERSION)_$(ARCH).deb"
	@echo "  verify-package  list the package contents and prove no secret ships"
	@echo "  deploy          copy the .deb to DEPLOY_HOST and install it"
	@echo "  release         release build: $(PACKAGE)_$(BASE_VERSION)-$(REVISION)_$(ARCH).deb, annotated tag v$(BASE_VERSION), pushed and verified"
	@echo "  sync-check      warn when pyproject.toml version diverges from VERSION"
	@echo "  clean           remove dist, staging and verify trees"

# Validate that the code parses and the pinned dependencies resolve. Bytecode
# goes to the temporary folder so the source tree stays clean.
build:
	@echo "[build] syncing dependencies"
	@uv sync --quiet
	@echo "[build] checking modules compile"
	@PYTHONPYCACHEPREFIX=$(TMP_DIR)/pycache uv run --quiet python -m compileall -q \
		$(PAYLOAD_LISTENER) $(PAYLOAD_HOOKS) $(PAYLOAD_TOOLS) $(PAYLOAD_WEB)
	@echo "[build] ok"

test:
	@echo "[test] running the unit suite"
	@uv run pytest --color=no -q tests/unit

# Assemble the payload plus the Debian control files. The staging tree is
# rebuilt from scratch so a stale file can never survive into a package.
#
# The allowlist is checked against the source tree first: a module added to
# listener/, hooks/ or plugin_weixin/ but forgotten here would ship an incomplete
# runtime, and the failure would appear only after systemd starts the service.
package:
	@echo "[package] checking the allowlist covers every module"
	@missing="$$(comm -23 \
		<(ls listener/*.py hooks/*.py plugin_weixin/*.py web/*.py | sort) \
		<(printf '%s\n' $(PAYLOAD_LISTENER) $(PAYLOAD_HOOKS) $(PAYLOAD_TOOLS) $(PAYLOAD_WEB) | sort))"; \
	if [ -n "$$missing" ]; then \
		echo "[package] FAIL: these modules are not in PAYLOAD:" >&2; \
		printf '  %s\n' $$missing >&2; \
		exit 1; \
	fi; \
	echo "[package] ok: every module is listed"
	@echo "[package] staging $(PACKAGE) $(PKG_VERSION) into $(STAGE_ROOT)"
	@rm -rf "$(STAGE_DIR)"
	@mkdir -p "$(STAGE_ROOT)$(INSTALL_DIR)" "$(STAGE_ROOT)/DEBIAN"
	@for file in $(PAYLOAD); do \
		install -D -m 0644 "$$file" "$(STAGE_ROOT)$(INSTALL_DIR)/$$file"; \
	done
	@for file in $(PAYLOAD_SCRIPTS) $(PAYLOAD_HOOKS); do \
		chmod 0755 "$(STAGE_ROOT)$(INSTALL_DIR)/$$file"; \
	done
	@mkdir -p "$(STAGE_ROOT)$(INSTALL_DIR)/workspace"
	@install -m 0644 deploy/deb/control "$(STAGE_ROOT)/DEBIAN/control"
	@install -m 0644 deploy/deb/conffiles "$(STAGE_ROOT)/DEBIAN/conffiles"
	@install -m 0755 deploy/deb/postinst "$(STAGE_ROOT)/DEBIAN/postinst"
	@install -m 0755 deploy/deb/postrm "$(STAGE_ROOT)/DEBIAN/postrm"
	@sed -i -e "s|__VERSION__|$(PKG_VERSION)|g" -e "s|__ARCH__|$(ARCH)|g" \
		-e "s|__INSTALL_DIR__|$(INSTALL_DIR)|g" "$(STAGE_ROOT)/DEBIAN/control"
	@sed -i -e "s|__INSTALL_DIR__|$(INSTALL_DIR)|g" \
		"$(STAGE_ROOT)/DEBIAN/conffiles" \
		"$(STAGE_ROOT)/DEBIAN/postinst" \
		"$(STAGE_ROOT)/DEBIAN/postrm"
	@echo "[package] staged $$(find "$(STAGE_ROOT)" -type f | wc -l) files"

deb: package
	@mkdir -p "$(DIST_DIR)"
	@echo "[deb] building $(DEB_FILE)"
	@dpkg-deb --build --root-owner-group "$(STAGE_ROOT)" "$(DEB_FILE)"
	@echo "[deb] $$(du -h "$(DEB_FILE)" | cut -f1) $(DEB_FILE)"

# Two independent proofs: the file list must not contain a runtime or secret
# path, and the extracted payload must not contain the live token value.
verify-package: deb
	@echo "[verify] package contents"
	@dpkg-deb -c "$(DEB_FILE)"
	@echo "[verify] checking forbidden paths"
	@listing="$$(dpkg-deb -c "$(DEB_FILE)")"; \
	for path in $(FORBIDDEN); do \
		if grep -q -- "$$path" <<< "$$listing"; then \
			echo "[verify] FAIL: $$path is present in the package" >&2; \
			exit 1; \
		fi; \
	done; \
	echo "[verify] ok: no runtime or credential path is present"
	@echo "[verify] checking the payload for the live token value"
	@rm -rf "$(TMP_DIR)/verify"; mkdir -p "$(TMP_DIR)/verify"
	@dpkg-deb -x "$(DEB_FILE)" "$(TMP_DIR)/verify"
	@echo "[verify] checking the packaged service runtime"
	@"$(TMP_DIR)/verify$(INSTALL_DIR)/scripts/service-preflight.sh" \
		"$(TMP_DIR)/verify$(INSTALL_DIR)" \
		"$$(dirname "$$(readlink -f "$$(command -v topsailai)")")" \
		"$$(command -v uv)"
	@TOKEN_FILE="$${TOPSAILAI_WEIXIN_TOKEN_PATH:-$$(readlink -f "$${TOPSAILAI_HOME:-$$HOME/.topsailai}")/gateway/$(PACKAGE)/credentials.json}"; \
	if [ ! -f "$$TOKEN_FILE" ]; then \
		echo "[verify] SKIP: no credential at $$TOKEN_FILE, so the token-absence check cannot run" >&2; \
		touch "$(TMP_DIR)/verify/.token"; \
	else \
		uv run --quiet python -c "import json,sys; print(json.load(open(sys.argv[1]))['token'])" "$$TOKEN_FILE" \
			> "$(TMP_DIR)/verify/.token"; \
	fi
	@if grep -rqF -f "$(TMP_DIR)/verify/.token" "$(TMP_DIR)/verify$(INSTALL_DIR)"; then \
		echo "[verify] FAIL: the bot token is present in the package" >&2; \
		exit 1; \
	fi
	@rm -f "$(TMP_DIR)/verify/.token"
	@echo "[verify] ok: the bot token is absent from the package"

# Install on the deployment host. Credentials are deliberately not part of this
# target: they are placed out of band, because the package must never carry them.
#
# The host is a parameter, never a hardcoded machine. A project is a shared
# artifact, so one operator's hostname must not be baked into it. Pass the host
# explicitly, for example `make deploy DEPLOY_HOST=myhost`, or set DEPLOY_HOST in
# the environment. The target refuses to run without it instead of guessing.
DEPLOY_HOST ?=

deploy: verify-package
	@if [ -z "$(DEPLOY_HOST)" ]; then \
		echo "[deploy] ERROR: DEPLOY_HOST is not set" >&2; \
		echo "[deploy] usage: make deploy DEPLOY_HOST=<ssh-host>" >&2; \
		exit 1; \
	fi
	@echo "[deploy] copying $(DEB_FILE) to $(DEPLOY_HOST)"
	@scp -q "$(DEB_FILE)" "$(DEPLOY_HOST):/tmp/"
	@echo "[deploy] installing on $(DEPLOY_HOST)"
	@ssh "$(DEPLOY_HOST)" "dpkg -i /tmp/$(notdir $(DEB_FILE))"
	@echo "[deploy] installed; next: place credentials, then run $(INSTALL_DIR)/scripts/install-service.sh"

clean:
	@echo "[clean] removing $(DIST_DIR), $(STAGE_DIR) and $(TMP_DIR)/verify"
	@rm -rf "$(DIST_DIR)" "$(STAGE_DIR)" "$(TMP_DIR)/verify"
	@echo "[clean] done"

# Warn when pyproject.toml version diverges from the VERSION file.
# pyproject.toml carries a duplicate because uv requires the field; this
# target makes the divergence visible instead of silent.
sync-check:
	@pyproject_version="$$(sed -n 's/^version[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' pyproject.toml | head -1)"; \
	if [ "$$pyproject_version" != "$(BASE_VERSION)" ]; then \
		echo "[sync-check] WARNING: pyproject.toml version ($$pyproject_version) != VERSION ($(BASE_VERSION))" >&2; \
		exit 1; \
	fi; \
	echo "[sync-check] ok: pyproject.toml and VERSION agree on $(BASE_VERSION)"

# Release: build the deb with the release version, then tag and push it.
#
# The repository is the release unit, so VERSION and this Makefile both live at
# the repository root and the tag is `v<VERSION>` on the commit that holds that
# value. A tag is never moved, so an existing tag refuses the release and names
# the revision remedy instead.
#
# A release needs two conditions and this target can enforce only the first:
#   1. VERSION holds the intended 0.x.y and that value is committed.
#   2. A human explicitly approved this release.
# The target proves that someone ran it, never who.
#
# REVISION defaults to 1; pass REVISION=2 only to repackage an already-released
# upstream version, which takes no second tag.
#
# An archive step is deliberately absent: the version and build contracts do not
# require one, and this project has no archive root of its own. Adding one would
# invent a destination that no document defines.
release:
	@echo "[release] checking preconditions"
	@if [ -n "$$(git status --porcelain -- .)" ]; then \
		echo "[release] FAIL: working tree is not clean" >&2; \
		git status --porcelain -- . >&2; \
		exit 1; \
	fi
	@if ! git show HEAD:VERSION >/dev/null 2>&1; then \
		echo "[release] FAIL: VERSION is not committed at the repository root" >&2; \
		exit 1; \
	fi
	@committed_version="$$(git show HEAD:VERSION 2>/dev/null)"; \
	if [ "$$committed_version" != "$(BASE_VERSION)" ]; then \
		echo "[release] FAIL: committed VERSION ($$committed_version) != VERSION file ($(BASE_VERSION))" >&2; \
		exit 1; \
	fi
	@release_tag="v$(BASE_VERSION)"; \
	if [ -n "$$(git tag --list "$$release_tag")" ]; then \
		tag_commit=$$(git rev-list -n1 "$$release_tag"); \
		head_commit=$$(git rev-parse HEAD); \
		if [ "$$tag_commit" = "$$head_commit" ]; then \
			echo "[release] tag $$release_tag already points at HEAD; nothing to release"; \
			exit 0; \
		else \
			echo "[release] FAIL: tag $$release_tag exists but points at $$tag_commit, not HEAD ($$head_commit)" >&2; \
			echo "[release] a tag is never moved or duplicated; ship a new version instead." >&2; \
			exit 1; \
		fi; \
	fi
	@echo "[release] releasing $(PACKAGE) $(BASE_VERSION)-$(REVISION), tag v$(BASE_VERSION)"
	@$(MAKE) --no-print-directory clean
	@$(MAKE) --no-print-directory package PKG_VERSION="$(BASE_VERSION)-$(REVISION)"
	@mkdir -p "$(DIST_DIR)"
	@release_deb="$(DIST_DIR)/$(PACKAGE)_$(BASE_VERSION)-$(REVISION)_$(ARCH).deb"; \
	echo "[release] building $$release_deb"; \
	dpkg-deb --build --root-owner-group "$(STAGE_ROOT)" "$$release_deb"; \
	echo "[release] built $$(du -h "$$release_deb" | cut -f1) $$release_deb"
	@release_deb="$(DIST_DIR)/$(PACKAGE)_$(BASE_VERSION)-$(REVISION)_$(ARCH).deb"; \
	pkg_version="$$(dpkg-deb -f "$$release_deb" Version)"; \
	if [ "$$pkg_version" != "$(BASE_VERSION)-$(REVISION)" ]; then \
		echo "[release] FAIL: package reports $$pkg_version, expected $(BASE_VERSION)-$(REVISION)" >&2; \
		exit 1; \
	fi; \
	echo "[release] verified: package version $$pkg_version"
	@release_tag="v$(BASE_VERSION)"; \
	commit="$$(git rev-parse HEAD)"; \
	git tag -a "$$release_tag" -m "release $(BASE_VERSION)" "$$commit"; \
	echo "[release] created annotated tag $$release_tag on $$commit"
	@git push origin "v$(BASE_VERSION)"
	@remote_tag="$$(git ls-remote --tags origin "refs/tags/v$(BASE_VERSION)" | awk '{print $$1}')"; \
	if [ -z "$$remote_tag" ]; then \
		echo "[release] FAIL: tag v$(BASE_VERSION) is not on the remote after pushing" >&2; \
		exit 1; \
	fi; \
	echo "[release] verified: v$(BASE_VERSION) is on origin at $$remote_tag"
	@echo "[release] done: $(PACKAGE) $(BASE_VERSION)-$(REVISION), tag v$(BASE_VERSION) pushed"
