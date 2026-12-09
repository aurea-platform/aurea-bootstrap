from __future__ import annotations

import os
import re
from pathlib import Path

from .env_file import parse_env_file


DOCKER_GID = "DOCKER_GID"
DOCKER_SOCK = Path("/var/run/docker.sock")


def detect_docker_gid(sock_path: Path = DOCKER_SOCK) -> str | None:
    try:
        return str(sock_path.stat().st_gid)
    except OSError:
        pass

    try:
        import grp

        return str(grp.getgrnam("docker").gr_gid)
    except (ImportError, KeyError, OSError):
        return None


def ensure_docker_gid_in_env(env_path: Path) -> str | None:
    if not env_path.exists():
        return None

    env_values = parse_env_file(env_path)
    if env_values.get(DOCKER_GID):
        return None

    docker_gid = detect_docker_gid()
    if docker_gid is None:
        return None

    if DOCKER_GID in env_values:
        update_env_value(env_path, DOCKER_GID, docker_gid)
    else:
        append_env_value(env_path, "Host Docker integration", DOCKER_GID, docker_gid)
    return docker_gid


def append_env_value(env_path: Path, section: str, name: str, value: str) -> None:
    text = env_path.read_text(encoding="utf-8")
    prefix = "" if not text or text.endswith("\n") else "\n"
    separator = "" if not text.strip() else "\n"
    env_path.write_text(f"{text}{prefix}{separator}# {section}\n{name}={value}\n", encoding="utf-8")
    _chmod_private(env_path)


def update_env_value(env_path: Path, name: str, value: str) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated: list[str] = []
    replaced = False
    for raw_line in lines:
        stripped = raw_line.strip()
        candidate = stripped[len("export ") :].lstrip() if stripped.startswith("export ") else stripped
        if not replaced and candidate.startswith(f"{name}="):
            updated.append(f"{name}={value}")
            replaced = True
        else:
            updated.append(raw_line)
    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    _chmod_private(env_path)


def remove_env_value(env_path: Path, name: str) -> int:
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}\s*=")
    text = env_path.read_text(encoding="utf-8")
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    lines = text[len(bom) :].splitlines(keepends=True)
    kept = [line for line in lines if not pattern.match(line)]
    removed = len(lines) - len(kept)
    if removed:
        env_path.write_text(bom + "".join(kept), encoding="utf-8")
        _chmod_private(env_path)
    return removed


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
