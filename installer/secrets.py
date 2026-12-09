from __future__ import annotations

import base64
import os
import secrets
import uuid

APPLICATION_KEYS = ("ADMIN_ENCRYPTION_KEY", "DASHBOARDS_CREDENTIALS_ENCRYPTION_KEY", "MODELER_ENCRYPTION_KEY")
ENGINE_GRANTS_MASTER_KEY = "AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_BASE64"
ENCRYPTION_KEYS = (*APPLICATION_KEYS, ENGINE_GRANTS_MASTER_KEY)
ENCRYPTION_KEY_RECOVERY_HINT = "Restore the original key from a protected database/configuration backup. Do not generate a replacement."


def encryption_key_init_hint(name: str) -> str:
    return (
        "If the key was used before or its history is uncertain, restore it from a protected backup.\n"
        "Only for confirmed first use of a missing key, generate and save it with:\n"
        f'  aurea env set {name} "$(openssl rand -base64 32)"'
    )


class EncryptionKeyError(ValueError):
    """A safe, non-secret configuration error."""


def generate_secret(length: int = 32) -> str:
    return secrets.token_urlsafe(length)


def generate_aes256_key_base64() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def is_valid_aes256_key_base64(value: str) -> bool:
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        return False
    return len(decoded) == 32


def encryption_key_value(values: dict[str, str], name: str) -> str:
    value = values.get(name, "")
    if value and not is_valid_aes256_key_base64(value):
        raise EncryptionKeyError(f"{name} must be a Base64-encoded 32-byte AES key.")
    return value


def generate_uuid() -> str:
    return str(uuid.uuid4())
