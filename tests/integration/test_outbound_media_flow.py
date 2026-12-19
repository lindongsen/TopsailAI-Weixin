'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-12-19
Purpose: Integration tests for encrypted outbound WeChat media transport.
'''

import asyncio
import base64

import pytest
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import weixin_adapter
from weixin_bot.types import MessageItemType


def _decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt and unpad one test upload using the requested AES key."""
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    pad_size = padded[-1]
    assert 1 <= pad_size <= 16
    assert padded[-pad_size:] == bytes([pad_size]) * pad_size
    return padded[:-pad_size]


@pytest.mark.parametrize(
    ("kind", "suffix", "raw", "media_type", "item_type", "item_name"),
    [
        ("image", ".jpg", b"image-bytes", 1, MessageItemType.IMAGE, "image_item"),
        ("video", ".mp4", b"video-bytes", 2, MessageItemType.VIDEO, "video_item"),
        ("file", ".txt", b"file-bytes", 3, MessageItemType.FILE, "file_item"),
    ],
)
def test_media_upload_is_encrypted_and_uses_the_matching_item(
    tmp_path, kind, suffix, raw, media_type, item_type, item_name
):
    """The fake iLink/CDN boundary sees encrypted bytes and the right item."""
    captured = {}

    async def get_upload_url(request):
        captured["upload_request"] = await request.json()
        url = f"http://127.0.0.1:{request.url.port}/cdn-upload"
        return web.json_response({"ret": 0, "upload_full_url": url})

    async def upload(request):
        captured["ciphertext"] = await request.read()
        return web.Response(headers={"x-encrypted-param": "encrypted-reference"})

    async def send_message(request):
        captured["send_request"] = await request.json()
        return web.json_response({"ret": 0, "message_id": "accepted-id"})

    async def scenario():
        app = web.Application()
        app.router.add_post("/ilink/bot/getuploadurl", get_upload_url)
        app.router.add_post("/cdn-upload", upload)
        app.router.add_post("/ilink/bot/sendmessage", send_message)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        source = tmp_path / f"source{suffix}"
        source.write_bytes(raw)
        adapter = weixin_adapter.WeixinAdapter(
            str(tmp_path / "credentials.json"),
            f"http://127.0.0.1:{port}",
        )
        adapter._token = "test-token"
        try:
            await getattr(adapter, f"send_{kind}")(
                "test-user", "test-context", str(source)
            )
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    upload_request = captured["upload_request"]
    expected_plaintext = raw
    key = bytes.fromhex(upload_request["aeskey"])
    assert upload_request["media_type"] == media_type
    assert upload_request["rawsize"] == len(expected_plaintext)
    assert upload_request["filesize"] == len(captured["ciphertext"])
    assert _decrypt(captured["ciphertext"], key) == expected_plaintext

    message = captured["send_request"]["msg"]
    assert message["to_user_id"] == "test-user"
    assert message["context_token"] == "test-context"
    item = message["item_list"][0]
    assert item["type"] == item_type
    media = item[item_name]["media"]
    assert media["encrypt_query_param"] == "encrypted-reference"
    assert base64.b64decode(media["aes_key"]) == key.hex().encode("ascii")
    assert media["encrypt_type"] == 1
    if kind == "file":
        assert item["file_item"]["file_name"] == "source.txt"
        assert item["file_item"]["len"] == str(len(raw))



def test_voice_file_fallback_uploads_converted_mp3_bytes_and_name(tmp_path):
    """Voice fallback uploads converted MP3 bytes under an MP3 file name."""
    captured = {}
    raw = b"original-ogg-audio"
    converted = b"ID3converted-mp3"

    async def get_upload_url(request):
        captured["upload_request"] = await request.json()
        url = f"http://127.0.0.1:{request.url.port}/cdn-upload"
        return web.json_response({"ret": 0, "upload_full_url": url})

    async def upload(request):
        captured["ciphertext"] = await request.read()
        return web.Response(headers={"x-encrypted-param": "voice-file-reference"})

    async def send_message(request):
        captured["send_request"] = await request.json()
        return web.json_response({"ret": 0, "message_id": "accepted-id"})

    async def scenario():
        app = web.Application()
        app.router.add_post("/ilink/bot/getuploadurl", get_upload_url)
        app.router.add_post("/cdn-upload", upload)
        app.router.add_post("/ilink/bot/sendmessage", send_message)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        source = tmp_path / "spoken-message.ogg"
        source.write_bytes(raw)
        adapter = weixin_adapter.WeixinAdapter(
            str(tmp_path / "credentials.json"),
            f"http://127.0.0.1:{port}",
            voice_file_converter=lambda data: converted if data == raw else b"",
        )
        adapter._token = "test-token"
        try:
            await adapter.send_voice_as_file(
                "test-user", "test-context", str(source)
            )
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    upload_request = captured["upload_request"]
    key = bytes.fromhex(upload_request["aeskey"])
    assert upload_request["media_type"] == weixin_adapter.MEDIA_TYPE_FILE
    assert _decrypt(captured["ciphertext"], key) == converted
    item = captured["send_request"]["msg"]["item_list"][0]
    assert item["type"] == MessageItemType.FILE
    assert item["file_item"]["file_name"] == "spoken-message.mp3"
    assert item["file_item"]["len"] == str(len(converted))
