from __future__ import annotations


TRUE_VALUES = {"1", "true", "yes", "y", "on"}
FALSE_VALUES = {"0", "false", "no", "n", "off"}


def parse_env_bool(value: str | None, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean value: {value}")


def is_env_bool(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized in TRUE_VALUES or normalized in FALSE_VALUES


def render_env_bool(value: bool) -> str:
    return "true" if value else "false"
