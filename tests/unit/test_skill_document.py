'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-26
Purpose: Guard the bundled topsailai-weixin skill document.

The skill is the only place that states, in one page, which bridge action moves
a message in which direction and whether it may start an agent. A reader trusts
it, so it must stay true to the dispatch table and must actually ship: a skill
that exists in the tree but is absent from the package payload, or is never
linked into the skill directory, is a document no agent will ever load.

These tests pin three things:
  1. the document exists and carries the frontmatter the loader reads;
  2. every action the bridge dispatches is named in the document, so a new
     action cannot be added without the document mentioning it;
  3. the package ships the skill into its own install directory and the postinst
     links it into the project workspace's `.topsailai/skills`.
'''

import os
import re

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SKILL_PATH = os.path.join(REPO_ROOT, "skills", "topsailai-weixin", "SKILL.md")
BRIDGE_SERVER = os.path.join(REPO_ROOT, "listener", "bridge_server.py")
MAKEFILE = os.path.join(REPO_ROOT, "Makefile")
POSTINST = os.path.join(REPO_ROOT, "deploy", "deb", "postinst")
POSTRM = os.path.join(REPO_ROOT, "deploy", "deb", "postrm")

# The three delivery paths the document exists to distinguish.
DELIVERY_ACTIONS = ["send", "inject_btw", "inject_inbound"]


def _read(path):
    """Return the file content as text."""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _dispatched_actions():
    """Return every action name the bridge dispatch table answers."""
    source = _read(BRIDGE_SERVER)
    return re.findall(r'if action == "([a-z_]+)":', source)


def test_skill_document_exists():
    assert os.path.isfile(SKILL_PATH), f"missing skill document: {SKILL_PATH}"


def test_skill_frontmatter_names_the_skill():
    content = _read(SKILL_PATH)
    assert content.startswith("---\n"), "skill must open with YAML frontmatter"
    frontmatter = content.split("---\n", 2)[1]
    assert re.search(r"^name:\s*topsailai-weixin\s*$", frontmatter, re.MULTILINE)
    assert re.search(r"^description:", frontmatter, re.MULTILINE)


def test_skill_documents_the_three_delivery_paths():
    content = _read(SKILL_PATH)
    for action in DELIVERY_ACTIONS:
        assert f"`{action}`" in content, f"skill does not document {action}"


def test_skill_names_every_dispatched_action():
    content = _read(SKILL_PATH)
    actions = _dispatched_actions()
    assert len(actions) == 11, f"expected 11 dispatched actions, found {actions}"
    missing = [action for action in actions if f"`{action}`" not in content]
    assert not missing, f"skill does not name these dispatched actions: {missing}"


def test_skill_carries_no_personal_absolute_path():
    content = _read(SKILL_PATH)
    assert "/opt/git/" not in content
    assert "/github/" not in content
    assert "/root/" not in content


def test_package_payload_ships_the_skill():
    makefile = _read(MAKEFILE)
    assert "skills/topsailai-weixin/SKILL.md" in makefile
    payload_line = next(
        line for line in makefile.splitlines() if line.startswith("PAYLOAD :=")
    )
    assert "$(PAYLOAD_SKILLS)" in payload_line


def test_postinst_links_the_skill_into_the_project_workspace():
    postinst = _read(POSTINST)
    assert 'WORKSPACE_DIR="${INSTALL_DIR}/workspace"' in postinst
    assert 'SKILL_HOME="${WORKSPACE_DIR}/.topsailai/skills"' in postinst
    assert 'ln -sfn "${INSTALL_DIR}/skills/${SKILL_NAME}"' in postinst
    # The skill is discovered from this project's own workspace, so no global
    # skill home is resolved and no link is placed outside the install tree.
    assert "resolve_home" not in postinst
    assert "TOPSAILAI_HOME" not in postinst


def test_postrm_removes_only_the_workspace_skill_link():
    postrm = _read(POSTRM)
    assert 'SKILL_HOME="${WORKSPACE_DIR}/.topsailai/skills"' in postrm
    assert 'if [ -L "${SKILL_HOME}/${SKILL_NAME}" ]' in postrm
    assert "resolve_home" not in postrm
