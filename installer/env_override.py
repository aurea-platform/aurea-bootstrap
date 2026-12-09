from __future__ import annotations

import os
from pathlib import Path
from collections.abc import Mapping

from .env_file import parse_env_file


def shell_env_overrides(env_path: Path, environ: Mapping[str, str] | None = None) -> list[str]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    process_env = os.environ if environ is None else environ
    return sorted(name for name, value in env_values.items() if name in process_env and process_env[name] != value)


def shell_env_override_warning_lines(names: list[str]) -> list[str]:
    if not names:
        return []

    return [
        "Current shell contains variables that differ from .env.",
        "Docker Compose gives shell variables precedence over .env.",
        "Affected variables:",
        *[f"  {name}" for name in names],
        "Start a clean shell or unset these variables.",
    ]
