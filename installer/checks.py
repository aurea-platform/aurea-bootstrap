from __future__ import annotations

import subprocess
import importlib.util
import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .process import REPO_ROOT, run_command


@dataclass
class CheckResult:
    status: str
    title: str
    details: list[str] = field(default_factory=list)
    inline_detail: str = ""
    # Only explicit PostgreSQL identifiers bypass value-based secret redaction.
    # Never put credentials, connection URLs or raw subprocess output here.
    public_identifiers: dict[str, str] = field(default_factory=dict)
    # Presentation hints for INFO results; never suppress OK, WARN or FAIL.
    verbose_only: bool = False
    first_install_deferred: bool = False

    def __post_init__(self) -> None:
        if self.public_identifiers.keys() - {"database", "user", "role"}:
            raise ValueError("Only database, user and role are public diagnostic identifiers")

    @property
    def failed(self) -> bool:
        return self.status == "FAIL"


def ok(title: str, details: list[str] | None = None, inline_detail: str = "", *, public_identifiers: dict[str, str] | None = None) -> CheckResult:
    return CheckResult("OK", title, details or [], inline_detail, public_identifiers or {})


def warn(title: str, details: list[str] | None = None, inline_detail: str = "") -> CheckResult:
    return CheckResult("WARN", title, details or [], inline_detail)


def info(title: str, details: list[str] | None = None, inline_detail: str = "", *,
         verbose_only: bool = False, first_install_deferred: bool = False) -> CheckResult:
    return CheckResult("INFO", title, details or [], inline_detail,
                       verbose_only=verbose_only, first_install_deferred=first_install_deferred)


def fail(title: str, details: list[str] | None = None, inline_detail: str = "", *, public_identifiers: dict[str, str] | None = None) -> CheckResult:
    return CheckResult("FAIL", title, details or [], inline_detail, public_identifiers or {})


def check_python() -> CheckResult:
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info.major == 3:
        return ok("Python 3 available", inline_detail=version)
    return fail("Python 3 is required", [f"Current version: {version}"])


def check_executable(name: str, label: str) -> CheckResult:
    path = shutil.which(name)
    if path:
        return ok(f"{label} found", inline_detail=path)
    return fail(f"{label} not found", [f"Command `{name}` is not available in PATH."])


def check_docker_compose() -> CheckResult:
    if not shutil.which("docker"):
        return warn("Docker Compose check skipped", ["Docker CLI is not available in PATH."])
    try:
        result = run_command(["docker", "compose", "version"], timeout=15)
    except subprocess.TimeoutExpired:
        return fail("Docker Compose unavailable", ["Command timed out: docker compose version"])
    if result.returncode == 0:
        output = (result.stdout or result.stderr).strip()
        return ok("Docker Compose available", inline_detail=_compose_version(output))
    return fail("Docker Compose unavailable", _command_details(result.stderr))


def check_docker_daemon() -> CheckResult:
    if not shutil.which("docker"):
        return warn("Docker daemon check skipped", ["Docker CLI is not available in PATH."])
    try:
        result = run_command(["docker", "info"], timeout=20)
    except subprocess.TimeoutExpired:
        return fail("Docker daemon access failed", ["Command timed out: docker info"])
    if result.returncode == 0:
        return ok("Docker daemon accessible")
    return fail(
        "Docker daemon access failed",
        _command_details(result.stderr)
        + [
            "Uzytkownik prawdopodobnie nie ma dostepu do Docker daemon albo Docker nie dziala.",
            "Mozliwe rozwiazanie na Linux:",
            "  sudo usermod -aG docker $USER",
            "  newgrp docker",
        ],
    )


def check_rich() -> CheckResult:
    if importlib.util.find_spec("rich") is not None:
        return ok("Rich available")
    return warn(
        "Rich missing",
        [
            "CLI visual output will use the ANSI/plain text fallback.",
            f"Current Python executable: {sys.executable}",
            f"Current Python version: {sys.version.split()[0]}",
            "Install it for the same interpreter with:",
            f"  {_python_install_command('-r requirements.txt')}",
            "or, for rich only:",
            f"  {_python_install_command('rich')}",
            "Do not use `--user` when Aurea runs from /opt/aurea/.venv.",
        ],
    )


def _python_install_command(arguments: str) -> str:
    return f"{sys.executable} -m pip install {arguments}"


def check_questionary() -> CheckResult:
    if importlib.util.find_spec("questionary") is not None:
        return ok("Questionary available")
    return warn(
        "Questionary missing",
        [
            "`aurea init` requires questionary.",
            "Install it for the same interpreter with:",
            f"  {_python_install_command('-r requirements.txt')}",
            "or, for questionary only:",
            f"  {_python_install_command('questionary')}",
        ],
    )


def check_file(path: Path, label: str, critical: bool = True, hint: str | None = None) -> CheckResult:
    if path.exists():
        return ok(f"{label} exists")
    details = [hint] if hint else []
    return (fail if critical else warn)(f"{label} missing", details)


def check_repo_shape() -> CheckResult:
    required = [REPO_ROOT / "releases", REPO_ROOT / "compose-bundles"]
    missing = [str(path.relative_to(REPO_ROOT)) for path in required if not path.exists()]
    if not missing:
        return ok("Repository looks like aurea-bootstrap")
    return fail("Repository shape is invalid", [f"Missing: {', '.join(missing)}"])


def check_port_available(port: int, running_compose: bool = False) -> CheckResult:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        result = sock.connect_ex(("127.0.0.1", port))
    if result == 0:
        details = ["This can be expected if Aurea is already running."]
        if running_compose:
            return info(f"Port {port} appears to be in use", details, inline_detail="Compose services running")
        return warn(f"Port {port} appears to be in use", details)
    return ok(f"Port {port} appears available")


def _command_details(stderr: str) -> list[str]:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[:5]


def _compose_version(output: str) -> str:
    prefix = "Docker Compose version "
    if output.startswith(prefix):
        return output[len(prefix):]
    return output
