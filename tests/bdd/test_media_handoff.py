'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-26
Purpose: Step definitions for media handoff.

The fake CDN serves AES-128-ECB ciphertext, so a scenario can prove the agent
received the decrypted plaintext rather than the bytes that travelled over the
wire. A failed fetch must leave the placeholder, because a path that does not
exist would make the agent claim it read an image it never saw.
'''

import asyncio
import base64
import os
import time

from pytest_bdd import given, parsers, scenarios, then, when

from harness import (
    HUMAN,
    PNG_BYTES,
    encrypt_media,
    media_descriptor,
    message_with_items,
)

scenarios("media_handoff.feature")

MEDIA_KEY = b"0123456789abcdef"
MEDIA_REFERENCE = "bdd-media-ref"
EXPIRED_NAME = "inbound-expired.png"


def _image_item(media: dict, item_key: str = "") -> dict:
    """Build one top-level image item.

    Args:
        media (dict): The CDNMedia descriptor.
        item_key (str): The item-level aeskey, when the payload uses that form.

    Returns:
        dict: One raw image item.
    """
    image_item = {"media": media}
    if item_key:
        image_item["aeskey"] = item_key
    return {"type": 2, "image_item": image_item}


def _file_item(media: dict, name: str) -> dict:
    """Build one top-level file item.

    Args:
        media (dict): The CDNMedia descriptor.
        name (str): The remote file name.

    Returns:
        dict: One raw file item.
    """
    return {
        "type": 4,
        "file_item": {"media": media, "file_name": name, "len": len(PNG_BYTES)},
    }


def _serve_encrypted(harness) -> None:
    """Make the fake CDN serve the encrypted form of the test image.

    Args:
        harness (Harness): The running harness.
    """
    harness.fake.media_payload = encrypt_media(PNG_BYTES, MEDIA_KEY)
    harness.fake.media_status = 200


def _delivered_path(harness, marker: str) -> str:
    """Return the path named in the delivered text.

    Args:
        harness (Harness): The running harness.
        marker (str): The prefix that introduces the path.

    Returns:
        str: The absolute path the agent was told about.
    """
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    delivered = harness.agent.delivered[0]
    assert marker in delivered, delivered
    return delivered.split(marker, 1)[1].strip().rstrip("]").strip()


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
    """Start the bridge and serve the encrypted test image."""
    harness.start()
    _serve_encrypted(harness)


@given("the bridge is running with a media retention of 1 second")
def bridge_running_short_retention(harness):
    """Start the bridge with a one-second media retention."""
    harness.start(media_max_age_s=1.0)
    _serve_encrypted(harness)


@given("the media download will fail")
def media_download_fails(harness):
    """Make the fake CDN reject the download."""
    harness.fake.media_status = 500


@given("an expired media file exists")
def expired_media_exists(harness):
    """Write one media file whose age exceeds the retention."""
    directory = harness.tmp / "media"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / EXPIRED_NAME
    target.write_bytes(b"stale")
    old = time.time() - 3600
    os.utime(target, (old, old))


@when("the operator sends an image")
def operator_sends_image(harness):
    """Deliver one image whose media descriptor carries the key."""
    harness.send_raw(
        message_with_items(
            [_image_item(media_descriptor(MEDIA_KEY, MEDIA_REFERENCE))],
            user=HUMAN,
            message_id=201,
        )
    )


@when("the operator sends an image whose key is only at the item level")
def operator_sends_item_level_key(harness):
    """Deliver one image whose descriptor omits the key."""
    harness.send_raw(
        message_with_items(
            [
                _image_item(
                    {"encrypt_query_param": MEDIA_REFERENCE},
                    item_key=base64.b64encode(MEDIA_KEY).decode("ascii"),
                )
            ],
            user=HUMAN,
            message_id=202,
        )
    )


@when(parsers.parse('the operator sends a file named "{name}"'))
def operator_sends_file(harness, name):
    """Deliver one file whose remote name is attacker-controlled."""
    harness.send_raw(
        message_with_items(
            [_file_item(media_descriptor(MEDIA_KEY, MEDIA_REFERENCE), name)],
            user=HUMAN,
            message_id=203,
        )
    )


@then("the agent receives the image path")
def agent_receives_image_path(harness):
    """Assert the delivered text names an existing image file."""
    path = _delivered_path(harness, "[image saved at ")
    assert os.path.isfile(path), path


@then("the stored image is a png")
def stored_image_is_png(harness):
    """Assert the file was named from its magic bytes."""
    path = _delivered_path(harness, "[image saved at ")
    assert path.endswith(".png"), path


@then("the stored image holds the original bytes")
def stored_image_holds_plaintext(harness):
    """Assert the stored file is the decrypted plaintext, not ciphertext."""
    path = _delivered_path(harness, "[image saved at ")
    with open(path, "rb") as handle:
        assert handle.read() == PNG_BYTES


@then("the agent receives no image path")
def agent_receives_no_image_path(harness):
    """Assert the placeholder survived because the fetch failed."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    assert "[image saved at" not in harness.agent.delivered[0]


@then("the log records that the image handoff failed")
def log_records_handoff_failure(harness):
    """Assert the failure reason is recorded."""
    harness.wait_until(
        lambda: "image handoff failed" in harness.log_text(),
        "the handoff failure log line",
    )
    assert "keeping placeholder" in harness.log_text()


@then("the agent receives the file path")
def agent_receives_file_path(harness):
    """Assert the delivered text names an existing file."""
    path = _delivered_path(harness, "-> ")
    assert os.path.isfile(path), path


@then("the stored file name carries no path separator")
def stored_name_is_safe(harness):
    """Assert the remote name cannot contribute a directory separator."""
    path = _delivered_path(harness, "-> ")
    name = os.path.basename(path)
    assert "/" not in name and "\\" not in name
    assert ".." not in name
    assert os.path.dirname(path) == str((harness.tmp / "media").resolve())


@then("the expired media file is deleted")
def expired_media_deleted(harness):
    """Assert the stale file was removed by the prune."""
    harness.wait_until(
        lambda: harness.agent.delivered, "the agent to receive the message"
    )
    _settle(harness)
    assert not (harness.tmp / "media" / EXPIRED_NAME).exists()


@then("the log records the deletion")
def log_records_deletion(harness):
    """Assert the deletion is logged, so cleanup is observable."""
    harness.wait_until(
        lambda: f"deleted expired inbound media: {EXPIRED_NAME}" in harness.log_text(),
        "the media deletion log line",
    )
