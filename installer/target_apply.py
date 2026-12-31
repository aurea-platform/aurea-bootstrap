"""Local-only update of an already installed target. No provisioning or image downloads."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from .compose_commands import PROXY_SERVICE, RELEASE_MANAGER_SERVICE, compose_default_platform, run_up, _load_compose_profiles
from .env_validate import validate_env_files
from .postgres_bootstrap import POSTGRES_CLIENT_SERVICE
from .process import REPO_ROOT
from .target_commands import render_compose_body
from .targets import check_update_path, load_active_target
from .update_progress import update_progress


class PreparationError(Exception):
    """Only operator-safe messages; never attach raw Compose configuration or stderr."""


def _services(root, *args):
    command = ["docker", "compose", *args, "config", "--format", "json"]
    result = subprocess.run(command, cwd=root, capture_output=True, timeout=30)
    if result.returncode:
        raise PreparationError("Cannot resolve Compose services; check .env, profiles and local overrides.")
    return json.loads(result.stdout)["services"]


def _target_services(root: Path):
    _load_compose_profiles(root)
    services = _services(root)
    for name, service in services.items():
        if not service.get("image"):
            raise PreparationError(f"{name} has no image reference; apply cannot build images.")
    return services


def _image_selection(root, services):
    platform = compose_default_platform(root)
    return {name: (service["image"], service.get("platform") or platform, service.get("pull_policy"))
            for name, service in services.items()}


def _local_image(root, image, platform):
    # Podman 5.4's native inspect template has no .Variant field. Read optional
    # OCI fields from JSON instead; inspect is local and never pulls.
    result = subprocess.run(["docker", "image", "inspect", "--", image], cwd=root,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    if result.returncode:
        return False
    metadata = json.loads(result.stdout)[0]
    local = f"{metadata['Os']}/{metadata['Architecture']}"
    variant = metadata.get("Variant")
    return not platform or platform == local or (bool(variant) and platform == f"{local}/{variant}")


def target_fingerprint(root: Path = REPO_ROOT) -> str:
    target = load_active_target(root)
    if target is None:
        raise PreparationError("Cannot fingerprint an inactive or unsupported target.")
    services = _target_services(root)
    # Full pull also prepares the tools image even when it is not started.
    client = _services(root, "--profile", "*")[POSTGRES_CLIENT_SERVICE]
    services = {**services, POSTGRES_CLIENT_SERVICE: client}
    paths = [root / "current-release" / "manifest.yaml", root / "current-release" / "images.env",
             root / "compose-bundles" / target.bundle / "compose.yaml"]
    # Hash only release sources and image selection, never dump the resolved
    # Compose environment (it contains secrets). Order of Compose keys is irrelevant.
    inputs = [target.kind, target.name, [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths], _image_selection(root, services)]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def print_fingerprint(root: Path = REPO_ROOT) -> int:
    try:
        print(target_fingerprint(root))
        return 0
    except PreparationError as exc:
        print(f"Error: {exc}")
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("Error: cannot fingerprint the prepared target. Check target files and effective Compose configuration.")
        return 1


def _check_local_target(root, target, excluded):
    services = _target_services(root)
    # Older generated definitions lack readiness probes. Ignore only the generated
    # header (its source paths can differ between the host and Release Manager).
    body = render_compose_body(root / "compose-bundles" / target.bundle / "compose.yaml",
                               root / "current-release" / "images.env")
    current = (root / "compose.yaml").read_text(encoding="utf-8")
    if current.startswith("# ---"):
        _, _, current = current.partition("\n\n")
    if current != body:
        raise PreparationError("Generated compose.yaml differs from the selected target. Run aurea target refresh and pull before applying.")
    for name, service in services.items():
        blocked = excluded.intersection(service.get("depends_on", {}))
        if name not in excluded and blocked:
            raise PreparationError(f"{name} depends on excluded service {', '.join(sorted(blocked))}; check Compose overrides.")
    for name, (image, platform, _) in _image_selection(root, services).items():
        if not _local_image(root, image, platform):
            raise PreparationError(f"Local image for {name} is missing or unavailable for the selected platform. Run aurea pull.")


def apply_target(*, exclude_release_manager: bool, exclude_proxy: bool, wait_timeout: int) -> int:
    root = REPO_ROOT
    try:
        with update_progress(root):
            if wait_timeout <= 0:
                print("Error: --wait-timeout must be a positive number of seconds.")
                return 1
            print("Validating target environment and local images...", flush=True)
            target = load_active_target(root)
            if target is None or not check_update_path(root, target):
                return 1
            validation = validate_env_files(root / ".env", root / "compose.yaml")
            if not validation.ok:
                for issue in validation.validation_errors:
                    print(f"Error: {issue.message}")
                if validation.missing:
                    print("Error: Missing required variables: " + ", ".join(validation.missing))
                return 1
            excluded = {name for name, skip in [(RELEASE_MANAGER_SERVICE, exclude_release_manager),
                                                 (PROXY_SERVICE, exclude_proxy)] if skip}
            try:
                _check_local_target(root, target, excluded)
            except PreparationError as exc:
                print(f"Error: {exc}")
                return 1
            print("Starting services from local images and waiting for readiness...", flush=True)
            if run_up(local_only=True, wait=True, wait_timeout=wait_timeout, plain_output=True, verbose=False,
                      exclude_release_manager=exclude_release_manager, exclude_proxy=exclude_proxy):
                print("Error: Startup/readiness failed. Check the affected service logs.")
                return 1
            print("Services ready.", flush=True)
            return 0
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError):
        print("Error: Could not verify the active target; check its files, Compose configuration and runtime access.")
    return 1
