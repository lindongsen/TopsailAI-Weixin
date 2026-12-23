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
