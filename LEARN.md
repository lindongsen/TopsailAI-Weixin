---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: TOPSAILAI_WEIXIN
programming_language: python
---

# Project Lessons

- For outbound iLink media, encode `CDNMedia.aes_key` as Base64 of the lowercase hexadecimal AES-key text and require phone-side visibility evidence: the API can return a message identifier for a media item the WeChat client never displays; see `docs/Contract.md` S-05.
- The interactive `agent-cluster-cli watch -t` command cannot run unattended: any keypress ends it, including a command the agent sends to the tmux REPL. For resident state-change notifications, use an out-of-process watcher (the `ClusterStateWatcher` in this project) that polls `agent-cluster-cli list --json` and delivers through the bridge; see `listener/cluster_state_watcher.py`.
- The bridge dispatch table is pinned by `tests/unit/test_skill_document.py`, which asserts exactly eleven actions and requires `skills/topsailai-weixin/SKILL.md` to name every one of them, so adding a bridge action is never a one-file change: it also edits the skill document. A new client that needs no new capability should reuse the existing actions instead; see `docs/Contract.md` S-09.
- A reply cache that only compares against the entries still cached cannot stop a duplicate: once a flush delivers a text and removes the entry, a retry of the same text looks new. Dedupe needs a claim taken before the send (so a concurrent caller or a flush in progress cannot send the same text twice) plus a bounded, time-windowed record of texts a flush already delivered; see `listener/reply_cache.py` and `docs/Contract.md` S-02.
- The web channel's unit cannot use systemd `EnvironmentFile`: both env files use `${VAR:-default}`, which systemd does not expand, so the unit sources the gateway `weixin.env` first and `config/weixin-web.env` second through bash `set -a`. The web package must also run as the listener unit's `User=`, because the bridge socket is mode `0600`; see `deploy/topsailai-weixin-web.service` and `docs/Deployment.md`.
- The web page mirrors both directions through the existing `recent` action with an opt-in `include_outbound` parameter, not a twelfth action, so the dispatch-table pin stays intact. Outbound records live in a second bounded buffer on `ListenerState` (a shared bound would let a burst of progress notices evict the inbound messages the agent tool reads), are written only after the adapter accepted the send, and are ordered against inbound by a local arrival counter because the two directions carry timestamps from different clocks; see `listener/state.py` and `docs/Contract.md` S-09.
