'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Isolate every weixin-bot-sdk protocol call behind one adapter.

weixin-bot-sdk is a community port of the official iLink Bot protocol, not a
Tencent-published package. Pinning the version and routing every call through
this module means a protocol change touches one file instead of the whole
listener.

The adapter also owns the two protocol rules that are easy to get wrong:
text must be split so each chunk stays under the WeChat byte limit, and every
reply must echo the context_token of an inbound message from the same
conversation.
'''

import asyncio
import base64
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from qr_render import print_qr
from weixin_bot import api, auth
from weixin_bot.types import MessageItemType, MessageType

from message_index import MessageIndex
from weixin_media import MediaStore, sanitize_file_name

MAX_TEXT_BYTES = 4000
MAX_TEXT_CHARS = 2000
QUOTE_MAX_CHARS = 500
QUOTE_TRUNCATION_MARKER = "...[quote truncated]"
POLL_TIMEOUT_S = 45.0
QR_POLL_INTERVAL_MS = 2000
ILINK_CHANNEL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = "132106"
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
MEDIA_UPLOAD_RETRIES = 3
MEDIA_UPLOAD_TIMEOUT_S = 60.0
VOICE_TRANSCODE_TIMEOUT_S = 60.0
MEDIA_TYPE_IMAGE = 1
MEDIA_TYPE_VIDEO = 2
MEDIA_TYPE_FILE = 3


class SessionExpired(Exception):
    """Raised when the bot token is no longer accepted by the server."""


@dataclass(frozen=True)
class UploadedMedia:
    """One encrypted object accepted by the WeChat CDN."""

    media: dict[str, Any]
    raw_size: int
    cipher_size: int


def _encrypt_media(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt media with the iLink AES-128-ECB and PKCS7 contract."""
    pad_size = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_size]) * pad_size
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def _convert_voice_to_mp3(data: bytes) -> bytes:
    """Convert one bounded audio source to a widely playable MP3 file."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for voice file fallback")
    completed = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-vn",
            "-f",
            "mp3",
            "pipe:1",
        ],
        input=data,
        capture_output=True,
        timeout=VOICE_TRANSCODE_TIMEOUT_S,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"voice MP3 conversion failed: {detail or 'ffmpeg failed'}"
        )
    return completed.stdout


@dataclass
class InboundMessage:
    """One inbound WeChat message, normalised for the listener."""

    user_id: str
    text: str
    kind: str
    timestamp_ms: int
    context_token: str


@dataclass
class PollResult:
    """One long-poll outcome."""

    cursor: str
    messages: list[InboundMessage]


def _normalise_item_type(value: Any) -> MessageItemType | None:
    """Return a documented item type from compatible wire representations.

    Args:
        value (Any): The raw ``type`` field.

    Returns:
        MessageItemType | None: The recognised type, or None when unsupported.
    """
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        names = {item.name.lower(): item for item in MessageItemType}
        named = names.get(stripped.lower())
        if named is not None:
            return named
        try:
            value = int(stripped)
        except ValueError:
            return None
    try:
        return MessageItemType(value)
    except (TypeError, ValueError):
        return None


def _kind_of(item_list: list[dict[str, Any]]) -> str:
    """Map the first message item to a short kind name.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        str: One of text, image, voice, file, video, or unknown.
    """
    if not item_list:
        return "unknown"

    item_type = _normalise_item_type(item_list[0].get("type"))
    return item_type.name.lower() if item_type is not None else "unknown"


def _readable_of(item: dict[str, Any]) -> str | None:
    """Return readable text from one item, ignoring any nested quote.

    Content fields are authoritative when present. This preserves text when the
    service uses a compatible string representation or omits a redundant type.

    Args:
        item (dict[str, Any]): One raw message item.

    Returns:
        str | None: The readable text, or None when the item carries none.
    """
    text_item = item.get("text_item")
    if isinstance(text_item, dict):
        text = text_item.get("text")
        if isinstance(text, str):
            return text

    voice_item = item.get("voice_item")
    if isinstance(voice_item, dict):
        text = voice_item.get("text")
        if isinstance(text, str) and text:
            return text
    return None


def _wire_value(value: Any) -> str:
    """Render one wire value safely inside a single-line placeholder."""
    try:
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        rendered = repr(value)
    return rendered.replace("\r", "\\r").replace("\n", "\\n")[:120]


def _quote_body(
    ref_msg: dict[str, Any],
    resolve: Callable[[str], str | None] | None = None,
) -> str:
    """Render quoted content, resolving a bare pointer when possible.

    WeChat does not always repeat the quoted body. A quote of a message the bot
    itself sent arrives as a bare pointer: only ``msg_id``, ``type``, timestamps
    and empty lists, with no content field anywhere. The protocol exposes no
    fetch-by-msg_id operation, so the body can only be recovered from what this
    bridge already observed on the conversation.

    Args:
        ref_msg (dict[str, Any]): The ref_msg payload of an inbound item.
        resolve (Callable[[str], str | None] | None): Looks up a message id in
            the local index, or None when no index is available.

    Returns:
        str: The quoted content, never empty or generically unknown.
    """
    quoted_item = ref_msg.get("message_item")
    title = ref_msg.get("title")
    readable_title = title.strip() if isinstance(title, str) else ""

    if isinstance(quoted_item, dict):
        readable = _readable_of(quoted_item)
        if readable is not None and readable.strip():
            return readable

        item_type = _normalise_item_type(quoted_item.get("type"))
        if item_type is not None and item_type != MessageItemType.TEXT:
            placeholder = f"[quoted {item_type.name.lower()}]"
            return f"{placeholder} {readable_title}" if readable_title else placeholder
        if readable_title:
            return readable_title

        # The item carries no content of its own. Before reporting that, try the
        # local index: a quote of a bot-authored message is exactly this shape,
        # and the bridge has already seen that message's text.
        resolved = _resolve_quoted(quoted_item, resolve)
        if resolved is not None:
            return resolved

        if item_type == MessageItemType.TEXT:
            return "[quoted text with no decodable content]"
        # The type is outside the documented enum and the item carries no
        # content. The body is absent from the wire message, so say that
        # plainly while still naming the type for diagnosis.
        return (
            "[quoted message content not provided by WeChat "
            f"(type: {_wire_value(quoted_item.get('type'))})]"
        )

    if readable_title:
        return readable_title
    if quoted_item is not None:
        return f"[quoted malformed message item: {_wire_value(type(quoted_item).__name__)}]"
    return "[quoted message with no decodable content]"


def _resolve_quoted(
    quoted_item: dict[str, Any],
    resolve: Callable[[str], str | None] | None,
) -> str | None:
    """Return the locally recorded text of a quoted message, when known.

    Args:
        quoted_item (dict[str, Any]): The quoted ``message_item``.
        resolve (Callable[[str], str | None] | None): The index lookup.

    Returns:
        str | None: The recorded text, or None when it cannot be resolved.
    """
    if resolve is None:
        return None
    msg_id = quoted_item.get("msg_id")
    if not isinstance(msg_id, str) or not msg_id:
        return None
    try:
        resolved = resolve(msg_id)
    except Exception:
        # A broken index must never break quote rendering.
        return None
    if isinstance(resolved, str) and resolved.strip():
        return resolved
    return None


def _bound_quote(text: str) -> str:
    """Bound a quote so it cannot dominate the delivered message.

    Args:
        text (str): The rendered quote.

    Returns:
        str: The quote, truncated with an explicit marker when too long.
    """
    if len(text) <= QUOTE_MAX_CHARS:
        return text
    return text[:QUOTE_MAX_CHARS] + QUOTE_TRUNCATION_MARKER


def _body_of(item_list: list[dict[str, Any]]) -> str:
    """Return only the message's own text, without any quote envelope.

    The index records what a message itself said. A message that is itself a
    quote must not be stored with its envelope, because the envelope describes
    another message and would make the stored text unusable as that message's
    body.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        str: The message's own text, or a placeholder for non-text messages.
    """
    for item in item_list:
        readable = _readable_of(item)
        if readable is not None:
            return readable
    return f"[{_kind_of(item_list)} message]"

def _message_ids(
    raw: dict[str, Any],
    item_list: list[dict[str, Any]],
) -> list[str]:
    """Return every identifier a later quote might use for this message.

    A quote does not carry the envelope's ``message_id``. It carries the
    ``msg_id`` of the quoted item, and the two live in different namespaces:
    the envelope id is a bare number while an item id may carry a ``v1:``
    prefix. Recording only the envelope id therefore never matches a quote, so
    every candidate id is returned and all of them are recorded for the same
    body.

    Args:
        raw (dict[str, Any]): One entry from the getupdates msgs list.
        item_list (list[dict[str, Any]]): That entry's raw item list.

    Returns:
        list[str]: Usable ids in priority order, without duplicates.
    """
    candidates: list[Any] = [raw.get("message_id")]
    for item in item_list:
        if isinstance(item, dict):
            candidates.append(item.get("msg_id"))
    ids: list[str] = []
    for candidate in candidates:
        if isinstance(candidate, bool) or not isinstance(candidate, (int, str)):
            continue
        key = str(candidate).strip()
        if key and key not in ids:
            ids.append(key)
    return ids


def _response_message_ids(value: Any) -> list[str]:
    """Return server message ids found anywhere in a send response.

    The installed SDK does not define the successful ``sendmessage`` response
    schema. Search nested objects for the common ``msg_id`` and ``message_id``
    spellings instead of assuming one unverified response shape.

    Args:
        value (Any): Parsed JSON returned by ``sendmessage``.

    Returns:
        list[str]: Non-empty message ids in encounter order, without duplicates.
    """
    found: list[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                normalised = str(key).lower().replace("_", "").replace("-", "")
                if normalised in {"msgid", "messageid"}:
                    if isinstance(child, bool) or not isinstance(child, (int, str)):
                        continue
                    candidate = str(child).strip()
                    if candidate and candidate not in found:
                        found.append(candidate)
                    continue
                visit(child)
            return
        if isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return found


def _text_of(
    item_list: list[dict[str, Any]],
    resolve: Callable[[str], str | None] | None = None,
) -> str:
    """Extract readable text from a message item list.

    A quoted message is flattened ahead of the operator's own text, because the
    delivery seam carries text only and the agent cannot see the quote otherwise.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.
        resolve (Callable[[str], str | None] | None): Looks up a quoted message
            id in the local index, or None when no index is available.

    Returns:
        str: The text content, or a placeholder for non-text messages.
    """
    ref_msg: dict[str, Any] | None = None
    for item in item_list:
        candidate = item.get("ref_msg")
        if isinstance(candidate, dict) and candidate:
            ref_msg = candidate
            break

    body = _body_of(item_list)
    if ref_msg is None:
        return body

    quote = _bound_quote(_quote_body(ref_msg, resolve))
    return f"[Quoted message]\n{quote}\n[End quote]\n\n{body}"


def _image_media_of(item_list: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the media descriptor of the first top-level image item.

    Only a top-level image is downloaded. A quoted image stays a named
    placeholder, because the quote is already bounded text.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        dict[str, Any] | None: The CDNMedia descriptor, or None when absent.
    """
    for item in item_list:
        if _normalise_item_type(item.get("type")) != MessageItemType.IMAGE:
            continue
        image_item = item.get("image_item") or {}
        media = image_item.get("media")
        if not isinstance(media, dict) or not media:
            return None
        if media.get("aes_key"):
            return media
        # The protocol carries the key in two places: CDNMedia.aes_key and the
        # item-level ImageItem.aeskey. Reading only the first silently skips
        # decryption when the payload uses the second, which would hand the
        # agent a file holding ciphertext.
        item_key = image_item.get("aeskey")
        if isinstance(item_key, str) and item_key:
            return {**media, "aes_key": item_key}
        return media
    return None


def _file_of(
    item_list: list[dict[str, Any]],
) -> tuple[dict[str, Any], str, str] | None:
    """Return the media descriptor, name and size of the first file item.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        tuple[dict[str, Any], str, str] | None: The CDNMedia descriptor, the
            remote file name, and the declared size, or None when absent.
    """
    for item in item_list:
        if _normalise_item_type(item.get("type")) != MessageItemType.FILE:
            continue
        file_item = item.get("file_item") or {}
        media = file_item.get("media")
        if not isinstance(media, dict) or not media:
            return None
        name = file_item.get("file_name")
        size = file_item.get("len")
        return (
            media,
            name if isinstance(name, str) else "",
            str(size) if isinstance(size, (str, int)) else "",
        )
    return None


def _voice_of(
    item_list: list[dict[str, Any]],
) -> tuple[dict[str, Any], str, str] | None:
    """Return the media descriptor, transcription and playtime of a voice item.

    WeChat often attaches its own transcription. It is delivered as text, and
    the audio is delivered as a path so the agent can re-check a transcription
    it does not trust.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        tuple[dict[str, Any], str, str] | None: The CDNMedia descriptor, the
            transcription, and the playtime, or None when absent.
    """
    for item in item_list:
        if _normalise_item_type(item.get("type")) != MessageItemType.VOICE:
            continue
        voice_item = item.get("voice_item") or {}
        media = voice_item.get("media")
        if not isinstance(media, dict) or not media:
            return None
        transcription = voice_item.get("text")
        playtime = voice_item.get("playtime")
        return (
            media,
            transcription if isinstance(transcription, str) else "",
            str(playtime) if isinstance(playtime, (str, int)) else "",
        )
    return None


def _video_of(
    item_list: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None, str] | None:
    """Return the media descriptor, thumbnail and length of a video item.

    Args:
        item_list (list[dict[str, Any]]): The raw item list.

    Returns:
        tuple[dict[str, Any], dict[str, Any] | None, str] | None: The CDNMedia
            descriptor, the optional thumbnail descriptor, and the play length,
            or None when absent.
    """
    for item in item_list:
        if _normalise_item_type(item.get("type")) != MessageItemType.VIDEO:
            continue
        video_item = item.get("video_item") or {}
        media = video_item.get("media")
        if not isinstance(media, dict) or not media:
            return None
        thumb = video_item.get("thumb_media")
        play_length = video_item.get("play_length")
        return (
            media,
            thumb if isinstance(thumb, dict) and thumb else None,
            str(play_length) if isinstance(play_length, (str, int)) else "",
        )
    return None


async def _attach_media(
    inbound: InboundMessage,
    item_list: list[dict[str, Any]],
    media_store: MediaStore | None,
) -> InboundMessage:
    """Append a stored media path to the delivered text.

    A failed fetch leaves the placeholder untouched, so the agent never receives
    a path that does not exist. A video falls back to its thumbnail only when
    the full video cannot be stored, and the delivered text says which one it
    is, so a thumbnail is never mistaken for the video itself.

    Args:
        inbound (InboundMessage): The normalised message.
        item_list (list[dict[str, Any]]): The raw item list of that message.
        media_store (MediaStore | None): The store used to fetch the media.

    Returns:
        InboundMessage: The message, with a path when media was stored.
    """
    if media_store is None:
        return inbound

    file_entry = _file_of(item_list)
    if file_entry is not None:
        media, name, size = file_entry
        path = await media_store.fetch_file(media, name)
        if path is None:
            return inbound
        label = name or "file"
        declared = f" ({size} bytes)" if size else ""
        inbound.text = f"{inbound.text}\n[file] {label}{declared} -> {path}"
        return inbound

    media = _image_media_of(item_list)
    if media is not None:
        path = await media_store.fetch_image(media)
        if path is None:
            return inbound
        inbound.text = f"{inbound.text}\n[image saved at {path}]"
        return inbound

    voice_entry = _voice_of(item_list)
    if voice_entry is not None:
        media, _transcription, playtime = voice_entry
        path = await media_store.fetch_voice(media)
        if path is None:
            return inbound
        duration = f" ({playtime}s)" if playtime else ""
        inbound.text = f"{inbound.text}\n[voice saved at {path}{duration}]"
        return inbound

    video_entry = _video_of(item_list)
    if video_entry is not None:
        media, thumb, play_length = video_entry
        path = await media_store.fetch_video(media)
        if path is not None:
            duration = f" ({play_length}s)" if play_length else ""
            inbound.text = f"{inbound.text}\n[video saved at {path}{duration}]"
            return inbound
        if thumb is not None:
            thumb_path = await media_store.fetch_image(thumb)
            if thumb_path is not None:
                inbound.text = (
                    f"{inbound.text}\n[video unavailable; thumbnail saved at "
                    f"{thumb_path}]"
                )
        return inbound

    return inbound


def _to_inbound(
    raw: dict[str, Any],
    resolve: Callable[[str], str | None] | None = None,
) -> InboundMessage | None:
    """Convert one raw message into an inbound message, or None to skip it.

    Bot-echoed messages are skipped: only messages from a user are delivered.

    Args:
        raw (dict[str, Any]): One entry from the getupdates msgs list.
        resolve (Callable[[str], str | None] | None): Looks up a quoted message
            id in the local index, or None when no index is available.

    Returns:
        InboundMessage | None: The normalised message, or None when skipped.
    """
    if raw.get("message_type") != MessageType.USER:
        return None

    user_id = raw.get("from_user_id")
    context_token = raw.get("context_token")
    if not isinstance(user_id, str) or not user_id:
        return None
    if not isinstance(context_token, str) or not context_token:
        return None

    item_list = raw.get("item_list") or []
    create_time_ms = raw.get("create_time_ms") or 0

    return InboundMessage(
        user_id=user_id,
        text=_text_of(item_list, resolve),
        kind=_kind_of(item_list),
        timestamp_ms=int(create_time_ms),
        context_token=context_token,
    )


def chunk_text(text: str, size: int = MAX_TEXT_BYTES) -> list[str]:
    """Split text into protocol-sized chunks without breaking characters.

    The WeChat text limit is measured in UTF-8 bytes, not characters, so a
    chunk is grown character by character until the next character would push
    the encoded size over ``size`` bytes. A character is never split, which
    keeps multibyte text (for example Chinese) intact across chunk boundaries.

    Args:
        text (str): The full message text.
        size (int): Maximum UTF-8 bytes per chunk.

    Returns:
        list[str]: The chunks, in order.
    """
    if not text:
        return [text]
    if len(text.encode("utf-8")) <= size:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    for char in text:
        char_bytes = len(char.encode("utf-8"))
        if current and current_bytes + char_bytes > size:
            chunks.append("".join(current))
            current = []
            current_bytes = 0
        current.append(char)
        current_bytes += char_bytes
    if current:
        chunks.append("".join(current))
    return chunks


def _report_qr_status(status: str) -> None:
    """Print a human-readable line for a QR status transition.

    Args:
        status (str): One of scaned, confirmed, or expired.
    """
    messages = {
        "scaned": "QR code scanned. Confirm the login inside WeChat.",
        "confirmed": "Login confirmed.",
        "expired": "QR code expired. Requesting a new one...",
    }
    message = messages.get(status)
    if message:
        sys.stderr.write(f"[weixin-login] {message}\n")
        sys.stderr.flush()


def _credentials_from_status(status: dict[str, Any], base_url: str) -> auth.Credentials:
    """Build credentials from a confirmed QR status payload.

    Args:
        status (dict[str, Any]): The confirmed poll response.
        base_url (str): The API host used for the login.

    Returns:
        auth.Credentials: The bot token and identity.

    Raises:
        RuntimeError: When the API omits any required credential field.
    """
    token = status.get("bot_token")
    account_id = status.get("ilink_bot_id")
    user_id = status.get("ilink_user_id")
    if not isinstance(token, str) or not isinstance(account_id, str) or not isinstance(user_id, str):
        raise RuntimeError("QR login confirmed, but the API did not return bot credentials")

    resolved_base_url = status.get("baseurl") or base_url
    return auth.Credentials(
        token=token,
        base_url=resolved_base_url,
        account_id=account_id,
        user_id=user_id,
    )


def _save_credentials(credentials: auth.Credentials, token_path: str) -> None:
    """Write credentials in the SDK's JSON format with owner-only permissions.

    Args:
        credentials (auth.Credentials): The credentials to persist.
        token_path (str): Destination file path.
    """
    target = Path(token_path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {
        "token": credentials.token,
        "baseUrl": credentials.base_url,
        "accountId": credentials.account_id,
        "userId": credentials.user_id,
    }
    target.write_text(f"{json.dumps(payload, indent=2)}\n", encoding="utf-8")
    target.chmod(0o600)


_QUOTE_LOG_REDACTED_FIELDS = {"aes_key", "aeskey", "encrypt_query_param", "url"}


def _redact_quote_payload(value: Any) -> Any:
    """Copy a quote payload while hiding media transport secrets.

    Args:
        value (Any): One value inside a ``ref_msg`` payload.

    Returns:
        Any: A JSON-serialisable value with sensitive fields redacted.
    """
    if isinstance(value, dict):
        return {
            str(key): "[redacted]"
            if str(key).lower() in _QUOTE_LOG_REDACTED_FIELDS
            else _redact_quote_payload(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_quote_payload(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return repr(value)


def _quote_payloads(item_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return redacted whole items that carry a quote.

    The whole item is dumped, not only ``ref_msg``. A quote can arrive as a bare
    pointer with no content, and the only way to prove the body is absent from
    the wire message is to record every field the message actually carried.

    Args:
        item_list (list[dict[str, Any]]): The raw inbound item list.

    Returns:
        list[dict[str, Any]]: Redacted items safe for the bounded listener log.
    """
    payloads = []
    for item in item_list:
        ref_msg = item.get("ref_msg")
        if isinstance(ref_msg, dict) and ref_msg:
            payloads.append(_redact_quote_payload(item))
    return payloads


class WeixinAdapter:
    """Thin, testable wrapper over the weixin-bot-sdk protocol calls."""

    def __init__(
        self,
        token_path: str,
        base_url: str | None = None,
        media_store: MediaStore | None = None,
        log: Callable[[str], None] | None = None,
        message_index: MessageIndex | None = None,
        cdn_base_url: str = DEFAULT_CDN_BASE_URL,
        media_timeout_s: float = MEDIA_UPLOAD_TIMEOUT_S,
        voice_file_converter: Callable[[bytes], bytes] | None = None,
    ) -> None:
        """Store the credential path, protocol options, and diagnostic sink.

        Args:
            token_path (str): Where the bot token is stored.
            base_url (str | None): Override for the API host.
            media_store (MediaStore | None): Fetches inbound images, or None to
                keep the placeholder text.
            log (Callable[[str], None] | None): Bounded diagnostic log callback.
            message_index (MessageIndex | None): Resolves a quoted message id to
                the text this bridge already observed, or None to disable it.
            cdn_base_url (str): WeChat CDN base URL for encrypted uploads.
            media_timeout_s (float): Timeout for one upload stage.
            voice_file_converter (Callable | None): Converts source audio to
                MP3 for file fallback.
        """
        self._token_path = token_path
        self._base_url = base_url or auth.DEFAULT_BASE_URL
        self._media_store = media_store
        self._log = log
        self._message_index = message_index
        self._cdn_base_url = cdn_base_url
        self._media_timeout_s = media_timeout_s
        self._voice_file_converter = voice_file_converter or _convert_voice_to_mp3
        self._token = ""

    @property
    def base_url(self) -> str:
        """Return the API host currently in use.

        Returns:
            str: The base URL.
        """
        return self._base_url

    async def login(self, force: bool = False) -> auth.Credentials:
        """Log in by QR scan, or reuse a stored token.

        The SDK's own login only writes the URL to stderr, which forces the
        operator to move the link to another device. This loop renders the same
        URL as a scannable QR code in the terminal and keeps the URL as a
        fallback, then stores the credentials in the SDK's own JSON format so
        the rest of the listener is unaffected.

        Args:
            force (bool): Ignore a stored token and request a fresh QR code.

        Returns:
            auth.Credentials: The bot token and identity.
        """
        if not force:
            existing = await auth.load_credentials(self._token_path)
            if existing is not None:
                self._token = existing.token
                self._base_url = existing.base_url
                return existing

        while True:
            qr = await api.fetch_qr_code(self._base_url)
            print_qr(qr["qrcode_img_content"])

            last_status = ""
            while True:
                status = await api.poll_qr_status(self._base_url, qr["qrcode"])
                current = status.get("status", "")

                if current != last_status:
                    _report_qr_status(current)
                    last_status = current

                if current == "confirmed":
                    credentials = _credentials_from_status(status, self._base_url)
                    await asyncio.to_thread(
                        _save_credentials, credentials, self._token_path
                    )
                    self._token = credentials.token
                    self._base_url = credentials.base_url
                    return credentials

                if current == "expired":
                    break

                await asyncio.sleep(QR_POLL_INTERVAL_MS / 1000)

    async def clear_credentials(self) -> None:
        """Delete the stored token so the next login requires a QR scan."""
        await auth.clear_credentials(self._token_path)
        self._token = ""

    def _record_message(
        self,
        raw: dict[str, Any],
        item_list: list[dict[str, Any]],
    ) -> None:
        """Remember one observed message so a later quote can resolve it.

        A quote does not carry the envelope's ``message_id``. It carries the
        ``msg_id`` of the quoted item, which is a different identifier: the
        envelope id is a bare number while an item id may carry a ``v1:``
        prefix. Recording only the envelope id therefore never matches a quote,
        so every candidate id is recorded for the same body.

        Both user messages and the bot's own echoes are recorded. A quote of a
        bot-authored message carries only a ``msg_id``, so the echo is the only
        place that body is ever visible to this process.

        Args:
            raw (dict[str, Any]): One entry from the getupdates msgs list.
            item_list (list[dict[str, Any]]): That entry's raw item list.
        """
        if self._message_index is None:
            return
        text = _body_of(item_list)
        if not text:
            return
        kind = _kind_of(item_list)
        recorded = []
        for key in _message_ids(raw, item_list):
            try:
                self._message_index.record(key, text, kind)
            except Exception as error:
                # The index is a convenience for quote rendering, never a
                # delivery guarantee, so a failure here must not drop the
                # message.
                sys.stderr.write(
                    "[weixin-listener] message index write failed: "
                    f"{type(error).__name__}: {error}\n"
                )
                return
            recorded.append(key)
        if not recorded:
            return
        # A bot echo is the only place a bot-authored body is ever visible, so
        # recording one decides whether a quote of the bot's own reply can
        # resolve at all. It is logged because the alternative is an
        # unresolvable quote with no way to tell a protocol gap from a defect.
        if raw.get("message_type") == MessageType.BOT and self._log is not None:
            self._log(
                f"recorded bot echo ids={','.join(recorded)} "
                f"index_entries={self._index_size()}"
            )

    def _resolve_message(self, msg_id: str) -> str | None:
        """Return the recorded text of one message id, when known.

        Args:
            msg_id (str): The WeChat message id carried by a quote.

        Returns:
            str | None: The recorded text, or None when the id is unknown.
        """
        if self._message_index is None:
            return None
        try:
            return self._message_index.lookup(msg_id)
        except Exception:
            return None

    def _index_size(self) -> int:
        """Return how many messages the index currently remembers.

        Returns:
            int: The entry count, or 0 when no index is available.
        """
        if self._message_index is None:
            return 0
        try:
            return len(self._message_index.entries())
        except Exception:
            return 0

    def _log_skip(self, raw: dict[str, Any]) -> None:
        """Explain why one raw message was not turned into an inbound message.

        A bot echo is expected and stays silent. A user message that cannot be
        normalised is not expected: dropping it without a trace makes a lost
        message indistinguishable from one that never arrived, so the reason and
        the message id are recorded.

        Args:
            raw (dict[str, Any]): One entry from the getupdates msgs list.
        """
        if self._log is None:
            return
        if raw.get("message_type") != MessageType.USER:
            return
        user_id = raw.get("from_user_id")
        context_token = raw.get("context_token")
        if not isinstance(user_id, str) or not user_id:
            reason = "missing sender"
        elif not isinstance(context_token, str) or not context_token:
            reason = "missing context token"
        else:
            return
        self._log(
            f"skipped inbound message: {reason} "
            f"message_id={raw.get('message_id')!r}"
        )

    def _log_quote_payloads(
        self,
        item_list: list[dict[str, Any]],
        entries_before: int = 0,
    ) -> None:
        """Write redacted quote payloads without affecting message delivery.

        Args:
            item_list (list[dict[str, Any]]): The raw inbound item list.
            entries_before (int): Index size before this poll batch was recorded.
        """
        if self._log is None:
            return
        for payload in _quote_payloads(item_list):
            try:
                rendered = json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                self._log(f"inbound quote payload: {rendered}")
            except Exception as error:
                sys.stderr.write(
                    "[weixin-listener] quote payload log failed: "
                    f"{type(error).__name__}: {error}\n"
                )
        self._log_quote_resolution(item_list, entries_before)

    def _log_quote_resolution(
        self,
        item_list: list[dict[str, Any]],
        entries_before: int = 0,
    ) -> None:
        """Report whether each quoted message id could be resolved locally.

        A quote of a bot-authored message carries only a msg_id, so a failure to
        resolve it is the one fact needed to diagnose the next real report. The
        entry count is included because an empty index means the bridge has not
        observed any message yet, which is a different problem from an id that
        was never seen. The count is taken before this batch was recorded, so it
        describes what was already known rather than the batch itself.

        Args:
            item_list (list[dict[str, Any]]): The raw inbound item list.
            entries_before (int): Index size before this poll batch was recorded.
        """
        if self._log is None:
            return
        for item in item_list:
            ref_msg = item.get("ref_msg")
            if not isinstance(ref_msg, dict) or not ref_msg:
                continue
            quoted_item = ref_msg.get("message_item")
            if not isinstance(quoted_item, dict):
                continue
            msg_id = quoted_item.get("msg_id")
            if not isinstance(msg_id, str) or not msg_id:
                continue
            resolved = self._resolve_message(msg_id)
            state = "resolved" if resolved is not None else "unresolved"
            self._log(
                f"inbound quote resolution: msg_id={msg_id} {state} "
                f"index_entries={entries_before}"
            )

    async def poll(self, cursor: str) -> PollResult:
        """Run one long poll and normalise the result.

        Args:
            cursor (str): The get_updates_buf cursor from the previous poll.

        Returns:
            PollResult: The new cursor and any inbound messages.

        Raises:
            SessionExpired: When the server rejects the bot token.
        """
        try:
            payload = await asyncio.wait_for(
                api.get_updates(self._base_url, self._token, cursor),
                timeout=POLL_TIMEOUT_S,
            )
        except api.ApiError as error:
            if error.is_session_expired:
                raise SessionExpired(str(error)) from error
            raise

        new_cursor = payload.get("get_updates_buf") or cursor
        messages = []
        # The index size before this batch is what the resolution log must
        # report: it says whether the bridge already knew the quoted message,
        # which is a different question from what this batch happened to add.
        entries_before = self._index_size()
        for raw in payload.get("msgs") or []:
            item_list = raw.get("item_list") or []
            # Record every observed message before filtering, because a quote of
            # a bot-authored message can only be resolved from this record and
            # bot echoes are filtered out of delivery.
            self._record_message(raw, item_list)
            inbound = _to_inbound(raw, self._resolve_message)
            if inbound is None:
                self._log_skip(raw)
                continue
            self._log_quote_payloads(item_list, entries_before)
            messages.append(
                await _attach_media(inbound, item_list, self._media_store)
            )

        return PollResult(cursor=new_cursor, messages=messages)

    async def _send_official_message(
        self,
        message: dict[str, Any],
    ) -> list[str]:
        """Send one message and return any server-assigned message ids.

        The pinned community SDK still emits the obsolete 1.0.0 base info and
        omits the application headers required by the current service. Login
        and polling remain behind the SDK, while this outbound boundary mirrors
        the verified Tencent 2.4.10 request shape.

        The installed SDK does not define the successful response schema. The
        parsed response is therefore searched recursively for common message-id
        field spellings instead of assuming an unverified nesting shape.

        Args:
            message (dict[str, Any]): One complete iLink message object.

        Returns:
            list[str]: Server message ids found in the successful response.

        Raises:
            api.ApiError: When HTTP or iLink reports a failure.
        """
        url = f"{self._base_url.rstrip('/')}/ilink/bot/sendmessage"
        headers = api.build_headers(self._token)
        headers.update(
            {
                "iLink-App-Id": ILINK_APP_ID,
                "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
            }
        )
        payload = {
            "msg": message,
            "base_info": {
                "channel_version": ILINK_CHANNEL_VERSION,
                "bot_agent": f"OpenClaw/{ILINK_CHANNEL_VERSION}",
            },
        }
        timeout = aiohttp.ClientTimeout(total=15.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=payload) as response:
                raw = await response.text()
                try:
                    result = json.loads(raw) if raw else {}
                except json.JSONDecodeError as error:
                    raise api.ApiError(
                        "sendmessage returned invalid JSON",
                        status=response.status,
                        payload={"body": raw[:500]},
                    ) from error
        if not isinstance(result, dict):
            raise api.ApiError(
                "sendmessage returned a non-object response",
                status=response.status,
                payload=result,
            )
        code = result.get("errcode", result.get("ret"))
        if response.status < 200 or response.status >= 300 or result.get("ret", 0) != 0:
            raise api.ApiError(
                result.get("errmsg") or f"sendmessage failed with HTTP {response.status}",
                status=response.status,
                code=code if isinstance(code, int) else None,
                payload=result,
            )
        message_ids = _response_message_ids(result)
        if self._log is not None:
            fields = ",".join(sorted(str(key) for key in result)) or "[none]"
            ids = ",".join(message_ids) or "[none]"
            self._log(f"outbound send response fields={fields} message_ids={ids}")
        return message_ids

    def _protocol_headers(self) -> dict[str, str]:
        """Build the current authenticated iLink headers."""
        headers = api.build_headers(self._token)
        headers.update(
            {
                "iLink-App-Id": ILINK_APP_ID,
                "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
            }
        )
        return headers

    async def _request_upload_url(
        self,
        session: aiohttp.ClientSession,
        user_id: str,
        media_type: int,
        plaintext: bytes,
        ciphertext_size: int,
        file_key: str,
        aes_key: bytes,
    ) -> str:
        """Request one CDN upload URL from iLink."""
        url = f"{self._base_url.rstrip('/')}/ilink/bot/getuploadurl"
        payload = {
            "filekey": file_key,
            "media_type": media_type,
            "to_user_id": user_id,
            "rawsize": len(plaintext),
            "rawfilemd5": hashlib.md5(plaintext).hexdigest(),
            "filesize": ciphertext_size,
            "aeskey": aes_key.hex(),
            "no_need_thumb": True,
            "base_info": {
                "channel_version": ILINK_CHANNEL_VERSION,
                "bot_agent": f"OpenClaw/{ILINK_CHANNEL_VERSION}",
            },
        }
        async with session.post(
            url, headers=self._protocol_headers(), json=payload
        ) as response:
            raw = await response.text()
            try:
                result = json.loads(raw) if raw else {}
            except json.JSONDecodeError as error:
                raise api.ApiError(
                    "getuploadurl returned invalid JSON",
                    status=response.status,
                    payload={"body": raw[:500]},
                ) from error
        if not isinstance(result, dict):
            raise api.ApiError(
                "getuploadurl returned a non-object response",
                status=response.status,
                payload=result,
            )
        if response.status < 200 or response.status >= 300 or result.get("ret", 0) != 0:
            code = result.get("errcode", result.get("ret"))
            raise api.ApiError(
                result.get("errmsg") or f"getuploadurl failed with HTTP {response.status}",
                status=response.status,
                code=code if isinstance(code, int) else None,
                payload=result,
            )
        upload_url = result.get("upload_full_url")
        if isinstance(upload_url, str) and upload_url.strip():
            return upload_url.strip()
        upload_param = result.get("upload_param")
        if isinstance(upload_param, str) and upload_param:
            return (
                f"{self._cdn_base_url.rstrip('/')}/upload?"
                f"encrypted_query_param={quote(upload_param, safe='')}"
                f"&filekey={quote(file_key, safe='')}"
            )
        raise api.ApiError(
            "getuploadurl returned no upload URL",
            status=response.status,
            payload=result,
        )

    async def _upload_ciphertext(
        self,
        session: aiohttp.ClientSession,
        upload_url: str,
        ciphertext: bytes,
    ) -> str:
        """Upload encrypted bytes and return their CDN download reference."""
        last_error: Exception | None = None
        for attempt in range(1, MEDIA_UPLOAD_RETRIES + 1):
            try:
                async with session.post(
                    upload_url,
                    data=ciphertext,
                    headers={"Content-Type": "application/octet-stream"},
                ) as response:
                    if 400 <= response.status < 500:
                        detail = response.headers.get("x-error-message") or (
                            await response.text()
                        )
                        raise api.ApiError(
                            detail or f"CDN upload failed with HTTP {response.status}",
                            status=response.status,
                        )
                    if response.status != 200:
                        detail = response.headers.get("x-error-message") or (
                            await response.text()
                        )
                        raise aiohttp.ClientResponseError(
                            response.request_info,
                            response.history,
                            status=response.status,
                            message=detail or "CDN upload failed",
                            headers=response.headers,
                        )
                    reference = response.headers.get("x-encrypted-param")
                    if not reference:
                        raise RuntimeError(
                            "CDN upload response missing x-encrypted-param"
                        )
                    return reference
            except api.ApiError:
                raise
            except Exception as error:
                last_error = error
                if attempt == MEDIA_UPLOAD_RETRIES:
                    break
        raise RuntimeError(
            f"CDN upload failed after {MEDIA_UPLOAD_RETRIES} attempts: {last_error}"
        ) from last_error

    async def _upload_media(
        self,
        user_id: str,
        plaintext: bytes,
        media_type: int,
    ) -> UploadedMedia:
        """Encrypt and upload one bounded media object."""
        if not plaintext:
            raise ValueError("media file cannot be empty")
        aes_key = secrets.token_bytes(16)
        ciphertext = _encrypt_media(plaintext, aes_key)
        file_key = secrets.token_hex(16)
        timeout = aiohttp.ClientTimeout(total=self._media_timeout_s)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            upload_url = await self._request_upload_url(
                session,
                user_id,
                media_type,
                plaintext,
                len(ciphertext),
                file_key,
                aes_key,
            )
            reference = await self._upload_ciphertext(
                session, upload_url, ciphertext
            )
        media = {
            "encrypt_query_param": reference,
            "aes_key": base64.b64encode(aes_key.hex().encode("ascii")).decode(
                "ascii"
            ),
            "encrypt_type": 1,
        }
        return UploadedMedia(media, len(plaintext), len(ciphertext))

    def _media_message(
        self,
        user_id: str,
        context_token: str,
        item: dict[str, Any],
    ) -> dict[str, Any]:
        """Build one completed outbound media message."""
        return {
            "from_user_id": "",
            "to_user_id": user_id,
            "client_id": str(uuid4()),
            "message_type": MessageType.BOT,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [item],
        }

    async def _send_media_item(
        self,
        user_id: str,
        context_token: str,
        item: dict[str, Any],
    ) -> None:
        """Send one already-uploaded media item."""
        try:
            await self._send_official_message(
                self._media_message(user_id, context_token, item)
            )
        except api.ApiError as error:
            if error.is_session_expired:
                raise SessionExpired(str(error)) from error
            raise

    async def send_image(
        self, user_id: str, context_token: str, media_path: str
    ) -> None:
        """Upload and send one image file."""
        raw = await asyncio.to_thread(Path(media_path).read_bytes)
        uploaded = await self._upload_media(user_id, raw, MEDIA_TYPE_IMAGE)
        await self._send_media_item(
            user_id,
            context_token,
            {
                "type": MessageItemType.IMAGE,
                "image_item": {
                    "media": uploaded.media,
                    "mid_size": uploaded.cipher_size,
                },
            },
        )

    async def send_video(
        self, user_id: str, context_token: str, media_path: str
    ) -> None:
        """Upload and send one video file."""
        raw = await asyncio.to_thread(Path(media_path).read_bytes)
        uploaded = await self._upload_media(user_id, raw, MEDIA_TYPE_VIDEO)
        await self._send_media_item(
            user_id,
            context_token,
            {
                "type": MessageItemType.VIDEO,
                "video_item": {
                    "media": uploaded.media,
                    "video_size": uploaded.cipher_size,
                },
            },
        )

    async def _send_file_bytes(
        self,
        user_id: str,
        context_token: str,
        raw: bytes,
        file_name: str,
    ) -> None:
        """Upload bounded bytes and send them as one file attachment."""
        name = sanitize_file_name(file_name)
        if not name:
            raise ValueError("media file has no safe file name")
        uploaded = await self._upload_media(user_id, raw, MEDIA_TYPE_FILE)
        await self._send_media_item(
            user_id,
            context_token,
            {
                "type": MessageItemType.FILE,
                "file_item": {
                    "media": uploaded.media,
                    "file_name": name,
                    "len": str(uploaded.raw_size),
                },
            },
        )

    async def send_file(
        self, user_id: str, context_token: str, media_path: str
    ) -> None:
        """Upload and send one file attachment without changing its bytes."""
        path = Path(media_path)
        raw = await asyncio.to_thread(path.read_bytes)
        await self._send_file_bytes(user_id, context_token, raw, path.name)

    async def send_voice_as_file(
        self, user_id: str, context_token: str, media_path: str
    ) -> None:
        """Convert source audio to MP3 and send it as a file attachment."""
        path = Path(media_path)
        raw = await asyncio.to_thread(path.read_bytes)
        converted = await asyncio.to_thread(self._voice_file_converter, raw)
        await self._send_file_bytes(
            user_id, context_token, converted, f"{path.stem}.mp3"
        )


    async def send_text(self, user_id: str, context_token: str, text: str) -> None:
        """Send text to one conversation, split at the protocol limit.

        Args:
            user_id (str): The WeChat user id of the conversation.
            context_token (str): The reply token from an inbound message.
            text (str): The message text.

        Raises:
            SessionExpired: When the server rejects the bot token.
            ValueError: When the text is empty.
        """
        if not text:
            raise ValueError("message text cannot be empty")

        for chunk in chunk_text(text):
            message = {
                "from_user_id": "",
                "to_user_id": user_id,
                "client_id": str(uuid4()),
                "message_type": MessageType.BOT,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [
                    {
                        "type": MessageItemType.TEXT,
                        "text_item": {"text": chunk},
                    }
                ],
            }
            try:
                message_ids = await self._send_official_message(message)
            except api.ApiError as error:
                if error.is_session_expired:
                    raise SessionExpired(str(error)) from error
                raise
            if self._message_index is None:
                continue
            for message_id in message_ids:
                try:
                    self._message_index.record(message_id, chunk, "text")
                except Exception as error:
                    sys.stderr.write(
                        "[weixin-listener] outbound message index write failed: "
                        f"{type(error).__name__}: {error}\n"
                    )
                    break

    async def send_typing(self, user_id: str, context_token: str) -> None:
        """Show the typing indicator for one conversation.

        A missing typing ticket is not an error: the server simply does not
        offer the indicator for that conversation.

        Args:
            user_id (str): The WeChat user id of the conversation.
            context_token (str): The reply token from an inbound message.
        """
        try:
            config = await api.get_config(
                self._base_url,
                self._token,
                user_id,
                context_token,
            )
            ticket = config.get("typing_ticket")
            if isinstance(ticket, str) and ticket:
                await api.send_typing(self._base_url, self._token, user_id, ticket, 1)
        except Exception:
            return
