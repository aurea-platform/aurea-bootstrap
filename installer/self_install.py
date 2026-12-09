from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .process import REPO_ROOT


DEFAULT_LINK = Path("/usr/local/bin/aurea")
PATH_INSTALL_DIRS = [
    Path("/usr/local/bin"),
    Path("/usr/bin"),
    Path("/bin"),
    Path("/usr/local/sbin"),
    Path("/usr/sbin"),
    Path("/sbin"),
]


def install_cli(link_path: Path | None = None) -> int:
    link_path = link_path or select_install_link_path()
    target = (REPO_ROOT / "aurea").resolve()
    if not target.exists():
        print(f"Error: CLI wrapper not found: {target}")
        return 1

    state = link_state(link_path, target)
    if state == "same":
        print(f"aurea is already installed: {link_path} -> {target}")
        return _verify_installed_command(target, link_path)
    if state in {"other-symlink", "file"}:
        print(f"Error: {link_path} already exists and does not point to this checkout.")
        print("Remove it manually if you want to replace it.")
        return 1

    if _try_symlink(target, link_path):
        print(f"Installed aurea: {link_path} -> {target}")
        return _verify_installed_command(target, link_path)

    if shutil.which("sudo"):
        print(f"Creating {link_path} requires elevated permissions; trying sudo.")
        result = subprocess.run(["sudo", "ln", "-s", str(target), str(link_path)])
        if result.returncode != 0:
            return result.returncode
        return _verify_installed_command(target, link_path)

    print(f"Error: cannot create {link_path}.")
    print("Run manually:")
    print(f"  sudo ln -s {target} {link_path}")
    return 1


def uninstall_cli(link_path: Path | None = None) -> int:
    link_path = link_path or select_install_link_path()
    target = (REPO_ROOT / "aurea").resolve()
    state = link_state(link_path, target)

    if state == "missing":
        print(f"aurea is not installed at {link_path}.")
        return 0
    if state != "same":
        print(f"Error: {link_path} does not point to this checkout. Not removing it.")
        return 1

    try:
        link_path.unlink()
        print(f"Removed {link_path}.")
        return 0
    except PermissionError:
        if shutil.which("sudo"):
            print(f"Removing {link_path} requires elevated permissions; trying sudo.")
            result = subprocess.run(["sudo", "rm", str(link_path)])
            return result.returncode
        print(f"Error: cannot remove {link_path}.")
        print(f"Run manually: sudo rm {link_path}")
        return 1


def link_state(link_path: Path, target: Path) -> str:
    if not link_path.exists() and not link_path.is_symlink():
        return "missing"
    if not link_path.is_symlink():
        return "file"
    try:
        current = link_path.resolve(strict=True)
    except FileNotFoundError:
        return "other-symlink"
    if same_file(current, target):
        return "same"
    return "other-symlink"


def same_file(left: Path, right: Path) -> bool:
    try:
        return left.resolve(strict=True) == right.resolve(strict=True)
    except FileNotFoundError:
        return False


def select_install_link_path(path_env: str | None = None) -> Path:
    """Return an installation path that should make `aurea` callable from PATH."""
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    path_dirs = _path_dirs(path_env)
    if _path_contains(DEFAULT_LINK.parent, path_dirs):
        return DEFAULT_LINK
    for directory in PATH_INSTALL_DIRS:
        if _path_contains(directory, path_dirs):
            return directory / "aurea"
    return DEFAULT_LINK


def aurea_command_path(path_env: str | None = None) -> Path | None:
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    resolved = shutil.which("aurea", path=path_env)
    return Path(resolved) if resolved else None


def command_resolves_to_target(target: Path, path_env: str | None = None) -> tuple[Path | None, bool]:
    command_path = aurea_command_path(path_env)
    if command_path is None:
        return None, False
    return command_path, same_file(command_path, target)


def path_contains_directory(directory: Path, path_env: str | None = None) -> bool:
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    return _path_contains(directory, _path_dirs(path_env))


def _verify_installed_command(target: Path, link_path: Path) -> int:
    command_path, matches = command_resolves_to_target(target)
    if matches:
        print(f"aurea command is available: {command_path}")
        return 0

    print("Warning: `aurea` is not available as this checkout from the current PATH.")
    if command_path is None:
        print("Command `aurea` was not found in PATH.")
    else:
        print(f"Command `aurea` resolves to another file: {command_path}")
    print("Suggested fix:")
    if not path_contains_directory(link_path.parent):
        print(f'  export PATH="{link_path.parent}:$PATH"')
        print("or create the link in a directory that is already in PATH:")
        fallback_link = select_install_link_path()
        if fallback_link != link_path:
            print(f"  sudo ln -sfn {target} {fallback_link}")
    else:
        print(f"  sudo ln -sfn {target} {link_path}")
    return 1


def _path_dirs(path_env: str) -> list[Path]:
    return [Path(part) for part in path_env.split(os.pathsep) if part]


def _path_contains(directory: Path, path_dirs: list[Path]) -> bool:
    normalized = _normalize_path(directory)
    return any(_normalize_path(path_dir) == normalized for path_dir in path_dirs)


def _normalize_path(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _try_symlink(target: Path, link_path: Path) -> bool:
    try:
        link_path.symlink_to(target)
        return True
    except (FileExistsError, PermissionError, OSError):
        return False
