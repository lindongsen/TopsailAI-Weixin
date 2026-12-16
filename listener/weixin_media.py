'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-25
Purpose: Download and decrypt inbound WeChat media behind one bounded store.

The iLink protocol encrypts media with AES-128-ECB and leaves both transport and
decryption to the caller. The delivery seam carries text only, so an inbound
image, file, voice message or video becomes a local file whose absolute path is
named in the delivered text.

Every failure returns None and is logged. A path that does not exist, or that
holds ciphertext or a format the agent cannot read, must never be handed to the
agent, because the agent would then claim it read media it never saw.
'''

import asyncio
import base64
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import aiohttp
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
# A received file must outlive the conversation that produced it, so the default
# retention is 30 days. It stays a bound: the store is still pruned by age.
DEFAULT_MEDIA_MAX_AGE_S = 2592000.0
DEFAULT_MEDIA_TIMEOUT_S = 30.0
MAX_MEDIA_BYTES = 20 * 1024 * 1024
# A short video is larger than an image, so it gets its own bound. The value
# stays explicit and configurable: an unbounded download would let one message
# exhaust memory and disk.
MAX_VIDEO_BYTES = 64 * 1024 * 1024
TRANSCODE_TIMEOUT_S = 60.0
AES_BLOCK_SIZE = 16

# These mirror the extensions the agent's multimodal tool maps to a MIME type.
# A file outside these sets cannot be read by recognize_voice or recognize_video,
# so it must be converted before it is handed over.
SUPPORTED_AUDIO_SUFFIXES = frozenset(
    {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus", ".wma"}
)
SUPPORTED_VIDEO_SUFFIXES = frozenset(
    {".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv"}
)


def parse_aes_key(aes_key_b64: str) -> bytes:
    """Decode the protocol aes_key into a 16-byte AES key.

    The protocol sends the key base64-encoded, and the decoded payload is either
    the raw 16 bytes or 32 hexadecimal characters.

    Args:
        aes_key_b64 (str): The base64 aes_key from the media descriptor.

    Returns:
        bytes: The 16-byte AES key.

    Raises:
        ValueError: When the decoded payload is neither form.
    """
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == AES_BLOCK_SIZE:
        return decoded
    if len(decoded) == 2 * AES_BLOCK_SIZE:
        text = decoded.decode("ascii", errors="ignore")
        if text and all(char in "0123456789abcdefABCDEF" for char in text):
            return bytes.fromhex(text)
    raise ValueError(f"unexpected aes_key format ({len(decoded)} decoded bytes)")


def aes128_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-128-ECB ciphertext and strip PKCS7 padding.

    Args:
        ciphertext (bytes): The encrypted media bytes.
        key (bytes): The 16-byte AES key.

    Returns:
        bytes: The plaintext media bytes.
    """
    decryptor = Cipher(
        algorithms.AES(key), modes.ECB(), backend=default_backend()
    ).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    if not padded:
        return padded
    pad_len = padded[-1]
    if 1 <= pad_len <= AES_BLOCK_SIZE and padded.endswith(bytes([pad_len]) * pad_len):
        return padded[:-pad_len]
    return padded


def cdn_download_url(cdn_base_url: str, encrypted_query_param: str) -> str:
    """Build the CDN download URL for one encrypted media reference.

    Args:
        cdn_base_url (str): The configured CDN base URL.
        encrypted_query_param (str): The media reference from the descriptor.

    Returns:
        str: The absolute download URL.
    """
    encoded = quote(encrypted_query_param, safe="")
    return f"{cdn_base_url.rstrip('/')}/download?encrypted_query_param={encoded}"


def sniff_suffix(data: bytes) -> str:
    """Name the file extension from the media magic bytes.

    The extension is what the agent's multimodal tool uses to pick a MIME type,
    so an audio or video payload must be named correctly rather than saved as
    ``.bin``.

    Args:
        data (bytes): The decrypted media bytes.

    Returns:
        str: A file extension, or .bin when the format is unknown.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"GIF8"):
        return ".gif"
    if data[:4] == b"RIFF":
        container = data[8:12]
        if container == b"WEBP":
            return ".webp"
        if container == b"WAVE":
            return ".wav"
        if container == b"AVI ":
            return ".avi"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"M4A ", b"M4B "):
            return ".m4a"
        if brand == b"qt  ":
            return ".mov"
        return ".mp4"
    if data[:4] == b"OggS":
        # Opus travels inside an Ogg container; the agent accepts both, but the
        # precise name keeps the MIME type honest.
        return ".opus" if b"OpusHead" in data[:64] else ".ogg"
    if data[:4] == b"fLaC":
        return ".flac"
    if data[:3] == b"ID3":
        return ".mp3"
    if data[:4] == b"\x1aE\xdf\xa3":
        return ".webm" if b"webm" in data[:64] else ".mkv"
    if data[:3] == b"FLV":
        return ".flv"
    if data[:16] == (
        b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"
    ):
        return ".wmv"
    if data[:10] == b"\x02#!SILK_V3" or data[:9] == b"#!SILK_V3":
        return ".silk"
    if data[:5] == b"#!AMR":
        return ".amr"
    if len(data) > 1 and data[0] == 0xFF:
        second = data[1]
        # ADTS AAC and MPEG audio share the 0xFF sync byte; the layer bits tell
        # them apart, because ADTS always carries layer 00.
        if (second & 0xF6) == 0xF0:
            return ".aac"
        if (second & 0xE0) == 0xE0 and (second & 0x06) != 0:
            return ".mp3"
    return ".bin"


def supported_suffixes(kind: str) -> frozenset[str]:
    """Return the extensions the agent can read for one media kind.

    Args:
        kind (str): One of voice or video.

    Returns:
        frozenset[str]: The accepted extensions for that kind.
    """
    return SUPPORTED_AUDIO_SUFFIXES if kind == "voice" else SUPPORTED_VIDEO_SUFFIXES


def transcode_media(data: bytes, suffix: str, kind: str) -> tuple[bytes, str] | None:
    """Convert an unreadable audio or video payload into a supported format.

    WeChat voice messages are often SILK or AMR, which the agent's multimodal
    tool does not accept. Handing over such a file would produce a path the
    agent cannot open, so the payload is converted first. When no converter is
    available the caller keeps the placeholder instead of a useless path.

    Args:
        data (bytes): The decrypted media bytes.
        suffix (str): The detected source extension.
        kind (str): One of voice or video.

    Returns:
        tuple[bytes, str] | None: The converted bytes and their extension, or
            None when conversion is unavailable or fails.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    target_suffix = ".wav" if kind == "voice" else ".mp4"
    with tempfile.TemporaryDirectory() as workdir:
        source = Path(workdir) / f"source{suffix or '.bin'}"
        target = Path(workdir) / f"target{target_suffix}"
        source.write_bytes(data)
        command = [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", str(source)]
        if kind == "voice":
            command += ["-vn", "-acodec", "pcm_s16le"]
        else:
            # Remuxing keeps the original streams, so a short video is not
            # re-encoded and the conversion stays cheap.
            command += ["-c", "copy"]
        command.append(str(target))
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=TRANSCODE_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0 or not target.exists():
            return None
        converted = target.read_bytes()
        if not converted:
            return None
        return converted, target_suffix


MAX_FILE_NAME_CHARS = 80
_UNSAFE_NAME_CHARS = frozenset('/\\\x00\r\n\t')


def sanitize_file_name(name: str) -> str:
    """Reduce a remote file name to one safe path component.

    The remote name is attacker-controlled, so it must never contribute a
    directory separator, a parent reference, or an unbounded length. The stored
    file keeps a generated prefix, so the name is only a readable suffix.

    Args:
        name (str): The remote file name from the file item.

    Returns:
        str: A safe suffix, or an empty string when nothing usable remains.
    """
    if not isinstance(name, str):
        return ""
    cleaned = "".join(
        "_" if char in _UNSAFE_NAME_CHARS or not char.isprintable() else char
        for char in name.strip()
    )
    cleaned = cleaned.strip("._ ")
    if not cleaned or ".." in cleaned:
        return ""
    if len(cleaned) > MAX_FILE_NAME_CHARS:
        stem, dot, extension = cleaned.rpartition(".")
        if dot and stem and len(extension) <= 8:
            keep = MAX_FILE_NAME_CHARS - len(extension) - 1
            cleaned = f"{stem[:keep]}.{extension}"
        else:
            cleaned = cleaned[:MAX_FILE_NAME_CHARS]
    return cleaned


class MediaStore:
    """Bounded local store for decrypted inbound media."""

    def __init__(
        self,
        directory: str,
        cdn_base_url: str = DEFAULT_CDN_BASE_URL,
        max_age_s: float = DEFAULT_MEDIA_MAX_AGE_S,
        timeout_s: float = DEFAULT_MEDIA_TIMEOUT_S,
        log: Callable[[str], None] | None = None,
        max_bytes: int = MAX_MEDIA_BYTES,
        video_max_bytes: int = MAX_VIDEO_BYTES,
        transcoder: Callable[[bytes, str, str], tuple[bytes, str] | None] | None = None,
    ) -> None:
        """Store the retention and transport settings.

        Args:
            directory (str): Where decrypted media is written.
            cdn_base_url (str): The CDN base URL used for downloads.
            max_age_s (float): Age after which a stored file is deleted.
            timeout_s (float): Per-download timeout.
            log (Callable[[str], None] | None): Sink for failures and deletions.
            max_bytes (int): Size cap for images, files and voice.
            video_max_bytes (int): Size cap for video, which is larger than an
                image and must not inherit the image cap.
            transcoder (Callable | None): Converts an unreadable payload; the
                default uses ffmpeg when it is installed.
        """
        self._directory = Path(directory)
        self._cdn_base_url = cdn_base_url
        self._max_age_s = max_age_s
        self._timeout_s = timeout_s
        self._log = log or (lambda message: None)
        self._max_bytes = max_bytes
        self._video_max_bytes = video_max_bytes
        self._transcoder = transcoder or transcode_media

    async def fetch_image(self, media: dict[str, Any]) -> str | None:
        """Download, decrypt and store one image, returning its absolute path.

        Args:
            media (dict[str, Any]): The CDNMedia descriptor of an image item.

        Returns:
            str | None: The absolute path, or None when the media is unusable.
        """
        return await self.fetch_media(media, kind="image")

    async def fetch_file(
        self, media: dict[str, Any], file_name: str = ""
    ) -> str | None:
        """Download, decrypt and store one file, returning its absolute path.

        Args:
            media (dict[str, Any]): The CDNMedia descriptor of a file item.
            file_name (str): The remote file name, sanitised before use.

        Returns:
            str | None: The absolute path, or None when the media is unusable.
        """
        return await self.fetch_media(media, kind="file", file_name=file_name)

    async def fetch_voice(self, media: dict[str, Any]) -> str | None:
        """Download, decrypt and store one voice message.

        Args:
            media (dict[str, Any]): The CDNMedia descriptor of a voice item.

        Returns:
            str | None: The absolute path, or None when the media is unusable.
        """
        return await self.fetch_media(media, kind="voice")

    async def fetch_video(self, media: dict[str, Any]) -> str | None:
        """Download, decrypt and store one video.

        Args:
            media (dict[str, Any]): The CDNMedia descriptor of a video item.

        Returns:
            str | None: The absolute path, or None when the media is unusable.
        """
        return await self.fetch_media(media, kind="video")

    async def fetch_media(
        self,
        media: dict[str, Any],
        kind: str = "image",
        file_name: str = "",
        max_bytes: int | None = None,
    ) -> str | None:
        """Download, decrypt and store one media item, returning its path.

        Every failure returns None and is logged. A path that does not exist, or
        that holds ciphertext or an unreadable format, must never be handed to
        the agent.

        Args:
            media (dict[str, Any]): The CDNMedia descriptor of the item.
            kind (str): The item kind, used for logging and format policy.
            file_name (str): Optional remote file name to preserve.
            max_bytes (int | None): Explicit size cap, overriding the kind cap.

        Returns:
            str | None: The absolute path, or None when the media is unusable.
        """
        reference = media.get("encrypt_query_param")
        if not isinstance(reference, str) or not reference:
            self._log(f"{kind} media has no encrypt_query_param; keeping placeholder")
            return None

        aes_key = media.get("aes_key")
        if not isinstance(aes_key, str) or not aes_key:
            # Without a key the bytes stay encrypted. Writing them would hand
            # the agent a path that exists but cannot be opened, which reads as
            # a successful handoff while the media is unusable.
            self._log(f"{kind} media has no aes_key; keeping placeholder")
            return None

        safe_name = sanitize_file_name(file_name) if kind == "file" else ""
        limit = max_bytes
        if limit is None and kind == "video":
            limit = self._video_max_bytes
        if limit is None:
            limit = self._max_bytes
        try:
            raw = await self._download(reference, limit)
            raw = aes128_ecb_decrypt(raw, parse_aes_key(aes_key))
            if not raw:
                raise ValueError("decrypted media is empty")
            suffix = "" if safe_name else sniff_suffix(raw)
            if kind in ("voice", "video") and suffix not in supported_suffixes(kind):
                converted = await asyncio.to_thread(self._transcoder, raw, suffix, kind)
                if converted is None:
                    raise ValueError(
                        f"unsupported {kind} format {suffix or 'unknown'}"
                    )
                raw, suffix = converted
            return await asyncio.to_thread(self._write, raw, safe_name, suffix)
        except Exception as error:
            self._log(
                f"{kind} handoff failed: {type(error).__name__}: {error}; "
                "keeping placeholder"
            )
            return None

    async def _download(self, reference: str, max_bytes: int | None = None) -> bytes:
        """Fetch the encrypted media bytes with a bounded size and timeout.

        Args:
            reference (str): The encrypted query parameter.
            max_bytes (int | None): Size cap, or None for the module default.

        Returns:
            bytes: The complete encrypted media response.

        Raises:
            ValueError: When the response exceeds the size cap.
            aiohttp.ClientError: When the transport fails.
        """
        url = cdn_download_url(self._cdn_base_url, reference)
        limit = max_bytes if max_bytes is not None else MAX_MEDIA_BYTES

        async def _fetch() -> bytes:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    response.raise_for_status()
                    chunks = []
                    total = 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > limit:
                            raise ValueError(
                                f"media exceeds the {limit} byte cap"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks)

        return await asyncio.wait_for(_fetch(), timeout=self._timeout_s)

    def _write(self, data: bytes, name: str = "", suffix: str = "") -> str:
        """Write the media to a unique file and prune expired files.

        The generated prefix keeps every stored file unique, so a remote name
        can never collide with an existing entry or escape the store.

        Args:
            data (bytes): The decrypted media bytes.
            name (str): Optional sanitised remote file name to preserve.
            suffix (str): Optional extension, overriding magic-byte detection.

        Returns:
            str: The absolute path of the written file.

        Raises:
            ValueError: When the resolved path leaves the media directory.
        """
        self._directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = int(time.time() * 1000)
        extension = f"-{name}" if name else (suffix or sniff_suffix(data))
        target = self._directory / f"inbound-{stamp}-{id(data):x}{extension}"
        if target.resolve().parent != self._directory.resolve():
            raise ValueError("resolved media path leaves the media directory")
        target.write_bytes(data)
        target.chmod(0o600)
        self._prune()
        return str(target.resolve())

    def _prune(self) -> None:
        """Delete stored media older than the retention age."""
        cutoff = time.time() - self._max_age_s
        try:
            entries = list(self._directory.iterdir())
        except OSError as error:
            self._log(f"media prune could not list the store: {error}")
            return

        for entry in entries:
            if not entry.is_file():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    self._log(f"deleted expired inbound media: {entry.name}")
            except OSError as error:
                self._log(f"media prune could not delete {entry.name}: {error}")
