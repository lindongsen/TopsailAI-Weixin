'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Unit tests for inbound media download, decryption, and retention.

These tests pin the parts that fail silently in production: the aes_key has two
accepted encodings, PKCS7 padding must be stripped, the CDN reference must be
URL-encoded, and every failure must return None instead of a path that does not
exist.
'''

import asyncio
import base64
import os
import time

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import weixin_media


def _encrypt(plaintext, key):
    """Encrypt with AES-128-ECB and PKCS7 padding, as the protocol does."""
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


class _ChunkedContent:
    """Yield a controlled sequence of response chunks."""

    def __init__(self, chunks):
        """Retain the chunks returned by the fake response."""
        self._chunks = chunks

    async def iter_chunked(self, size):
        """Yield every chunk independently of the requested chunk size."""
        del size
        for chunk in self._chunks:
            yield chunk


class _ChunkedResponse:
    """Provide the aiohttp response methods used by MediaStore."""

    def __init__(self, chunks):
        """Create a response carrying the controlled chunks."""
        self.content = _ChunkedContent(chunks)

    async def __aenter__(self):
        """Enter the fake response context."""
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        """Leave the fake response context without suppressing failures."""
        return False

    def raise_for_status(self):
        """Model a successful HTTP response."""


class _ChunkedSession:
    """Provide one controlled response from an aiohttp-like session."""

    def __init__(self, chunks):
        """Retain the response chunks for the next GET."""
        self._chunks = chunks

    async def __aenter__(self):
        """Enter the fake session context."""
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        """Leave the fake session context without suppressing failures."""
        return False

    def get(self, url):
        """Return the controlled response for any requested URL."""
        del url
        return _ChunkedResponse(self._chunks)


def _replace_client_session(monkeypatch, chunks):
    """Replace aiohttp.ClientSession with one controlled session."""
    class FakeClientSession:
        """Construct a fake session without external I/O."""

        def __new__(cls):
            """Return the controlled session instance."""
            return _ChunkedSession(chunks)

    monkeypatch.setattr(weixin_media.aiohttp, "ClientSession", FakeClientSession)


def test_parse_aes_key_accepts_raw_16_bytes():
    key = bytes(range(16))
    assert weixin_media.parse_aes_key(base64.b64encode(key).decode()) == key


def test_parse_aes_key_accepts_32_hex_characters():
    key = bytes(range(16))
    encoded = base64.b64encode(key.hex().encode()).decode()
    assert weixin_media.parse_aes_key(encoded) == key


def test_parse_aes_key_rejects_an_unexpected_length():
    encoded = base64.b64encode(b"short").decode()
    with pytest.raises(ValueError):
        weixin_media.parse_aes_key(encoded)


def test_aes128_ecb_decrypt_strips_pkcs7_padding():
    key = bytes(range(16))
    plaintext = b"hello wechat image"
    ciphertext = _encrypt(plaintext, key)
    assert weixin_media.aes128_ecb_decrypt(ciphertext, key) == plaintext


def test_aes128_ecb_decrypt_handles_a_full_padding_block():
    key = bytes(range(16))
    plaintext = b"x" * 16
    ciphertext = _encrypt(plaintext, key)
    assert weixin_media.aes128_ecb_decrypt(ciphertext, key) == plaintext


def test_cdn_download_url_encodes_the_reference():
    url = weixin_media.cdn_download_url(
        "https://cdn.example/c2c", "a/b+c="
    )
    assert url == "https://cdn.example/c2c/download?encrypted_query_param=a%2Fb%2Bc%3D"


def test_cdn_download_url_tolerates_a_trailing_slash():
    url = weixin_media.cdn_download_url("https://cdn.example/c2c/", "ref")
    assert url == "https://cdn.example/c2c/download?encrypted_query_param=ref"


def test_sniff_suffix_names_known_formats():
    assert weixin_media.sniff_suffix(b"\x89PNG\r\n\x1a\nrest") == ".png"
    assert weixin_media.sniff_suffix(b"\xff\xd8\xffrest") == ".jpg"
    assert weixin_media.sniff_suffix(b"GIF89a") == ".gif"
    assert weixin_media.sniff_suffix(b"RIFF\x00\x00\x00\x00WEBPVP8") == ".webp"


def test_sniff_suffix_falls_back_to_bin():
    assert weixin_media.sniff_suffix(b"unknown") == ".bin"


def test_download_reads_every_response_chunk(tmp_path, monkeypatch):
    """The first available network chunk is not the response EOF."""
    chunks = [b"first-4096-byte-window", b"-remaining-response"]
    _replace_client_session(monkeypatch, chunks)
    store = weixin_media.MediaStore(str(tmp_path))

    assert asyncio.run(store._download("ref")) == b"".join(chunks)


def test_download_rejects_a_response_over_the_size_cap(tmp_path, monkeypatch):
    """The size bound applies to the cumulative response body."""
    _replace_client_session(monkeypatch, [b"1234", b"56"])
    monkeypatch.setattr(weixin_media, "MAX_MEDIA_BYTES", 5)
    store = weixin_media.MediaStore(str(tmp_path))

    with pytest.raises(ValueError, match="media exceeds the 5 byte cap"):
        asyncio.run(store._download("ref"))


def test_fetch_image_returns_none_without_a_reference(tmp_path):
    logged = []
    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)
    assert asyncio.run(store.fetch_image({"aes_key": "x"})) is None
    assert any("encrypt_query_param" in message for message in logged)


def test_fetch_image_returns_none_when_the_download_fails(tmp_path):
    logged = []
    key = bytes(range(16))

    async def failing_download(reference, max_bytes=None):
        raise OSError("network down")

    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)
    store._download = failing_download

    media = {
        "encrypt_query_param": "ref",
        "aes_key": base64.b64encode(key).decode(),
    }
    assert asyncio.run(store.fetch_image(media)) is None
    assert any("image handoff failed" in message for message in logged)
    assert list(tmp_path.iterdir()) == []


def test_fetch_image_returns_none_without_an_aes_key(tmp_path):
    logged = []
    downloaded = []

    async def fake_download(reference, max_bytes=None):
        downloaded.append(reference)
        return b"ciphertext"

    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)
    store._download = fake_download

    assert asyncio.run(store.fetch_image({"encrypt_query_param": "ref"})) is None
    assert any("no aes_key" in message for message in logged)
    assert downloaded == []
    assert list(tmp_path.iterdir()) == []


def test_fetch_image_writes_the_decrypted_file(tmp_path):
    key = bytes(range(16))
    plaintext = b"\x89PNG\r\n\x1a\n" + b"payload"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_image(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert path.endswith(".png")
    assert os.path.isabs(path)
    with open(path, "rb") as handle:
        assert handle.read() == plaintext


def test_fetch_image_returns_none_when_decryption_yields_nothing(tmp_path):
    logged = []
    key = bytes(range(16))

    async def empty_download(reference, max_bytes=None):
        return b""

    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)
    store._download = empty_download

    media = {
        "encrypt_query_param": "ref",
        "aes_key": base64.b64encode(key).decode(),
    }
    assert asyncio.run(store.fetch_image(media)) is None
    assert any("image handoff failed" in message for message in logged)


def test_write_prunes_files_older_than_the_retention(tmp_path):
    store = weixin_media.MediaStore(str(tmp_path), max_age_s=60.0)
    stale = tmp_path / "stale.jpg"
    stale.write_bytes(b"old")
    old = time.time() - 3600
    os.utime(stale, (old, old))

    fresh = store._write(b"\xff\xd8\xffnew")

    assert not stale.exists()
    assert os.path.exists(fresh)


def test_write_keeps_files_inside_the_retention(tmp_path):
    store = weixin_media.MediaStore(str(tmp_path), max_age_s=3600.0)
    recent = tmp_path / "recent.jpg"
    recent.write_bytes(b"new")

    store._write(b"\xff\xd8\xffnewer")

    assert recent.exists()


def test_write_creates_the_directory(tmp_path):
    target = tmp_path / "nested" / "media"
    store = weixin_media.MediaStore(str(target))

    path = store._write(b"\xff\xd8\xffnew")

    assert os.path.exists(path)
    assert path.startswith(str(target))


def test_sanitize_file_name_keeps_a_plain_name():
    assert weixin_media.sanitize_file_name("report.pdf") == "report.pdf"


def test_sanitize_file_name_strips_directory_separators():
    assert weixin_media.sanitize_file_name("../../etc/passwd") == "etc_passwd"
    assert weixin_media.sanitize_file_name("a/b\\c.txt") == "a_b_c.txt"


def test_sanitize_file_name_rejects_a_parent_reference():
    assert weixin_media.sanitize_file_name("..") == ""
    assert weixin_media.sanitize_file_name("a..b") == ""


def test_sanitize_file_name_rejects_control_characters():
    assert weixin_media.sanitize_file_name("a\x00b\nc.txt") == "a_b_c.txt"


def test_sanitize_file_name_bounds_the_length_and_keeps_the_extension():
    name = weixin_media.sanitize_file_name("x" * 200 + ".pdf")
    assert len(name) <= weixin_media.MAX_FILE_NAME_CHARS
    assert name.endswith(".pdf")


def test_sanitize_file_name_rejects_a_non_string():
    assert weixin_media.sanitize_file_name(None) == ""
    assert weixin_media.sanitize_file_name(42) == ""


def test_fetch_file_writes_the_decrypted_file_with_its_name(tmp_path):
    key = bytes(range(16))
    plaintext = b"%PDF-1.7 payload"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_file(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            },
            "report.pdf",
        )
    )

    assert path is not None
    assert path.endswith("-report.pdf")
    assert os.path.isabs(path)
    with open(path, "rb") as handle:
        assert handle.read() == plaintext


def test_fetch_file_returns_none_without_an_aes_key(tmp_path):
    logged = []
    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)

    assert asyncio.run(store.fetch_file({"encrypt_query_param": "ref"}, "a.pdf")) is None
    assert any("file media has no aes_key" in message for message in logged)
    assert list(tmp_path.iterdir()) == []


def test_fetch_file_returns_none_when_the_download_fails(tmp_path):
    logged = []
    key = bytes(range(16))

    async def failing_download(reference, max_bytes=None):
        raise OSError("network down")

    store = weixin_media.MediaStore(str(tmp_path), log=logged.append)
    store._download = failing_download

    media = {
        "encrypt_query_param": "ref",
        "aes_key": base64.b64encode(key).decode(),
    }
    assert asyncio.run(store.fetch_file(media, "a.pdf")) is None
    assert any("file handoff failed" in message for message in logged)
    assert list(tmp_path.iterdir()) == []


def test_write_rejects_a_name_that_escapes_the_directory(tmp_path):
    store = weixin_media.MediaStore(str(tmp_path))
    with pytest.raises(ValueError, match="leaves the media directory"):
        store._write(b"data", "../escape.txt")


def test_write_keeps_the_generated_prefix_so_names_cannot_collide(tmp_path):
    store = weixin_media.MediaStore(str(tmp_path))
    first = store._write(b"one", "same.txt")
    second = store._write(b"two", "same.txt")

    assert first != second
    assert os.path.basename(first).endswith("-same.txt")
    assert os.path.basename(second).endswith("-same.txt")


def test_sniff_suffix_names_audio_and_video_formats():
    """The agent picks a MIME type from the extension, so it must be exact."""
    assert weixin_media.sniff_suffix(b"RIFF\x00\x00\x00\x00WAVEfmt ") == ".wav"
    assert weixin_media.sniff_suffix(b"RIFF\x00\x00\x00\x00AVI LIST") == ".avi"
    assert weixin_media.sniff_suffix(b"\x00\x00\x00\x18ftypmp42") == ".mp4"
    assert weixin_media.sniff_suffix(b"\x00\x00\x00\x18ftypM4A ") == ".m4a"
    assert weixin_media.sniff_suffix(b"\x00\x00\x00\x14ftypqt  ") == ".mov"
    assert weixin_media.sniff_suffix(b"OggS\x00\x02\x00\x00OpusHead") == ".opus"
    assert weixin_media.sniff_suffix(b"OggS\x00\x02\x00\x00vorbis") == ".ogg"
    assert weixin_media.sniff_suffix(b"fLaC\x00\x00\x00\x22") == ".flac"
    assert weixin_media.sniff_suffix(b"ID3\x04\x00\x00") == ".mp3"
    assert weixin_media.sniff_suffix(b"\x1aE\xdf\xa3\x01\x00\x00\x00webm") == ".webm"
    assert weixin_media.sniff_suffix(b"\x1aE\xdf\xa3\x01\x00\x00\x00matroska") == ".mkv"
    assert weixin_media.sniff_suffix(b"FLV\x01\x05\x00\x00") == ".flv"
    assert weixin_media.sniff_suffix(b"\x02#!SILK_V3payload") == ".silk"
    assert weixin_media.sniff_suffix(b"#!AMR\npayload") == ".amr"
    assert weixin_media.sniff_suffix(b"\xff\xf1\x50\x80") == ".aac"
    assert weixin_media.sniff_suffix(b"\xff\xfb\x90\x00") == ".mp3"


def test_supported_suffixes_match_the_agent_tool():
    """A suffix outside these sets cannot be read by the multimodal tool."""
    assert ".wav" in weixin_media.supported_suffixes("voice")
    assert ".opus" in weixin_media.supported_suffixes("voice")
    assert ".silk" not in weixin_media.supported_suffixes("voice")
    assert ".mp4" in weixin_media.supported_suffixes("video")
    assert ".mkv" in weixin_media.supported_suffixes("video")
    assert ".wav" not in weixin_media.supported_suffixes("video")


def test_fetch_voice_writes_a_supported_audio_file(tmp_path):
    key = bytes(range(16))
    plaintext = b"OggS\x00\x02\x00\x00OpusHead" + b"audio-body"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_voice(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert path.endswith(".opus")
    with open(path, "rb") as handle:
        assert handle.read() == plaintext


def test_fetch_video_writes_a_supported_video_file(tmp_path):
    key = bytes(range(16))
    plaintext = b"\x00\x00\x00\x18ftypmp42" + b"video-body"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_video(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert path.endswith(".mp4")
    with open(path, "rb") as handle:
        assert handle.read() == plaintext


def test_fetch_voice_transcodes_an_unsupported_format(tmp_path):
    """A SILK payload is converted, because the agent cannot read SILK."""
    key = bytes(range(16))
    plaintext = b"\x02#!SILK_V3" + b"voice-body"
    converted = b"RIFF\x00\x00\x00\x00WAVEfmt " + b"pcm"

    def fake_transcoder(data, suffix, kind):
        assert suffix == ".silk"
        assert kind == "voice"
        return converted, ".wav"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path), transcoder=fake_transcoder)
    store._download = fake_download

    path = asyncio.run(
        store.fetch_voice(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert path.endswith(".wav")
    with open(path, "rb") as handle:
        assert handle.read() == converted


def test_fetch_voice_keeps_the_placeholder_when_conversion_is_unavailable(tmp_path):
    """An unreadable format must not become a path the agent cannot open."""
    logged = []
    key = bytes(range(16))
    plaintext = b"\x02#!SILK_V3" + b"voice-body"

    async def fake_download(reference, max_bytes=None):
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(
        str(tmp_path), log=logged.append, transcoder=lambda data, suffix, kind: None
    )
    store._download = fake_download

    path = asyncio.run(
        store.fetch_voice(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is None
    assert any("unsupported voice format" in message for message in logged)
    assert list(tmp_path.iterdir()) == []


def test_fetch_video_uses_the_video_size_cap(tmp_path):
    """A video gets its own bound, so a short clip is not rejected as an image."""
    key = bytes(range(16))
    plaintext = b"\x00\x00\x00\x18ftypmp42" + b"x" * 40
    seen = []

    async def fake_download(reference, max_bytes=None):
        seen.append(max_bytes)
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(
        str(tmp_path), max_bytes=10, video_max_bytes=1024
    )
    store._download = fake_download

    path = asyncio.run(
        store.fetch_video(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert seen == [1024]


def test_default_store_gives_a_video_the_video_cap(tmp_path):
    """A default store must not hand a video the image cap.

    The two caps exist because a video is larger than an image. If the video
    cap defaulted to the image cap, a short clip would be rejected as if it
    were an oversized image, and the contract that the caps stay separate
    would be silently broken.
    """
    key = bytes(range(16))
    plaintext = b"\x00\x00\x00\x18ftypmp42" + b"x" * 40
    seen = []

    async def fake_download(reference, max_bytes=None):
        seen.append(max_bytes)
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_video(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert seen == [weixin_media.MAX_VIDEO_BYTES]
    assert weixin_media.MAX_VIDEO_BYTES > weixin_media.MAX_MEDIA_BYTES


def test_default_store_gives_an_image_the_media_cap(tmp_path):
    """The video cap must not widen the image bound."""
    key = bytes(range(16))
    plaintext = b"\x89PNG\r\n\x1a\n" + b"x" * 40
    seen = []

    async def fake_download(reference, max_bytes=None):
        seen.append(max_bytes)
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(str(tmp_path))
    store._download = fake_download

    path = asyncio.run(
        store.fetch_image(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert seen == [weixin_media.MAX_MEDIA_BYTES]


def test_fetch_image_uses_the_media_size_cap(tmp_path):
    """An image keeps the smaller bound, so the video cap cannot widen it."""
    key = bytes(range(16))
    plaintext = b"\x89PNG\r\n\x1a\n" + b"x" * 8
    seen = []

    async def fake_download(reference, max_bytes=None):
        seen.append(max_bytes)
        return _encrypt(plaintext, key)

    store = weixin_media.MediaStore(
        str(tmp_path), max_bytes=10, video_max_bytes=1024
    )
    store._download = fake_download

    path = asyncio.run(
        store.fetch_image(
            {
                "encrypt_query_param": "ref",
                "aes_key": base64.b64encode(key).decode(),
            }
        )
    )

    assert path is not None
    assert seen == [10]


def test_transcode_media_returns_none_without_ffmpeg(monkeypatch):
    """No converter means no path, never a file the agent cannot read."""
    monkeypatch.setattr(weixin_media.shutil, "which", lambda name: None)
    assert weixin_media.transcode_media(b"payload", ".silk", "voice") is None


def test_transcode_media_returns_none_when_ffmpeg_fails(monkeypatch):
    """A failed conversion must not be reported as a usable file."""
    monkeypatch.setattr(weixin_media.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    class _Completed:
        returncode = 1

    monkeypatch.setattr(
        weixin_media.subprocess, "run", lambda *args, **kwargs: _Completed()
    )
    assert weixin_media.transcode_media(b"payload", ".silk", "voice") is None
