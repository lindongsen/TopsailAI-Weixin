'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Render a login URL as a scannable QR code in a plain terminal.

The weixin-bot-sdk only writes the login URL to stderr, which forces the
operator to copy it into a browser or another device. This module turns the
same URL into a block-character QR code that a phone can scan straight off the
terminal, and always keeps the URL as a fallback for terminals that cannot
render block characters or that wrap the output.
'''

import io
import sys

# A QR code needs a quiet zone to be scannable. One module of border is enough
# for a phone camera and keeps the block small enough for an 80-column terminal.
QR_BORDER_MODULES = 1


def render_qr_ascii(text: str) -> str:
    """Render text as a block-character QR code.

    Args:
        text (str): The payload to encode, normally the login URL.

    Returns:
        str: The QR code as printable text, or an empty string when the payload
            is empty or rendering is unavailable.
    """
    if not text:
        return ""

    try:
        import qrcode
    except ImportError:
        return ""

    try:
        code = qrcode.QRCode(border=QR_BORDER_MODULES)
        code.add_data(text)
        code.make(fit=True)
        buffer = io.StringIO()
        code.print_ascii(out=buffer, tty=False)
        return buffer.getvalue()
    except Exception:
        # A QR that cannot be drawn must never stop the login flow; the caller
        # still prints the URL.
        return ""


def print_qr(text: str, stream=None) -> bool:
    """Print a QR code followed by its URL.

    Args:
        text (str): The payload to encode, normally the login URL.
        stream: Destination stream, defaults to stdout.

    Returns:
        bool: True when a QR code was drawn, False when only the URL was shown.
    """
    target = stream if stream is not None else sys.stdout
    rendered = render_qr_ascii(text)

    if rendered:
        target.write(rendered)
        target.write("\n")
        target.flush()

    target.write(f"{text}\n")
    target.flush()
    return bool(rendered)
