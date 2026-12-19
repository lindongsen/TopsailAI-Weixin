'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Unit tests for inbound normalisation and text chunking.

These tests pin the protocol rules that are easy to break: only user messages
are delivered, a context token is mandatory, and text is split at 2000
characters without losing characters.
'''

import asyncio

from aiohttp import web

import message_index
import weixin_adapter
from weixin_bot.types import MessageItemType, MessageType


def _raw(message_type=MessageType.USER, **overrides):
    message = {
        "message_id": 1,
        "from_user_id": "user-a",
        "to_user_id": "bot-1",
        "client_id": "c1",
        "create_time_ms": 1700000000000,
        "message_type": message_type,
        "message_state": 2,
        "context_token": "ctx-1",
        "item_list": [{"type": MessageItemType.TEXT, "text_item": {"text": "hi"}}],
    }
    message.update(overrides)
    return message


def test_user_text_message_is_normalised():
    inbound = weixin_adapter._to_inbound(_raw())
    assert inbound is not None
    assert inbound.user_id == "user-a"
    assert inbound.text == "hi"
    assert inbound.kind == "text"
    assert inbound.context_token == "ctx-1"
    assert inbound.timestamp_ms == 1700000000000


def test_bot_message_is_skipped():
    assert weixin_adapter._to_inbound(_raw(message_type=MessageType.BOT)) is None


def test_message_without_context_token_is_skipped():
    assert weixin_adapter._to_inbound(_raw(context_token="")) is None


def test_message_without_user_id_is_skipped():
    assert weixin_adapter._to_inbound(_raw(from_user_id="")) is None


def test_image_message_gets_placeholder_text():
    raw = _raw(item_list=[{"type": MessageItemType.IMAGE, "image_item": {}}])
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.kind == "image"
    assert inbound.text == "[image message]"


def test_voice_message_prefers_transcript():
    raw = _raw(
        item_list=[
            {"type": MessageItemType.VOICE, "voice_item": {"text": "spoken words"}}
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.text == "spoken words"


def test_empty_item_list_is_unknown():
    inbound = weixin_adapter._to_inbound(_raw(item_list=[]))
    assert inbound is not None
    assert inbound.kind == "unknown"
    assert inbound.text == "[unknown message]"


def test_quoted_text_is_flattened_ahead_of_the_comment():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "what does this mean?"},
                "ref_msg": {
                    "title": "ignored when a body exists",
                    "message_item": {
                        "type": MessageItemType.TEXT,
                        "text_item": {"text": "the original sentence"},
                    },
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.text == (
        "[Quoted message]\nthe original sentence\n[End quote]\n\nwhat does this mean?"
    )


def test_quote_without_ref_msg_keeps_the_plain_text():
    inbound = weixin_adapter._to_inbound(_raw())
    assert inbound is not None
    assert inbound.text == "hi"


def test_long_quote_is_truncated_with_an_explicit_marker():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "comment"},
                "ref_msg": {
                    "message_item": {
                        "type": MessageItemType.TEXT,
                        "text_item": {"text": "y" * 800},
                    }
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert "y" * 500 in inbound.text
    assert "y" * 501 not in inbound.text
    assert weixin_adapter.QUOTE_TRUNCATION_MARKER in inbound.text
    assert inbound.text.endswith("comment")


def test_quoted_image_is_named_not_silently_empty():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "look at this"},
                "ref_msg": {
                    "message_item": {"type": MessageItemType.IMAGE, "image_item": {}}
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert "[quoted image]" in inbound.text
    assert "[unknown message]" not in inbound.text
    assert inbound.text.endswith("look at this")


def test_quote_uses_text_content_even_when_wire_type_is_unknown():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "comment"},
                "ref_msg": {
                    "message_item": {
                        "type": 99,
                        "text_item": {"text": "wire content survives"},
                    }
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert "wire content survives" in inbound.text
    assert "unsupported message type" not in inbound.text


def test_quote_accepts_a_string_type_name():
    raw = _raw(
        item_list=[
            {
                "type": "text",
                "text_item": {"text": "comment"},
                "ref_msg": {
                    "message_item": {
                        "type": "TEXT",
                        "text_item": {"text": "named wire type"},
                    }
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.kind == "text"
    assert "named wire type" in inbound.text


def test_quote_accepts_a_numeric_string_type():
    raw = _raw(
        item_list=[
            {
                "type": "1",
                "text_item": {"text": "comment"},
                "ref_msg": {
                    "message_item": {
                        "type": "1",
                        "text_item": {"text": "numeric string wire type"},
                    }
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.kind == "text"
    assert "numeric string wire type" in inbound.text


def test_unknown_quoted_type_keeps_the_original_type_value():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "comment"},
                "ref_msg": {"message_item": {"type": "wx-card-v9"}},
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert (
        '[quoted message content not provided by WeChat (type: "wx-card-v9")]'
        in inbound.text
    )
    assert "[unknown message]" not in inbound.text


def test_quote_of_a_bare_pointer_says_the_content_was_not_provided():
    """A real quote of a bot message carries only msg_id, type 0, and timestamps."""
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "can you see what I quoted?"},
                "ref_msg": {
                    "message_item": {
                        "at_bot_username_list": [],
                        "button_item_list": [],
                        "create_time_ms": 1795655601000,
                        "is_completed": True,
                        "msg_id": "7531525467321418760",
                        "type": 0,
                        "update_time_ms": 1795655601000,
                    }
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert (
        "[quoted message content not provided by WeChat (type: 0)]" in inbound.text
    )
    assert "[unknown message]" not in inbound.text
    assert "unsupported message type" not in inbound.text
    assert inbound.text.endswith("can you see what I quoted?")

def test_quote_falls_back_to_the_title_when_no_item_is_present():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "reply"},
                "ref_msg": {"title": "a title only quote"},
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert "a title only quote" in inbound.text


def test_empty_ref_msg_is_ignored():
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "reply"},
                "ref_msg": {},
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.text == "reply"


def test_poll_logs_the_redacted_quote_payload(monkeypatch, tmp_path):
    logs = []
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "comment"},
                "ref_msg": {
                    "title": "quoted photo",
                    "message_item": {
                        "type": MessageItemType.IMAGE,
                        "image_item": {
                            "aeskey": "item-secret",
                            "url": "https://secret.example/image",
                            "media": {
                                "aes_key": "media-secret",
                                "encrypt_query_param": "query-secret",
                            },
                        },
                    },
                },
            }
        ]
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert result.cursor == "next"
    assert len(result.messages) == 1
    assert len(logs) == 1
    assert logs[0].startswith("inbound quote payload: ")
    assert '"title":"quoted photo"' in logs[0]
    assert '"type":2' in logs[0]
    assert logs[0].count("[redacted]") == 4
    assert "item-secret" not in logs[0]
    assert "media-secret" not in logs[0]
    assert "query-secret" not in logs[0]
    assert "secret.example" not in logs[0]


def test_poll_does_not_log_a_message_without_a_quote(monkeypatch, tmp_path):
    logs = []

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [_raw()]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert len(result.messages) == 1
    assert logs == []


def test_poll_does_not_log_a_quote_from_a_filtered_message(monkeypatch, tmp_path):
    logs = []
    raw = _raw(
        message_type=999,
        item_list=[
            {
                "type": MessageItemType.TEXT,
                "text_item": {"text": "bot echo"},
                "ref_msg": {"message_item": {"type": "secret-unsupported"}},
            }
        ],
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert result.messages == []
    assert logs == []


def test_chunk_text_keeps_short_text_whole():
    assert weixin_adapter.chunk_text("short") == ["short"]


def test_chunk_text_splits_at_byte_limit():
    chunks = weixin_adapter.chunk_text("x" * 4500)
    assert [len(chunk.encode("utf-8")) for chunk in chunks] == [4000, 500]
    assert "".join(chunks) == "x" * 4500


def test_chunk_text_short_text_is_not_split():
    assert weixin_adapter.chunk_text("short") == ["short"]
    assert weixin_adapter.chunk_text("x" * 4000) == ["x" * 4000]


def test_chunk_text_long_text_each_chunk_under_byte_limit():
    text = "hello world " * 1000
    chunks = weixin_adapter.chunk_text(text)
    assert len(chunks) > 1
    assert all(len(chunk.encode("utf-8")) <= weixin_adapter.MAX_TEXT_BYTES for chunk in chunks)
    assert "".join(chunks) == text


def test_chunk_text_multibyte_characters_are_not_broken():
    text = "中" * 2000
    chunks = weixin_adapter.chunk_text(text)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk.encode("utf-8")) <= weixin_adapter.MAX_TEXT_BYTES
        assert chunk == "中" * len(chunk)
    assert "".join(chunks) == text


def test_chunk_text_preserves_chunk_order():
    text = "abcdefghij" * 500
    chunks = weixin_adapter.chunk_text(text)
    assert "".join(chunks) == text
    assert chunks[0].startswith("abcdefghij")


def test_send_text_uses_the_current_official_protocol_contract(tmp_path):
    """Outbound text carries the official headers, base info, and reply token."""
    captured = {}

    async def send_message(request):
        captured["headers"] = dict(request.headers)
        captured["body"] = await request.json()
        return web.json_response({"ret": 0})

    async def scenario():
        app = web.Application()
        app.router.add_post("/ilink/bot/sendmessage", send_message)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        adapter = weixin_adapter.WeixinAdapter(
            str(tmp_path / "credentials.json"),
            f"http://127.0.0.1:{port}",
        )
        adapter._token = "secret-token"
        try:
            await adapter.send_text("user-a", "ctx-exact", "answer")
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    assert captured["headers"]["iLink-App-Id"] == "bot"
    assert captured["headers"]["iLink-App-ClientVersion"] == "132106"
    assert captured["body"]["base_info"] == {
        "channel_version": "2.4.10",
        "bot_agent": "OpenClaw/2.4.10",
    }
    message = captured["body"]["msg"]
    assert message["to_user_id"] == "user-a"
    assert message["context_token"] == "ctx-exact"
    assert message["item_list"][0]["text_item"]["text"] == "answer"


def test_send_text_indexes_a_server_message_id_without_logging_message_content(tmp_path):
    """A server id from the send response makes a later bot quote resolvable."""
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), logs.append)

    async def send_message(request):
        await request.json()
        return web.json_response(
            {"ret": 0, "data": {"message_id": "7531598343508643976"}}
        )

    async def scenario():
        app = web.Application()
        app.router.add_post("/ilink/bot/sendmessage", send_message)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        adapter = weixin_adapter.WeixinAdapter(
            str(tmp_path / "credentials.json"),
            f"http://127.0.0.1:{port}",
            log=logs.append,
            message_index=index,
        )
        adapter._token = "secret-token"
        try:
            await adapter.send_text("user-a", "private-context", "private answer")
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    assert index.lookup("7531598343508643976") == "private answer"
    response_logs = [line for line in logs if "outbound send response" in line]
    assert response_logs == [
        "outbound send response fields=data,ret message_ids=7531598343508643976"
    ]
    assert "private answer" not in response_logs[0]
    assert "private-context" not in response_logs[0]


def test_response_message_ids_accepts_nested_common_spellings():
    """Response parsing is independent of one unverified nesting shape."""
    response = {
        "ret": 0,
        "data": {
            "msg_id": "first",
            "items": [{"messageId": 2}, {"message-id": "first"}],
        },
    }

    assert weixin_adapter._response_message_ids(response) == ["first", "2"]


class _FakeMediaStore:
    """Stand-in media store that records the descriptor it was given."""

    def __init__(self, path=None):
        self.path = path
        self.seen = []

    async def fetch_image(self, media):
        self.seen.append(media)
        return self.path


def _image_raw(media):
    return _raw(
        item_list=[
            {"type": MessageItemType.IMAGE, "image_item": {"media": media}}
        ]
    )


def test_attach_media_names_the_stored_path():
    store = _FakeMediaStore("/tmp/media/abc.jpg")
    inbound = weixin_adapter._to_inbound(_image_raw({"encrypt_query_param": "q"}))
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, _image_raw({"encrypt_query_param": "q"})["item_list"], store)
    )

    assert attached.text == "[image message]\n[image saved at /tmp/media/abc.jpg]"
    assert store.seen == [{"encrypt_query_param": "q"}]


def test_attach_media_keeps_the_placeholder_when_the_fetch_fails():
    store = _FakeMediaStore(None)
    raw = _image_raw({"encrypt_query_param": "q"})
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[image message]"


def test_attach_media_without_a_store_is_a_no_op():
    raw = _image_raw({"encrypt_query_param": "q"})
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], None)
    )

    assert attached.text == "[image message]"


def test_attach_media_ignores_a_text_message():
    store = _FakeMediaStore("/tmp/media/abc.jpg")
    raw = _raw()
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "hi"
    assert store.seen == []


def test_attach_media_ignores_an_image_without_a_media_descriptor():
    store = _FakeMediaStore("/tmp/media/abc.jpg")
    raw = _raw(item_list=[{"type": MessageItemType.IMAGE, "image_item": {}}])
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[image message]"
    assert store.seen == []


def test_attach_media_uses_the_item_level_aeskey():
    """The protocol may carry the key at item level instead of in the media."""
    store = _FakeMediaStore("/tmp/media/abc.jpg")
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.IMAGE,
                "image_item": {
                    "media": {"encrypt_query_param": "q"},
                    "aeskey": "item-level-key",
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[image message]\n[image saved at /tmp/media/abc.jpg]"
    assert store.seen == [
        {"encrypt_query_param": "q", "aes_key": "item-level-key"}
    ]


def test_attach_media_prefers_the_media_level_aes_key():
    """A key inside the media descriptor wins over the item-level fallback."""
    store = _FakeMediaStore("/tmp/media/abc.jpg")
    raw = _raw(
        item_list=[
            {
                "type": MessageItemType.IMAGE,
                "image_item": {
                    "media": {"encrypt_query_param": "q", "aes_key": "media-key"},
                    "aeskey": "item-level-key",
                },
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[image message]\n[image saved at /tmp/media/abc.jpg]"
    assert store.seen == [{"encrypt_query_param": "q", "aes_key": "media-key"}]


class _FakeFileStore:
    """Stand-in media store that records the file descriptor it was given."""

    def __init__(self, path=None):
        self.path = path
        self.seen = []

    async def fetch_file(self, media, file_name=""):
        self.seen.append((media, file_name))
        return self.path


def _file_raw(media, name=None, size=None):
    file_item = {"media": media}
    if name is not None:
        file_item["file_name"] = name
    if size is not None:
        file_item["len"] = size
    return _raw(item_list=[{"type": MessageItemType.FILE, "file_item": file_item}])


def test_file_message_gets_placeholder_text():
    inbound = weixin_adapter._to_inbound(_file_raw({"encrypt_query_param": "q"}))
    assert inbound is not None
    assert inbound.kind == "file"
    assert inbound.text == "[file message]"


def test_attach_media_names_the_stored_file_with_its_remote_name():
    store = _FakeFileStore("/tmp/media/inbound-1-abc-report.pdf")
    raw = _file_raw({"encrypt_query_param": "q"}, name="report.pdf", size="2048")
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == (
        "[file message]\n"
        "[file] report.pdf (2048 bytes) -> /tmp/media/inbound-1-abc-report.pdf"
    )
    assert store.seen == [({"encrypt_query_param": "q"}, "report.pdf")]


def test_attach_media_names_a_file_without_a_remote_name():
    store = _FakeFileStore("/tmp/media/inbound-1-abc.bin")
    raw = _file_raw({"encrypt_query_param": "q"})
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[file message]\n[file] file -> /tmp/media/inbound-1-abc.bin"
    assert store.seen == [({"encrypt_query_param": "q"}, "")]


def test_attach_media_keeps_the_file_placeholder_when_the_fetch_fails():
    store = _FakeFileStore(None)
    raw = _file_raw({"encrypt_query_param": "q"}, name="report.pdf")
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[file message]"


def test_attach_media_ignores_a_file_without_a_media_descriptor():
    store = _FakeFileStore("/tmp/media/inbound-1-abc.bin")
    raw = _raw(item_list=[{"type": MessageItemType.FILE, "file_item": {}}])
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[file message]"
    assert store.seen == []


def test_file_item_is_preferred_over_an_image_item():
    """A message carrying both is handled as a file, which is the rarer case."""
    store = _FakeFileStore("/tmp/media/inbound-1-abc-report.pdf")
    raw = _raw(
        item_list=[
            {"type": MessageItemType.IMAGE, "image_item": {"media": {"encrypt_query_param": "i"}}},
            {
                "type": MessageItemType.FILE,
                "file_item": {"media": {"encrypt_query_param": "f"}, "file_name": "report.pdf"},
            },
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert "report.pdf" in attached.text
    assert store.seen == [({"encrypt_query_param": "f"}, "report.pdf")]


def test_file_item_accepts_a_numeric_string_type():
    store = _FakeFileStore("/tmp/media/inbound-1-abc-report.pdf")
    raw = _raw(
        item_list=[
            {
                "type": "4",
                "file_item": {"media": {"encrypt_query_param": "f"}, "file_name": "report.pdf"},
            }
        ]
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.kind == "file"

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert "report.pdf" in attached.text


def _bare_pointer_quote(msg_id="7531525467321418760"):
    """Build the exact quote shape a real bot-authored quote carries."""
    return {
        "type": MessageItemType.TEXT,
        "text_item": {"text": "can you see what I quoted?"},
        "ref_msg": {
            "message_item": {
                "at_bot_username_list": [],
                "button_item_list": [],
                "create_time_ms": 1795655601000,
                "is_completed": True,
                "msg_id": msg_id,
                "type": 0,
                "update_time_ms": 1795655601000,
            }
        },
    }


def test_a_bare_pointer_quote_is_resolved_from_the_local_index():
    """The quoted body is absent from the wire, so the index supplies it."""
    raw = _raw(item_list=[_bare_pointer_quote()])

    inbound = weixin_adapter._to_inbound(
        raw, lambda msg_id: "the earlier bot answer" if msg_id == "7531525467321418760" else None
    )

    assert inbound is not None
    assert "the earlier bot answer" in inbound.text
    assert "content not provided by WeChat" not in inbound.text
    assert inbound.text.endswith("can you see what I quoted?")


def test_an_unresolvable_bare_pointer_keeps_the_honest_placeholder():
    """An unknown id must not be dressed up as content."""
    raw = _raw(item_list=[_bare_pointer_quote()])

    inbound = weixin_adapter._to_inbound(raw, lambda msg_id: None)

    assert inbound is not None
    assert "[quoted message content not provided by WeChat (type: 0)]" in inbound.text


def test_a_resolver_that_raises_does_not_break_quote_rendering():
    """A broken index is a diagnostic problem, never a delivery failure."""
    raw = _raw(item_list=[_bare_pointer_quote()])

    def explode(msg_id):
        raise RuntimeError("index unavailable")

    inbound = weixin_adapter._to_inbound(raw, explode)

    assert inbound is not None
    assert "[quoted message content not provided by WeChat (type: 0)]" in inbound.text


def test_a_blank_resolved_text_is_not_used_as_quote_content():
    """Whitespace is not content, so the placeholder must survive."""
    raw = _raw(item_list=[_bare_pointer_quote()])

    inbound = weixin_adapter._to_inbound(raw, lambda msg_id: "   ")

    assert inbound is not None
    assert "[quoted message content not provided by WeChat (type: 0)]" in inbound.text


def test_poll_records_a_bot_echo_that_is_never_delivered(monkeypatch, tmp_path):
    """A bot echo is filtered from delivery but is the only copy of its body."""
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), lambda line: None)
    echo = _raw(
        message_type=MessageType.BOT,
        message_id=7531525467321418760,
        item_list=[{"type": MessageItemType.TEXT, "text_item": {"text": "bot answer"}}],
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [echo]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=index,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert result.messages == []
    assert index.lookup("7531525467321418760") == "bot answer"


def test_poll_resolves_a_quote_of_a_message_seen_in_the_same_batch(monkeypatch, tmp_path):
    """The echo and the quote can arrive together, so order must not matter."""
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), lambda line: None)
    echo = _raw(
        message_type=MessageType.BOT,
        message_id=7531525467321418760,
        item_list=[{"type": MessageItemType.TEXT, "text_item": {"text": "bot answer"}}],
    )
    quote = _raw(message_id=2, item_list=[_bare_pointer_quote()])

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [echo, quote]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=index,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert len(result.messages) == 1
    assert "bot answer" in result.messages[0].text


def test_poll_logs_a_recorded_bot_echo(monkeypatch, tmp_path):
    """A recorded echo is logged, because it decides whether a quote resolves."""
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), logs.append)
    echo = _raw(
        message_type=MessageType.BOT,
        message_id=7531525467321418760,
        item_list=[{"type": MessageItemType.TEXT, "text_item": {"text": "bot answer"}}],
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [echo]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
        message_index=index,
    )

    asyncio.run(adapter.poll("previous"))

    assert any(
        "recorded bot echo ids=7531525467321418760" in line for line in logs
    ), logs
    assert any("index_entries=1" in line for line in logs), logs


def test_poll_records_the_item_id_a_quote_actually_carries(monkeypatch, tmp_path):
    """A quote carries the item id, so the item id must be recorded too.

    The envelope id and the item id live in different namespaces: the envelope
    id is a bare number while the item id may carry a ``v1:`` prefix. Recording
    only the envelope id leaves every quote unresolvable.
    """
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), logs.append)
    raw = _raw(
        message_type=MessageType.USER,
        message_id=7531593241365642376,
        item_list=[
            {
                "msg_id": "v1:6452092453248622168",
                "type": MessageItemType.TEXT,
                "text_item": {"text": "quoted body"},
            }
        ],
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
        message_index=index,
    )

    asyncio.run(adapter.poll("previous"))

    assert index.lookup("v1:6452092453248622168") == "quoted body", logs
    assert index.lookup("7531593241365642376") == "quoted body", logs


def test_poll_does_not_log_a_user_message_as_a_bot_echo(monkeypatch, tmp_path):
    """Only a bot echo earns the echo line; a user message must not."""
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), logs.append)
    raw = _raw(
        message_type=MessageType.USER,
        message_id=11,
        item_list=[{"type": MessageItemType.TEXT, "text_item": {"text": "hello"}}],
    )

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
        message_index=index,
    )

    asyncio.run(adapter.poll("previous"))

    assert not any("recorded bot echo" in line for line in logs), logs


def test_poll_logs_whether_a_quote_was_resolved(monkeypatch, tmp_path):
    """The resolution line is the one fact needed to diagnose the next report."""
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), lambda line: None)
    index.record("7531525467321418760", "bot answer", "text")

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [_raw(item_list=[_bare_pointer_quote()])]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=index,
        log=logs.append,
    )

    asyncio.run(adapter.poll("previous"))

    resolution = [line for line in logs if line.startswith("inbound quote resolution: ")]
    assert len(resolution) == 1
    assert "msg_id=7531525467321418760" in resolution[0]
    assert "resolved" in resolution[0]
    assert "index_entries=1" in resolution[0]


def test_poll_reports_an_unresolved_quote_with_the_entry_count(monkeypatch, tmp_path):
    """An empty index and an unseen id are different problems, so both show."""
    logs = []
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), lambda line: None)

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [_raw(item_list=[_bare_pointer_quote()])]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=index,
        log=logs.append,
    )

    asyncio.run(adapter.poll("previous"))

    resolution = [line for line in logs if line.startswith("inbound quote resolution: ")]
    assert len(resolution) == 1
    assert "unresolved" in resolution[0]
    assert "index_entries=0" in resolution[0]


def test_a_failing_index_write_does_not_drop_the_message(monkeypatch, tmp_path):
    """The index is a convenience, never a delivery guarantee."""

    class BrokenIndex:
        def record(self, msg_id, text, kind=""):
            raise OSError("disk full")

        def lookup(self, msg_id):
            return None

        def entries(self):
            return []

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [_raw()]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=BrokenIndex(),
    )

    result = asyncio.run(adapter.poll("previous"))

    assert len(result.messages) == 1
    assert result.messages[0].text == "hi"


def test_a_message_without_a_usable_id_is_not_recorded(monkeypatch, tmp_path):
    """A boolean or missing id is not an identity and must not be indexed."""
    index = message_index.MessageIndex(str(tmp_path / "messages.json"), lambda line: None)

    async def get_updates(base_url, token, cursor):
        return {
            "get_updates_buf": "next",
            "msgs": [_raw(message_id=True), _raw(message_id=None)],
        }

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        message_index=index,
    )

    asyncio.run(adapter.poll("previous"))

    assert index.entries() == []


def test_poll_logs_a_user_message_skipped_for_a_missing_context_token(
    monkeypatch, tmp_path
):
    """A dropped user message must be traceable, not silent."""
    logs = []
    raw = _raw(context_token="")

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert result.messages == []
    assert len(logs) == 1
    assert logs[0] == "skipped inbound message: missing context token message_id=1"


def test_poll_does_not_log_a_skipped_bot_echo(monkeypatch, tmp_path):
    """A bot echo is expected, so it must not produce a skip record."""
    logs = []
    raw = _raw(message_type=MessageType.BOT, context_token="")

    async def get_updates(base_url, token, cursor):
        return {"get_updates_buf": "next", "msgs": [raw]}

    monkeypatch.setattr(weixin_adapter.api, "get_updates", get_updates)
    adapter = weixin_adapter.WeixinAdapter(
        str(tmp_path / "credentials.json"),
        log=logs.append,
    )

    result = asyncio.run(adapter.poll("previous"))

    assert result.messages == []
    assert logs == []


class _FakeVoiceStore:
    """Stand-in media store that records the voice descriptor it was given."""

    def __init__(self, path=None):
        self.path = path
        self.seen = []

    async def fetch_voice(self, media):
        self.seen.append(media)
        return self.path


class _FakeVideoStore:
    """Stand-in media store that records video and thumbnail fetches."""

    def __init__(self, video_path=None, thumb_path=None):
        self.video_path = video_path
        self.thumb_path = thumb_path
        self.videos = []
        self.thumbs = []

    async def fetch_video(self, media):
        self.videos.append(media)
        return self.video_path

    async def fetch_image(self, media):
        self.thumbs.append(media)
        return self.thumb_path


def _voice_raw(media, text=None, playtime=None):
    voice_item = {"media": media}
    if text is not None:
        voice_item["text"] = text
    if playtime is not None:
        voice_item["playtime"] = playtime
    return _raw(item_list=[{"type": MessageItemType.VOICE, "voice_item": voice_item}])


def _video_raw(media, thumb=None, play_length=None):
    video_item = {"media": media}
    if thumb is not None:
        video_item["thumb_media"] = thumb
    if play_length is not None:
        video_item["play_length"] = play_length
    return _raw(item_list=[{"type": MessageItemType.VIDEO, "video_item": video_item}])


def test_voice_message_without_transcription_gets_placeholder_text():
    inbound = weixin_adapter._to_inbound(_voice_raw({"encrypt_query_param": "q"}))
    assert inbound is not None
    assert inbound.kind == "voice"
    assert inbound.text == "[voice message]"


def test_voice_message_uses_the_wechat_transcription_as_text():
    inbound = weixin_adapter._to_inbound(
        _voice_raw({"encrypt_query_param": "q"}, text="hello there")
    )
    assert inbound is not None
    assert inbound.text == "hello there"


def test_attach_media_names_the_stored_voice_path():
    store = _FakeVoiceStore("/tmp/media/inbound-1-abc.opus")
    raw = _voice_raw({"encrypt_query_param": "q"}, text="hello there", playtime=3)
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == (
        "hello there\n[voice saved at /tmp/media/inbound-1-abc.opus (3s)]"
    )
    assert store.seen == [{"encrypt_query_param": "q"}]


def test_attach_media_keeps_the_voice_placeholder_when_the_fetch_fails():
    store = _FakeVoiceStore(None)
    raw = _voice_raw({"encrypt_query_param": "q"}, text="hello there")
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "hello there"


def test_attach_media_names_the_stored_video_path():
    store = _FakeVideoStore(video_path="/tmp/media/inbound-1-abc.mp4")
    raw = _video_raw({"encrypt_query_param": "v"}, play_length=12)
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None
    assert inbound.kind == "video"

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == (
        "[video message]\n[video saved at /tmp/media/inbound-1-abc.mp4 (12s)]"
    )
    assert store.videos == [{"encrypt_query_param": "v"}]
    assert store.thumbs == []


def test_attach_media_falls_back_to_the_video_thumbnail():
    """A thumbnail is labelled as a thumbnail, never as the video itself."""
    store = _FakeVideoStore(video_path=None, thumb_path="/tmp/media/thumb.jpg")
    raw = _video_raw(
        {"encrypt_query_param": "v"}, thumb={"encrypt_query_param": "t"}
    )
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == (
        "[video message]\n"
        "[video unavailable; thumbnail saved at /tmp/media/thumb.jpg]"
    )
    assert store.thumbs == [{"encrypt_query_param": "t"}]


def test_attach_media_keeps_the_video_placeholder_without_a_thumbnail():
    store = _FakeVideoStore(video_path=None, thumb_path=None)
    raw = _video_raw({"encrypt_query_param": "v"})
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[video message]"
    assert store.thumbs == []


def test_attach_media_ignores_a_voice_without_a_media_descriptor():
    store = _FakeVoiceStore("/tmp/media/inbound-1-abc.opus")
    raw = _raw(item_list=[{"type": MessageItemType.VOICE, "voice_item": {}}])
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[voice message]"
    assert store.seen == []


def test_attach_media_ignores_a_video_without_a_media_descriptor():
    store = _FakeVideoStore(video_path="/tmp/media/inbound-1-abc.mp4")
    raw = _raw(item_list=[{"type": MessageItemType.VIDEO, "video_item": {}}])
    inbound = weixin_adapter._to_inbound(raw)
    assert inbound is not None

    attached = asyncio.run(
        weixin_adapter._attach_media(inbound, raw["item_list"], store)
    )

    assert attached.text == "[video message]"
    assert store.videos == []


def test_voice_file_conversion_returns_mp3_bytes(monkeypatch):
    """Voice fallback returns the non-empty MP3 produced by ffmpeg."""
    class Completed:
        returncode = 0
        stdout = b"ID3converted"
        stderr = b""

    monkeypatch.setattr(weixin_adapter.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        weixin_adapter.subprocess, "run", lambda *args, **kwargs: Completed()
    )

    assert weixin_adapter._convert_voice_to_mp3(b"source") == b"ID3converted"


def test_voice_file_conversion_reports_ffmpeg_failure(monkeypatch):
    """A failed conversion never uploads the original audio as an MP3."""
    class Completed:
        returncode = 1
        stdout = b""
        stderr = b"invalid source"

    monkeypatch.setattr(weixin_adapter.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        weixin_adapter.subprocess, "run", lambda *args, **kwargs: Completed()
    )

    import pytest

    with pytest.raises(RuntimeError, match="invalid source"):
        weixin_adapter._convert_voice_to_mp3(b"source")
