"""Shared validation for external source links in reports and templates."""
from urllib.parse import urlsplit


def is_web_url(value: object) -> bool:
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        parts = urlsplit(value)
        return (
            parts.scheme in {"https", "http"}
            and bool(parts.hostname)
            and parts.username is None
            and "\\" not in parts.netloc
            and parts.port != 0
        )
    except ValueError:
        return False
