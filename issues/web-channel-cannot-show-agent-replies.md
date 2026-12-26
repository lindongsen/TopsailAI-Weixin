---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: TOPSAILAI_WEIXIN
programming_language: python
---

# Web channel cannot show the agent's own replies

## Symptom

The local web channel shows only the messages the bridge received from WeChat.
A reply the agent sends back to the conversation never appears on the page, so
the operator sees one side of the mirror.

## Cause

The bridge exposes only the inbound side: `recent` returns the messages the
listener received from WeChat, and no bridge action returns what the bridge
sent out. The web channel therefore has no source for the outbound half.

## Impact

The web page is a one-sided mirror. The operator can send a message and see it
arrive in WeChat, but the agent's answer is visible only in WeChat.

## Why it was not fixed in the web channel change

Adding a bridge action would change the dispatch table, which
`tests/unit/test_skill_document.py` pins at eleven actions and which the skill
document under `skills/topsailai-weixin/` must name. That skill belongs to
another ledger, so the web channel reuses the existing actions and records the
gap here instead.

## Possible resolution

Add a bridge action that returns the outbound messages the bridge has sent, or
have the bridge keep a bounded record of both directions and expose it through
one read action. Either way the dispatch table and the skill document must be
updated in the same logical unit.

## Related

- `docs/PRD.md` non-goal: showing the agent's own replies on the web page.
- `docs/Contract.md` S-09.
