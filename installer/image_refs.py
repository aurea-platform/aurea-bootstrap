"""Registry hosts derived from actual container image references."""
from __future__ import annotations

import re


def image_registry(image: str) -> str | None:
    image = image.strip()
    if not image or any(char.isspace() for char in image) or "://" in image or image.startswith("/"):
        return None
    first, separator, _ = image.partition("/")
    if not separator or not ("." in first or ":" in first or first == "localhost"):
        return "docker.io"
    # Accept ordinary registry DNS names, IPv4, bracketed IPv6 and optional port.
    if not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9.-]*|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?", first):
        return None
    return first.lower()
