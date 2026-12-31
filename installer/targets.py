from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .process import REPO_ROOT


DEFAULT_BUNDLE = "v5"
UPGRADE_NOTES = "https://docs.aurea.software/release-notes/upgrade-notes"
RELEASE_VERSION = re.compile(r"[0-9]{4}\.[0-9]{2}\.[0-9]+")
REQUIRED_INTERMEDIATE_RELEASES: tuple[str, ...] = ()
RELEASE_SERVICES = ("aurea-admin", "aurea-gateway", "aurea-discovery")

# Runtime service names come from the selected topology, never the release number.
BUNDLE_SERVICES = {
    "v5": {"engine": "aurea-engine", "features": "aurea-features", "process_engine": "aurea-process-engine"},
}


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def first_required_release(source: str, target: str) -> str | None:
    lower, upper = version_key(source), version_key(target)
    skipped = (r for r in REQUIRED_INTERMEDIATE_RELEASES if lower < version_key(r) < upper)
    return min(skipped, key=version_key, default=None)


def upgrade_instructions(release: str, bundle: str = "") -> str:
    lines = [f"Back up the installation and follow the Upgrade Notes linked in docs/aurea-cli.md: {UPGRADE_NOTES}"]
    if RELEASE_VERSION.fullmatch(release):
        tag = "2026.08.1" if release == "2026.08.0" else release
        lines.extend([
            "If your distribution provides the historical tag and images, use ./aurea from that checkout:",
            "  git fetch origin --tags",
            f"  git switch --detach {tag}",
        ])
    if release == "2026.08.0":
        lines.append("The original 2026.08.0 tag still uses v3.")
    if bundle in {"v1", "v2", "v3"} or release == "2026.08.0":
        lines.append("For the tenant/notification migration use Git tag 2026.08.1.")
    if re.fullmatch(r"v[1-4]", bundle):
        lines.append("For the Engine RLS migration use Git tag 2026.10.0 (last v4 release).")
    return "\n".join(lines)


def unsupported_bundle_message(bundle: str, release: str = "") -> str:
    label = f"release {release}" if RELEASE_VERSION.fullmatch(release) else "this target"
    return (f"Unsupported Compose bundle '{bundle}' for {label}. This Bootstrap supports: {', '.join(BUNDLE_SERVICES)}.\n"
            + upgrade_instructions(release, bundle))


@dataclass(frozen=True)
class TargetMetadata:
    kind: str
    name: str
    bundle: str
    deployable: str = "true"
    schema_version: str = ""
    source_mode: str = ""
    timestamp: str = ""
    notes_mode: str = ""
    notes_pl: str = ""
    notes_en: str = ""

    @property
    def can_deploy(self) -> bool:
        return self.bundle in BUNDLE_SERVICES and self.deployable == "true"


def ensure_target_is_deployable(target: TargetMetadata, *, compose_path: Path | None = None) -> bool:
    """Check the manifest and, for commands using it, the generated Compose file."""
    if target.can_deploy:
        return compose_path is None or _generated_bundle_matches(compose_path, target)
    if not target.bundle:
        print("Error: Missing target manifest or compose_bundle. Check the target and its manifest.yaml.")
    elif target.bundle not in BUNDLE_SERVICES:
        print("Error: " + unsupported_bundle_message(target.bundle, target.name if target.kind == "release" else ""))
    else:
        print(f"Error: {target_display_path(target)} is marked as deployable: false. See {UPGRADE_NOTES}")
    return False


def _generated_bundle_matches(compose: Path, target: TargetMetadata) -> bool:
    # A channel can change bundle on Git checkout while the generated file stays local.
    if not compose.is_file():
        return True
    try:
        with compose.open(encoding="utf-8") as handle:
            header = handle.read(1024)
    except (OSError, UnicodeError):
        print("Error: Cannot read generated compose.yaml to verify its bundle.")
        return False
    source = re.search(r"^# Source compose bundle: (.+)$", header, re.MULTILINE)
    if source and Path(source[1]).parent.name != target.bundle:
        print(f"Error: Generated compose.yaml uses a different bundle from {target_display_path(target)} "
              f"({target.bundle}). Run aurea target refresh before continuing.")
        return False
    return True


def has_active_target(repo_root: Path = REPO_ROOT) -> bool:
    current_target = repo_root / "current-release"
    return current_target.exists() or current_target.is_symlink()


def read_active_target(repo_root: Path = REPO_ROOT) -> TargetMetadata | None:
    if not has_active_target(repo_root):
        return None

    manifest_path = repo_root / "current-release" / "manifest.yaml"
    if not manifest_path.is_file():
        return TargetMetadata(kind="unknown", name="unknown", bundle="")
    return load_target_metadata(manifest_path)


def _release_tag(image: str) -> str:
    # A registry may have a port; a tag may be followed by a digest.
    tag = image.partition("@")[0].rsplit("/", 1)[-1].partition(":")[2]
    return tag if RELEASE_VERSION.fullmatch(tag) else "unknown"


def _source_release(root: Path) -> str | None:
    from .docker_images import DockerImageError, compose_container_images

    try:
        images = compose_container_images(root, RELEASE_SERVICES)
    except (DockerImageError, UnicodeError):
        print("Warning: Cannot inspect Compose containers to verify required intermediate releases. "
              "Check runtime access and review the Upgrade Notes before updating.")
        return None

    tags = {name: {_release_tag(ref) for ref in refs} for name, refs in images.items()}
    versions = set().union(*tags.values())
    if not all(tags.values()) or len(versions) != 1 or "unknown" in versions:
        observed = ", ".join(f"{name}: {'/'.join(sorted(values)) or 'missing'}" for name, values in tags.items())
        print(f"Warning: Unknown source release ({observed}). Updating may skip a required intermediate release. "
              "Review the Upgrade Notes before updating.")
        return None
    return versions.pop()


def check_update_path(root: Path, target: TargetMetadata | None = None, *, advisory: bool = False) -> bool:
    """Check once per deployment, before any service is recreated. Selection only warns."""
    if not REQUIRED_INTERMEDIATE_RELEASES:
        return True
    target = target or read_active_target(root)
    if not target or not target.can_deploy or target.kind != "release" or not RELEASE_VERSION.fullmatch(target.name):
        return True
    upper = version_key(target.name)
    if not any(version_key(r) < upper for r in REQUIRED_INTERMEDIATE_RELEASES):
        return True

    source = _source_release(root)
    if source is None:
        return True
    required = first_required_release(source, target.name)
    if not required:
        return True
    level = "Warning" if advisory else "Error"
    print(f"{level}: Cannot update from {source} to {target.name}. Required intermediate release: {required}. "
          f"Run ./aurea target use {required}, follow its Upgrade Notes and complete deployment before retrying.")
    return advisory


def activate_latest_target() -> int:
    from .target_commands import use_latest_release

    return use_latest_release()


def activate_dev_target() -> int:
    from .target_commands import use_target

    return use_target("dev")


def refresh_active_target(verbose: bool = True) -> int:
    from .target_commands import refresh_target

    return refresh_target()


def load_active_target(repo_root: Path = REPO_ROOT) -> TargetMetadata | None:
    current_target = repo_root / "current-release"
    metadata = read_active_target(repo_root)
    if metadata is None:
        print("Error: No active target found (current-release does not exist).")
        print("Use aurea target use <target> or aurea target use-latest")
        return None
    if not runtime_artifacts(metadata, current_target, repo_root):
        return None
    compose_path = repo_root / "compose.yaml"
    if not compose_path.is_file():
        print("Error: Missing generated compose.yaml. Run aurea target use <target> again.")
        return None
    return metadata if _generated_bundle_matches(compose_path, metadata) else None


def runtime_artifacts(metadata: TargetMetadata, target_dir: Path, repo_root: Path) -> tuple[Path, Path] | None:
    if not ensure_target_is_deployable(metadata):
        return None
    images = target_dir / "images.env"
    compose = repo_root / "compose-bundles" / metadata.bundle / "compose.yaml"
    if not images.is_file():
        print(f"Error: Missing images file: {images}")
        return None
    if not compose.is_file():
        print(f"Error: Compose bundle file not found: {compose}")
        return None
    return compose, images


def print_no_active_installation_target() -> None:
    print("No active installation target found.")
    print("Run:")
    print("  aurea init")
    print("or:")
    print("  aurea target use-latest")


def target_display_path(target: TargetMetadata) -> str:
    kind = target.kind or "unknown"
    name = target.name or "unknown"
    if kind == "channel":
        return f"channels/{name}"
    if kind == "release":
        return f"releases/{name}"
    return f"{kind}/{name}"


def load_target_metadata(manifest_path: Path) -> TargetMetadata:
    # Read the simple manifest format without requiring PyYAML in the installer.
    # Nested metadata (e.g. notes) must never override the top-level bundle.
    values: dict[str, str] = {}
    notes: dict[str, str] = {}
    section = ""
    for raw_line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.split("#", 1)[0].strip().strip("'\"")
        if raw_line[0].isspace():
            if section == "notes":
                notes[key.strip()] = value
        else:
            section = key.strip()
            values[section] = value

    kind = values.get("kind") or "release"
    if kind == "channel":
        name = values.get("channel") or values.get("name") or "unknown"
        timestamp = values.get("updated_at") or ""
    else:
        name = values.get("release") or values.get("name") or "unknown"
        timestamp = values.get("released_at") or ""
    return TargetMetadata(
        kind=kind,
        name=name,
        bundle=values.get("compose_bundle") or "",
        deployable=values.get("deployable", "true"),
        schema_version=values.get("schema_version") or "",
        source_mode=values.get("source_mode") or "",
        timestamp=timestamp,
        notes_mode=values.get("notes_mode") or "",
        notes_pl=notes.get("pl", ""),
        notes_en=notes.get("en", ""),
    )
