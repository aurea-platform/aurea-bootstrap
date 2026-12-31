"""Shared Docker readiness diagnostics. Never read or display stored auth values."""
from __future__ import annotations

import getpass
import json
import os
import pwd
import re
import shutil
import subprocess
import time
from pathlib import Path

from .env_file import parse_env_file
from .redaction import redact, secret_values


class DockerImageError(RuntimeError):
    pass


class DockerDiagnosticIncomplete(DockerImageError):
    """The check could not finish; this is not evidence that an image is missing."""


MANIFEST_TIMEOUT_SECONDS = 30
IMAGE_CHECK_BUDGET_SECONDS = 300


# These services are invoked explicitly by run_psql/configure_keycloak, so their
# images are needed even when an override places them in an inactive profile.
INSTALL_EXPLICIT_SERVICES = frozenset({"aurea-postgresql-client", "aurea-keycloak", "aurea-proxy"})


def classify_docker_error(output: str, returncode: int = 1) -> str | None:
    text = output.lower()
    categories = {
        "authentication": ("unauthorized", "authentication required", "no basic auth credentials", "authorization failed"),
        "image not found": ("manifest unknown", "manifest not found", "no such manifest", "repository does not exist", "name unknown", "no matching manifest"),
        "access denied": ("access forbidden", "access denied", "pull access denied", "requested access", "denied:", "forbidden"),
        "network": ("no such host", "i/o timeout", "tls handshake timeout", "network is unreachable", "dial tcp",
                    "certificate signed by unknown authority", "first record does not look like a tls handshake",
                    "http response to https client", "context deadline exceeded", "client.timeout exceeded"),
        "credential helper": ("error getting credentials", "docker-credential-"),
        "Docker unavailable": ("cannot connect to the docker daemon", "permission denied while trying to connect", "error response from daemon", "failed to create task", "no such service"),
    }
    if not re.search(r"(?m)^psql:\s", text):
        for category, patterns in categories.items():
            if any(pattern in text for pattern in patterns):
                return category
    if returncode in (125, 126, 127):
        return "Docker client execution failed"
    return None


def _docker_config_path() -> Path:
    return Path(os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")) / "config.json"


def docker_auth_context() -> list[str]:
    home = os.environ.get("HOME", str(Path.home()))
    config_path = _docker_config_path()
    uid = os.geteuid()
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        username = getpass.getuser()
    details = [f"System user: {username} (uid={uid})", f"HOME: {home}", f"Docker config: {config_path}"]
    try:
        config = json.loads(config_path.read_text())
        helpers = set((config.get("credHelpers") or {}).values())
        if config.get("credsStore"):
            helpers.add(config["credsStore"])
        details.append("Credential helpers: " + (", ".join(sorted(helpers)) or "none"))
    except (OSError, ValueError, TypeError, AttributeError):
        details.append("Docker credentials configuration unavailable or invalid.")
    details.append("Git credentials and Docker login are independent. Login by another system user (including root) does not authenticate this user.")
    return details


def docker_failure_hint(category: str, image: str = "") -> str:
    first = image.split("/", 1)[0]
    registry = first if "/" in image and ("." in first or ":" in first) else "docker.io"
    action = {
        "authentication": f"Run docker login {registry} as the same system user, with the same HOME and DOCKER_CONFIG as aurea.",
        "access denied": f"Run docker login {registry} as the Aurea user; verify permission to pull this repository/tag.",
        "image not found": "Verify the image repository/tag in the effective Compose configuration and release bundle.",
        "network": "Check registry DNS, network connectivity, proxy and TLS trust; then retry.",
        "credential helper": "Check that the configured docker-credential helper is installed and accessible to the Aurea user.",
        "service healthcheck failed": "Check service logs for startup and migration errors, then run aurea doctor.",
        "service exited during startup": "Check service status and container logs for the startup failure.",
        "port already in use": "Check published ports and local Compose overrides.",
    }.get(category, "Check Docker daemon availability, permissions and Compose configuration; run aurea doctor.")
    if not image and category in {"authentication", "access denied"}:
        action = "Run docker login <registry from effective Compose image> as the Aurea user; verify repository/tag access."
    return action


def docker_failure_details(output: str, category: str, image: str = "") -> list[str]:
    return [f"Docker failure: {category}" + (f"; image: {image}" if image else ""), output.strip(),
            docker_failure_hint(category, image), *docker_auth_context()]


def _run(command: list[str], repo_root: Path, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=repo_root, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise DockerDiagnosticIncomplete("Docker diagnostic timed out; result is unverified, not evidence of a missing image. Check network/registry responsiveness and retry.") from exc
    except OSError as exc:
        raise DockerImageError(f"Docker command could not complete: {exc}") from exc


def compose_container_images(repo_root: Path, services: tuple[str, ...]) -> dict[str, list[str]]:
    """Return creation-time image references for all replicas, including stopped ones."""
    images: dict[str, list[str]] = {name: [] for name in services}
    # Let Compose resolve the project, including local overrides of its name.
    ps = _run(["docker", "compose", "ps", "--all", "--quiet", *services], repo_root)
    if ps.returncode:
        raise DockerImageError("Cannot list Compose containers.")
    ids = ps.stdout.split()
    if not ids:
        return images
    result = _run(["docker", "inspect", "--", *ids], repo_root)
    if result.returncode:
        raise DockerImageError("Cannot inspect Compose containers.")
    # Inspect also contains secrets. Keep only the service name and image.
    try:
        containers = json.loads(result.stdout)
        if not isinstance(containers, list) or len(containers) != len(ids):
            raise DockerImageError("Incomplete container inspection.")
        for container in containers:
            config = container["Config"]
            labels = config.get("Labels") or {}
            if str(labels.get("com.docker.compose.oneoff", "")).lower() == "true":
                continue
            service = labels.get("com.docker.compose.service")
            image = config.get("Image")
            if service in images:
                images[service].append(image if isinstance(image, str) else "")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise DockerImageError("Cannot read Compose container metadata.") from None
    return images


def required_images(repo_root: Path) -> dict[str, str]:
    # Render all profiles for discovery only. Keep the caller's active profiles
    # unchanged and filter runtime images below; this never starts tools services.
    result = _run(["docker", "compose", "--profile", "*", "config", "--format", "json"], repo_root, 20)
    values = parse_env_file(repo_root / ".env") if (repo_root / ".env").exists() else {}
    if result.returncode:
        raise DockerImageError(redact(result.stderr or result.stdout or "Docker Compose configuration failed", secret_values(values)))
    try:
        services = json.loads(result.stdout)["services"]
        if not isinstance(services, dict):
            raise ValueError("services must be an object")
        profiles = {profile.strip() for profile in os.environ.get("COMPOSE_PROFILES", values.get("COMPOSE_PROFILES", "")).split(",") if profile.strip()}
        images = {name: service["image"] for name, service in services.items()
                  if service.get("image") and (not service.get("profiles") or "*" in profiles or profiles.intersection(service["profiles"]) or name in INSTALL_EXPLICIT_SERVICES)}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DockerImageError("Invalid effective Docker Compose configuration") from exc
    if "aurea-postgresql-client" not in services:
        raise DockerImageError("Effective Compose configuration (all profiles) is missing the required PostgreSQL client service aurea-postgresql-client")
    if "aurea-postgresql-client" not in images:
        raise DockerImageError("Required PostgreSQL client service aurea-postgresql-client has no image in the effective Compose configuration (all profiles)")
    return images


def _manifest_inspector() -> tuple[list[str] | None, bool]:
    """Return the Skopeo command prefix and whether Docker must be tried first."""
    if not shutil.which("skopeo"):
        return None, True
    command = ["skopeo", "inspect", "--raw"]
    # Preserve native Podman authentication unless an explicit Docker config
    # was selected, as in the existing single-OCI-manifest fallback.
    if not os.environ.get("DOCKER_CONFIG"):
        # Podman 4.x can report "docker version" when invoked via a symlink.
        docker_path = shutil.which("docker")
        if docker_path and Path(docker_path).resolve().name in ("podman", "podman-remote"):
            return command, False
        try:
            version = subprocess.run(["docker", "--version"], text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return command, True
        if version.returncode:
            return command, True
        if "podman" in (version.stdout + version.stderr).lower():
            return command, False

    # Pin Docker's auth file even if absent (Skopeo treats it as empty), so
    # REGISTRY_AUTH_FILE or implicit Podman auth files cannot override Docker.
    config_path = _docker_config_path()
    command.extend(["--authfile", str(config_path)])
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        return command, True
    # Preserve Docker's configured or automatically selected credential helper.
    if not isinstance(config, dict) or config.get("credsStore") or config.get("credHelpers"):
        return command, True
    if not config.get("auths") and any(shutil.which("docker-credential-" + helper)
                                       for helper in ("pass", "secretservice")):
        return command, True
    return command, False


def check_required_images(repo_root: Path, *, refresh: bool = False) -> None:
    """Check registry manifests only, preferably through Skopeo's raw OCI API.
    No layers are downloaded and no pull is permitted.
    An existing cache may be accepted unless fresh registry verification is requested.
    """
    from .cli_ui import report_step_message
    secrets = secret_values(parse_env_file(repo_root / ".env")) if (repo_root / ".env").exists() else []
    images = required_images(repo_root)
    ordered = [images["aurea-postgresql-client"], *images.values()]
    skopeo, docker_first = _manifest_inspector()
    deadline = time.monotonic() + IMAGE_CHECK_BUDGET_SECONDS
    for image in dict.fromkeys(ordered):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DockerDiagnosticIncomplete("Image metadata diagnostic budget exhausted; remaining images are unverified, not missing. Retry after checking registry/network responsiveness.")
        report_step_message(f"Checking Docker image manifest: {image}")
        if not refresh and _run(["docker", "image", "inspect", image], repo_root, min(remaining, MANIFEST_TIMEOUT_SECONDS)).returncode == 0:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DockerDiagnosticIncomplete(f"Image metadata diagnostic budget exhausted; image is unverified: {image}")
        command = ["docker", "manifest", "inspect", image] if docker_first else [*skopeo, f"docker://{image}"]
        try:
            result = _run(command, repo_root, min(remaining, MANIFEST_TIMEOUT_SECONDS))
        except DockerDiagnosticIncomplete as exc:
            raise DockerDiagnosticIncomplete(f"Manifest check for {image} is unverified. {exc}") from exc
        # Podman 5.4's Docker CLI emulation treats a single OCI image as a
        # manifest list. Retry metadata discovery, not a pull or a cache check:
        # neither would preserve refresh=True's registry/auth verification.
        if docker_first and result.returncode and "Treating single images as manifest lists is not implemented" in (result.stderr + result.stdout):
            if skopeo is None:
                raise DockerDiagnosticIncomplete(
                    f"Podman cannot inspect the single OCI manifest for {image}. "
                    "Install skopeo (for example: dnf install skopeo or apt install skopeo), "
                    "then retry aurea doctor / aurea install. Image availability is unverified; no layers were downloaded."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DockerDiagnosticIncomplete(f"Image metadata diagnostic budget exhausted; image is unverified: {image}")
            command = [*skopeo, f"docker://{image}"]
            try:
                result = _run(command, repo_root, min(remaining, MANIFEST_TIMEOUT_SECONDS))
            except DockerDiagnosticIncomplete as exc:
                raise DockerDiagnosticIncomplete(f"Manifest check for {image} is unverified. {exc}") from exc
        if result.returncode:
            output = redact(result.stderr or result.stdout, secrets)
            category = classify_docker_error(output, result.returncode) or "manifest check failed"
            raise DockerImageError("\n".join(docker_failure_details(output, category, image)))


def installation_stage(repo_root: Path) -> str:
    if (repo_root / ".aurea" / "installation-started").exists():
        return "runtime"
    result = _run(["docker", "compose", "ps", "--all", "--quiet"], repo_root, 20)
    if result.returncode:
        raise DockerImageError(result.stderr or "Cannot determine installation stage")
    return "runtime" if result.stdout.strip() else "first-install"
