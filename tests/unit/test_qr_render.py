'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Verify the login QR renderer draws a scannable code and always keeps
the URL as a fallback.
'''

import io

import qr_render

LOGIN_URL = "https://liteapp.weixin.qq.com/q/7GiQu1?qrcode=abc123&bot_type=3"


def test_render_returns_block_characters():
    """A non-empty payload must produce a multi-line block drawing."""
    rendered = qr_render.render_qr_ascii(LOGIN_URL)

    assert rendered
    assert len(rendered.splitlines()) > 5
    assert "\u2588" in rendered or "\u2584" in rendered or "\u2580" in rendered


def test_render_is_empty_for_empty_payload():
    """An empty payload must not attempt to draw anything."""
    assert qr_render.render_qr_ascii("") == ""


def test_render_survives_a_broken_payload():
    """Rendering must never raise, so login cannot be blocked by a QR failure."""
    assert isinstance(qr_render.render_qr_ascii("\x00\x01\x02"), str)


def test_print_qr_writes_code_and_url():
    """The URL must always be printed, even when the code is drawn."""
    stream = io.StringIO()

    drawn = qr_render.print_qr(LOGIN_URL, stream=stream)
    output = stream.getvalue()

    assert drawn is True
    assert LOGIN_URL in output
    assert output.index(LOGIN_URL) > 0


def test_print_qr_falls_back_to_url_only(monkeypatch):
    """When rendering is unavailable the URL must still be printed."""
    monkeypatch.setattr(qr_render, "render_qr_ascii", lambda text: "")
    stream = io.StringIO()

    drawn = qr_render.print_qr(LOGIN_URL, stream=stream)

    assert drawn is False
    assert stream.getvalue().strip() == LOGIN_URL
