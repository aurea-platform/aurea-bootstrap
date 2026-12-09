from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from .secrets import ENGINE_GRANTS_MASTER_KEY, is_valid_aes256_key_base64


# Compose maps ONE deployment secret to engine and process-engine service-local names.
# These are separate configuration layers, not runtime aliases.
ENGINE_GRANTS_CONTAINER_MASTER_KEY = "CREDENTIALS_GRANTS_MASTER_KEY_BASE64"
ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID = "CREDENTIALS_GRANTS_MASTER_KEY_ID"
ENGINE_GRANTS_CONTAINER_ENGINE_CLIENT_ID = "CREDENTIALS_GRANTS_ENGINE_CLIENT_ID"
ENGINE_GRANTS_MASTER_KEY_ID = f"AUREA_ENGINE_{ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID}"
ENGINE_GRANTS_OPTIONAL_ENV = (
    ENGINE_GRANTS_MASTER_KEY_ID,
    "AUREA_ENGINE_CREDENTIALS_GRANTS_CONNECT_TIMEOUT_MS",
    "AUREA_ENGINE_CREDENTIALS_GRANTS_RESPONSE_TIMEOUT_MS",
    "AUREA_ENGINE_CREDENTIALS_GRANTS_MAX_RESPONSE_BYTES",
)


class EngineCredentialsKeyError(ValueError):
    """Safe to display: messages contain variable names, never secret values."""


def is_valid_dashboard_origin(value: str) -> bool:
    try:
        value.encode("ascii")
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            # Match URI.getHost's ASCII DNS host contract, not urlsplit's more
            # permissive netloc (which also accepts underscores and escapes).
            label = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
            if not re.fullmatch(label + r"(?:\." + label + r")*\.?", host):
                return False
            hostname = host.rstrip(".")
            if "." in hostname and not hostname.rsplit(".", 1)[1][0].isalpha():
                return False
        return (value.startswith(("http://", "https://")) and bool(host)
                and parsed.username is None and parsed.password is None and not parsed.path
                and "?" not in value and "#" not in value
                and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                and (parsed.port is None or 1 <= parsed.port <= 65535))
    except (ValueError, UnicodeEncodeError):
        return False


def engine_grants_master_key(values: dict[str, str], *, variable: str = ENGINE_GRANTS_MASTER_KEY) -> str:
    value = values.get(variable, "")
    if value and not is_valid_aes256_key_base64(value):
        raise EngineCredentialsKeyError(f"{variable} must be a Base64-encoded 32-byte AES key.")
    return value

