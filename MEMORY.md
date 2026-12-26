---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: TOPSAILAI_WEIXIN
programming_language: python
---

# Project Memory

- The bundled skill is discovered from this project's own workspace, never from a global skill home: the package installs `skills/topsailai-weixin/SKILL.md` under its install directory and `postinst` links it into `<install>/workspace/.topsailai/skills/`. A global `$(resolve_home)/skills` link is rejected because every project on the host shares that directory; see `docs/Deployment.md`.
