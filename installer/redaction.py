from __future__ import annotations

import re
from collections.abc import Iterable


REDACTED = "<redacted>"
MIN_GLOBAL_SECRET_LENGTH = 8

_VALUE = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s\r\n]*'
_KEY_VALUE = re.compile(r"(?m)(?P<prefix>(?<![\w.-])(?P<key>[\w.-]+)\s*=\s*)(?P<value>[^\r\n]*)")
_YAML_VALUE = re.compile(r"(?m)^(?P<prefix>\s*(?P<key>[\w.-]+)\s*:\s*)(?P<value>[^\r\n]*)")
_JSON_VALUE = re.compile(r'(?P<prefix>"(?P<key>[\w.-]+)"\s*:\s*)"(?:\\.|[^"\\])*"')
_CLI_EQUALS = re.compile(rf"(?P<prefix>--(?P<key>[\w-]+)=)(?P<value>{_VALUE})")
_CLI_SPACE = re.compile(rf"(?P<prefix>--(?P<key>[\w-]+)\s+)(?P<value>(?!-){_VALUE})")
_URL_PASSWORD = re.compile(r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^\s/@:]+:)[^\s/@]*(?=@)")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact credential values without treating short secrets as global substrings."""
    if not text:
        return text

    redacted = _KEY_VALUE.sub(_redact_key_value, text)
    redacted = _YAML_VALUE.sub(_redact_key_value, redacted)
    redacted = _JSON_VALUE.sub(_redact_json_value, redacted)
    redacted = _CLI_EQUALS.sub(_redact_key_value, redacted)
    redacted = _CLI_SPACE.sub(_redact_key_value, redacted)
    redacted = _URL_PASSWORD.sub(lambda match: f"{match.group('prefix')}{REDACTED}", redacted)
    for secret in sorted({secret for secret in secrets if len(secret) >= MIN_GLOBAL_SECRET_LENGTH}, key=len, reverse=True):
        redacted = redacted.replace(secret, REDACTED)
    return redacted


def secret_values(env_values: dict[str, str]) -> list[str]:
    return [value for key, value in env_values.items() if value and is_secret_key(key)]


def is_secret_key(key: str) -> bool:
    parts = re.split(r"[_.-]+", key.lower())
    if parts in (["encryption", "salt"], ["encryption", "iv"]):
        return True
    return bool(parts) and (parts[-1] in {"password", "secret", "token"} or parts[-2:] in (["private", "key"], ["encryption", "key"])
                            or parts[-3:] == ["master", "key", "base64"]
                            or parts[-1] == "masterkeybase64")


def _redact_key_value(match: re.Match[str]) -> str:
    return f"{match.group('prefix')}{REDACTED}" if is_secret_key(match.group("key")) else match.group(0)


def _redact_json_value(match: re.Match[str]) -> str:
    return f'{match.group("prefix")}"{REDACTED}"' if is_secret_key(match.group("key")) else match.group(0)
