"""Strict URL-safe link encoding shared by enrollment and gateway authentication."""
import re

def _encode_link(raw):
    import base64
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_link(value, size):
    import base64
    if (not isinstance(value, str) or len(value) != (size * 8 + 5) // 6
            or not re.fullmatch(r"[A-Za-z0-9_-]+", value)):
        raise ValueError("invalid authentication input")
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(raw) != size or _encode_link(raw) != value:
        raise ValueError("invalid authentication input")
    return raw
