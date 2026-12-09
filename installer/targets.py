from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .process import REPO_ROOT


@dataclass(frozen=True)
class ActiveTarget:
    kind: str
    name: str
    bundle: str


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


def has_active_target(repo_root: Path = REPO_ROOT) -> bool:
    current_target = repo_root / "current-release"
    return current_target.exists() or current_target.is_symlink()


def read_active_target(repo_root: Path = REPO_ROOT) -> ActiveTarget | None:
    if not has_active_target(repo_root):
        return None

    manifest_path = repo_root / "current-release" / "manifest.yaml"
    if not manifest_path.is_file():
        return ActiveTarget(kind="unknown", name="unknown", bundle="unknown")

    values = _read_manifest_values(manifest_path)
    metadata = _metadata_from_manifest_values(values)
    return ActiveTarget(kind=metadata.kind, name=metadata.name, bundle=metadata.bundle or "unknown")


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
    if not current_target.exists() and not current_target.is_symlink():
        print("Error: No active target found (current-release does not exist).")
        print("Use aurea target use <target> or aurea target use-latest")
        return None
    manifest_path = current_target / "manifest.yaml"
    images_path = current_target / "images.env"
    if not manifest_path.is_file():
        print(f"Error: Missing active target manifest: {manifest_path}")
        return None
    metadata = load_target_metadata(manifest_path)
    if metadata.kind == "release" and metadata.deployable != "true":
        print(f"Error: Release '{metadata.name}' is marked as deployable: false and cannot be activated on environment.")
        print("See https://docs.aurea.software/release-notes/upgrade-notes for historical upgrade instructions.")
        return None
    if target_requires_runtime_artifacts(metadata):
        if not images_path.is_file():
            print(f"Error: Missing images file: {images_path}")
            return None
        if not metadata.bundle:
            print(f"Error: Missing compose_bundle in {manifest_path}")
            return None
        bundle_compose = repo_root / "compose-bundles" / metadata.bundle / "compose.yaml"
        if not bundle_compose.is_file():
            print(f"Error: Compose bundle file not found: {bundle_compose}")
            return None
    compose_path = repo_root / "compose.yaml"
    if not compose_path.is_file():
        print("Error: Missing generated compose.yaml. Run aurea target use <target> again.")
        return None
    return metadata


def load_target_metadata(manifest_path: Path) -> TargetMetadata:
    return _metadata_from_manifest_values(_read_manifest_values(manifest_path), manifest_path)


def is_shared_engine_bundle(bundle: str) -> bool:
    return bundle == "v5"


def shared_features_target(repo_root: Path = REPO_ROOT) -> bool:
    target = read_active_target(repo_root)
    return target is not None and is_shared_engine_bundle(target.bundle)


def target_requires_runtime_artifacts(metadata: TargetMetadata) -> bool:
    return metadata.kind == "channel" or metadata.deployable == "true"


def print_no_active_installation_target() -> None:
    print("No active installation target found.")
    print("Run:")
    print("  aurea init")
    print("or:")
    print("  aurea target use-latest")


def print_active_target(target: ActiveTarget) -> None:
    print("Installing Aurea using target:")
    print(f"  kind: {target.kind}")
    print(f"  name: {target.name}")
    print(f"  bundle: {target.bundle}")


def target_display_path(target) -> str:
    kind = target.kind or "unknown"
    name = target.name or "unknown"
    if kind == "channel":
        return f"channels/{name}"
    if kind == "release":
        return f"releases/{name}"
    return f"{kind}/{name}"


def _read_manifest_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.split("#", 1)[0].strip().strip("'\"")
        values[key.strip()] = value
    return values


def _metadata_from_manifest_values(values: dict[str, str], path: Path | None = None) -> TargetMetadata:
    kind = values.get("kind") or "release"
    if kind == "channel":
        name = values.get("channel") or values.get("name") or "unknown"
        timestamp = values.get("updated_at") or ""
        deployable = "true"
    else:
        name = values.get("release") or values.get("name") or "unknown"
        timestamp = values.get("released_at") or ""
        deployable = values.get("deployable") or "true"
    notes = _read_manifest_notes(path) if path else {}
    return TargetMetadata(
        kind=kind,
        name=name,
        bundle=values.get("compose_bundle") or "",
        deployable=deployable,
        schema_version=values.get("schema_version") or "",
        source_mode=values.get("source_mode") or "",
        timestamp=timestamp,
        notes_mode=values.get("notes_mode") or "",
        notes_pl=notes.get("pl", ""),
        notes_en=notes.get("en", ""),
    )


def _read_manifest_notes(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    notes: dict[str, str] = {}
    in_notes = False
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if raw_line.strip() == "notes:":
            in_notes = True
            continue
        if in_notes and raw_line and not raw_line.startswith((" ", "\t")):
            in_notes = False
        if not in_notes or ":" not in raw_line:
            continue
        key, value = raw_line.strip().split(":", 1)
        if key in {"pl", "en"}:
            notes[key] = value.split("#", 1)[0].strip().strip("'\"")
    return notes
