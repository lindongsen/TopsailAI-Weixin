'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for voice and video handoff.

The delivery seam carries text only, so an inbound voice message or video must
become a local file whose path is named in the delivered text. The agent picks a
MIME type from the file extension, so a payload the agent cannot read must be
converted before handoff or kept as a placeholder.

The fake CDN serves AES-128-ECB ciphertext, so a scenario proves the agent
received decrypted plaintext. A video scenario can serve a different payload for
the video and for its thumbnail, which is what makes the fallback path provable.
'''

import asyncio
import base64
import os

from pytest_bdd import given, parsers, scenarios, then, when

from harness import (
    HUMAN,
    PNG_BYTES,
    encrypt_media,
    media_descriptor,
    message_with_items,
)

scenarios("voice_and_video_handoff.feature")

MEDIA_KEY = b"0123456789abcdef"
VOICE_REFERENCE = "bdd-voice-ref"
VIDEO_REFERENCE = "bdd-video-ref"
THUMB_REFERENCE = "bdd-thumb-ref"

# A RIFF/WAVE header is enough for the store to name the file .wav, which is an
# extension the agent's multimodal tool accepts.
WAV_BYTES = b"RIFF\x24\x08\x00\x00WAVEfmt " + b"bdd-voice-body" * 8

# An ISO base media header is enough for the store to name the file .mp4.
MP4_BYTES = b"\x00\x00\x00\x20ftypisom" + b"bdd-video-body" * 8

# A real AMR-NB clip, because the conversion scenario runs the real ffmpeg and a
# fabricated header would not decode. AMR is a genuine WeChat voice encoding and
# is absent from the agent's accepted extensions, so it must be converted.
AMR_BYTES = base64.b64decode(
    "IyFBTVIKPCQCB1AQS+XIzAHq9wVFR8AADTQPYOO4AAADQRE4sbA8LXrmmAA3h2QQAypol9Th4L"
    "hRPu8Fc6eT+/zF6yxsoDwkBuJIADf5gQwDas0lzXjvUP+bMv5uQQ9m4EYIaYTgPC2A5ZAAZZ/"
    "BFAYq3nUR/sVcXmfnBcV4SFcynwbgriA8JAepcAAfn+GCAzrzkuQK7u6Gf+7nXKkoM8T5zc5DMD"
    "wtgOLwAGfboZAGatJ6UP7GEyDkfK8VHkGIWGgPdvcAPCQG5UAAH5/hgAH6n+mlwsSbcwm5KvPpe"
    "8vfhsd8ErA8LYHD8ABxn+GQBhrcAPZgzs5MvwKfdSIIwBJjOE20MDwkBuWQAB+fsAgDWuLFI+X"
    "HwzdKxSNDKARyVUr/DadgPC2BqUgAZduwgAY61bdo+fLTqF6AHMZvUNSXDT6ZjuA8JAbikAA32"
    "yFCAdpUlWgv/aI7lZTcHcASVEPTTVAa8DwtgOVIAGWfwbAEutXvg+DAmmwwBH02/Fccn0WJbB5"
    "wPCQHw/AAH5/hDgMa5HeDBv3Qp0gKzLsAARn4zzlROGA8LYDlkABxn9CABlrVSUIA1FsNpMnNN"
    "Lo4R4AMGQIl4DwkB6lIADXboRgBuh3TdJLmsYYkH9HBBrlZ9veaGF8wPCYcKSIKWZmYkdyryL7"
    "Ho1H/oUgBiDaGPDjopU5D8hA="
)


def _voice_item(media: dict, transcription: str = "", playtime: int = 3) -> dict:
    """Build one top-level voice item.

    Args:
        media (dict): The CDNMedia descriptor.
        transcription (str): WeChat's own transcription, when present.
        playtime (int): The clip length in seconds.

    Returns:
        dict: One raw voice item.
    """
    voice_item = {"media": media, "playtime": playtime}
    if transcription:
        voice_item["text"] = transcription
    return {"type": 3, "voice_item": voice_item}


def _video_item(media: dict, thumb: dict | None = None, play_length: int = 12) -> dict:
    """Build one top-level video item.

    Args:
        media (dict): The CDNMedia descriptor of the video.
        thumb (dict | None): The CDNMedia descriptor of the thumbnail.
        play_length (int): The clip length in seconds.

    Returns:
        dict: One raw video item.
    """
    video_item = {"media": media, "play_length": play_length}
    if thumb is not None:
        video_item["thumb_media"] = thumb
    return {"type": 5, "video_item": video_item}


def _serve(harness, reference: str, plaintext: bytes, status: int = 200) -> None:
    """Make the fake CDN serve one encrypted payload for one reference.

    Args:
        harness (Harness): The running harness.
        reference (str): The encrypted query parameter to answer for.
        plaintext (bytes): The media bytes the CDN encrypts.
        status (int): The HTTP status to answer with.
    """
    harness.fake.media_payloads[reference] = encrypt_media(plaintext, MEDIA_KEY)
    harness.fake.media_statuses[reference] = status


def _delivered(harness) -> str:
    """Return the text the mocked agent received.

    Args:
        harness (Harness): The running harness.

    Returns:
        str: The delivered text.
    """
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    return harness.agent.delivered[0]


def _path_after(harness, marker: str) -> str:
    """Return the path named after one marker in the delivered text.

    The path may be followed by a duration and the closing bracket, so both are
    stripped before the path is returned.

    Args:
        harness (Harness): The running harness.
        marker (str): The prefix that introduces the path.

    Returns:
        str: The absolute path the agent was told about.
    """
    delivered = _delivered(harness)
    assert marker in delivered, delivered
    rest = delivered.split(marker, 1)[1].split("]")[0].split(" (")[0]
    return rest.strip()


def _settle(harness) -> None:
    """Give the listener a few poll cycles to finish handling a message.

    Args:
        harness (Harness): The running harness.
    """
    harness.run(_sleep())


async def _sleep() -> None:
    """Wait long enough for one poll cycle to complete."""
    for _ in range(20):
        await asyncio.sleep(0.02)


@given("the bridge is running")
def bridge_running(harness):
    """Start the bridge and serve a readable voice and video payload."""
    harness.start()
    _serve(harness, VOICE_REFERENCE, WAV_BYTES)
    _serve(harness, VIDEO_REFERENCE, MP4_BYTES)
    _serve(harness, THUMB_REFERENCE, PNG_BYTES)


@given("the bridge is running with a video size cap of 8 bytes")
def bridge_running_with_small_video_cap(harness):
    """Start the bridge with a video cap smaller than any real video."""
    harness.start(video_max_bytes=8)
    _serve(harness, VOICE_REFERENCE, WAV_BYTES)
    _serve(harness, VIDEO_REFERENCE, MP4_BYTES)


@given("the video download will fail")
def video_download_fails(harness):
    """Make the fake CDN reject the video download only."""
    harness.fake.media_statuses[VIDEO_REFERENCE] = 500


@when("the operator sends a voice message")
def operator_sends_voice(harness):
    """Deliver one voice message without a transcription."""
    harness.send_raw(
        message_with_items(
            [_voice_item(media_descriptor(MEDIA_KEY, VOICE_REFERENCE))],
            user=HUMAN,
            message_id=301,
        )
    )


@when("the operator sends a voice message with a transcription")
def operator_sends_voice_with_transcription(harness):
    """Deliver one voice message carrying WeChat's transcription."""
    harness.send_raw(
        message_with_items(
            [
                _voice_item(
                    media_descriptor(MEDIA_KEY, VOICE_REFERENCE),
                    transcription="meet me at the station at six",
                )
            ],
            user=HUMAN,
            message_id=302,
        )
    )


@when("the operator sends a voice message without a transcription")
def operator_sends_voice_without_transcription(harness):
    """Deliver one voice message with no transcription at all."""
    harness.send_raw(
        message_with_items(
            [_voice_item(media_descriptor(MEDIA_KEY, VOICE_REFERENCE))],
            user=HUMAN,
            message_id=303,
        )
    )


@when("the operator sends an AMR voice message")
def operator_sends_amr_voice(harness):
    """Deliver one voice message in an encoding the agent cannot read.

    AMR is a real WeChat voice encoding and is absent from the agent's accepted
    extensions, so it must be converted before handoff. SILK is the other common
    encoding, but the installed ffmpeg has no SILK decoder, so a SILK payload
    would fail for a reason unrelated to the bridge's logic.
    """
    _serve(harness, VOICE_REFERENCE, AMR_BYTES)
    harness.send_raw(
        message_with_items(
            [_voice_item(media_descriptor(MEDIA_KEY, VOICE_REFERENCE))],
            user=HUMAN,
            message_id=304,
        )
    )


@when("the operator sends a video")
def operator_sends_video(harness):
    """Deliver one video without a thumbnail."""
    harness.send_raw(
        message_with_items(
            [_video_item(media_descriptor(MEDIA_KEY, VIDEO_REFERENCE))],
            user=HUMAN,
            message_id=305,
        )
    )


@when("the operator sends a video with a thumbnail")
def operator_sends_video_with_thumbnail(harness):
    """Deliver one video that also carries a thumbnail."""
    harness.send_raw(
        message_with_items(
            [
                _video_item(
                    media_descriptor(MEDIA_KEY, VIDEO_REFERENCE),
                    thumb=media_descriptor(MEDIA_KEY, THUMB_REFERENCE),
                )
            ],
            user=HUMAN,
            message_id=306,
        )
    )


@when("the operator sends a video without a thumbnail")
def operator_sends_video_without_thumbnail(harness):
    """Deliver one video whose download fails and which has no thumbnail."""
    harness.send_raw(
        message_with_items(
            [_video_item(media_descriptor(MEDIA_KEY, VIDEO_REFERENCE))],
            user=HUMAN,
            message_id=307,
        )
    )


@then("the agent receives the voice path")
def agent_receives_voice_path(harness):
    """Assert the delivered text names an existing voice file."""
    path = _path_after(harness, "[voice saved at ")
    assert os.path.isfile(path), path


@then("the stored voice is a supported audio file")
def stored_voice_is_supported(harness):
    """Assert the stored file carries an extension the agent can read."""
    path = _path_after(harness, "[voice saved at ")
    assert path.endswith((".wav", ".mp3", ".ogg", ".m4a", ".flac", ".aac", ".opus", ".wma")), path


@then("the stored voice holds the original bytes")
def stored_voice_holds_plaintext(harness):
    """Assert the stored file is the decrypted plaintext, not ciphertext."""
    path = _path_after(harness, "[voice saved at ")
    with open(path, "rb") as handle:
        assert handle.read() == WAV_BYTES


@then("the agent receives the transcription")
def agent_receives_transcription(harness):
    """Assert WeChat's transcription reached the agent as text."""
    delivered = _delivered(harness)
    assert "meet me at the station at six" in delivered, delivered


@then("the agent receives the voice placeholder")
def agent_receives_voice_placeholder(harness):
    """Assert the placeholder survived because no audio was handed over."""
    delivered = _delivered(harness)
    assert "[voice message]" in delivered, delivered


@then("the agent receives the video path")
def agent_receives_video_path(harness):
    """Assert the delivered text names an existing video file."""
    path = _path_after(harness, "[video saved at ")
    assert os.path.isfile(path), path


@then("the stored video is a supported video file")
def stored_video_is_supported(harness):
    """Assert the stored file carries an extension the agent can read."""
    path = _path_after(harness, "[video saved at ")
    assert path.endswith((".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv")), path


@then("the stored video holds the original bytes")
def stored_video_holds_plaintext(harness):
    """Assert the stored file is the decrypted plaintext, not ciphertext."""
    path = _path_after(harness, "[video saved at ")
    with open(path, "rb") as handle:
        assert handle.read() == MP4_BYTES


@then("the agent receives the thumbnail path")
def agent_receives_thumbnail_path(harness):
    """Assert the fallback handed over the thumbnail, not a video path."""
    path = _path_after(harness, "thumbnail saved at ")
    assert os.path.isfile(path), path
    assert path.endswith(".png"), path


@then("the delivered text says the video was unavailable")
def delivered_text_says_video_unavailable(harness):
    """Assert a thumbnail is never mistaken for the video itself."""
    delivered = _delivered(harness)
    assert "[video unavailable; thumbnail saved at " in delivered, delivered
    assert "[video saved at " not in delivered, delivered


@then("the agent receives the video placeholder")
def agent_receives_video_placeholder(harness):
    """Assert the placeholder survived because no video was handed over."""
    delivered = _delivered(harness)
    assert "[video message]" in delivered, delivered
    assert "[video saved at " not in delivered, delivered


@then("the log records that the video handoff failed")
def log_records_video_failure(harness):
    """Assert the failure reason is recorded, so the cause is diagnosable."""
    harness.wait_until(
        lambda: "video handoff failed" in harness.log_text(),
        "the video handoff failure log line",
    )
    assert "keeping placeholder" in harness.log_text()
