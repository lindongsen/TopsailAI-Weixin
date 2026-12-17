---
maintainer: AI
author: DawsonLin
workspace: .
ProjectFolder: .
ProjectRootFolder: .
ProjectCode: topsailai-weixin
programming_language: python
---

# FAQ

## Why is a long WeChat message shown truncated?

### Symptom

A long reply sent to a WeChat conversation appears cut off on the phone: the
tail of the message is missing, even though the agent produced the full text.

### Root cause

The truncation happens on the WeChat platform side, not in this project. The
WeChat text message limit is measured in UTF-8 bytes (about 4096 bytes), and a
single message whose encoded size exceeds that limit is clipped by the
platform when it is displayed.

This is not a defect in the bridge or the SDK. The outbound send path carries
the complete text; the platform only renders the portion that fits.

### Evidence

- The bridge and SDK send path contain no truncation logic: there is no
  `max_length`, `truncate`, slice, or length check that shortens an outbound
  message.
- The listener log records a successful outbound send with a server-assigned
  `message_id` for the full message, which proves the complete text left the
  process.
- A message of 2000 Chinese characters encodes to 6000 UTF-8 bytes, which is
  over the platform limit, so the display is clipped even though the send
  succeeded.

### Fix

Outbound text is split into multiple messages so that every chunk stays under
the byte limit. The split is byte-aware: it grows a chunk character by
character until the next character would push the encoded size over the limit,
so a multibyte character is never cut in half and the chunks stay in order.

The split lives in `listener/weixin_adapter.py`:

- `MAX_TEXT_BYTES = 4000` is the per-chunk byte budget, leaving margin under
  the platform limit.
- `chunk_text(text, size=MAX_TEXT_BYTES)` returns the ordered chunks.
- `WeixinAdapter.send_text` sends each chunk as one message.

### Usage notes

- A long reply arrives as several consecutive WeChat messages instead of one.
  This is expected; the content is complete across the chunks.
- The byte budget is a code constant (`MAX_TEXT_BYTES`). If the platform limit
  changes, adjust this constant; the chunking adapts automatically.
- The split is applied at the adapter boundary, so every outbound text path
  (reply tool, notice hook, send CLI) benefits from it.