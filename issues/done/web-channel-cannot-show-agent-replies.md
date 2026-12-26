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

## Resolution

Resolved on 2026-12-26. The bridge keeps a bounded record of both directions
and exposes it through the existing `recent` action with an opt-in
`include_outbound` parameter, so the dispatch table stays at eleven actions and
the skill document guard is untouched. `ListenerState` holds the outbound
records in a second bounded buffer written by the listener's `_send_text` and
`_send_media` only after the adapter accepted the message, and the merged view
is ordered by a local arrival counter because the two directions carry
timestamps from different clocks. The web page asks for both directions and
labels each message with its direction. The PRD non-goal was removed and the
acceptance criteria extended; see `docs/PRD.md` and `docs/Contract.md` S-09.
