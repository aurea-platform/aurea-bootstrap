from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .env_file import parse_env_file
from .process import REPO_ROOT
from .targets import TargetMetadata, load_target_metadata, target_display_path, target_requires_runtime_artifacts


def show_target(target: str | None = None, repo_root: Path = REPO_ROOT) -> int:
    target_dir = resolve_target_dir(target or "current", repo_root)
    if target_dir is None:
        return 1
    manifest_file = target_dir / "manifest.yaml"
    if not _require_file(manifest_file, f"Missing manifest file: {manifest_file}"):
        return 1
    metadata = load_target_metadata(manifest_file)
    env_path = repo_root / ".env"
    profiles = parse_env_file(env_path).get("COMPOSE_PROFILES", "") if env_path.is_file() else ""
    profiles = profiles or "core"

    bundle_compose_display = "n/a"
    images_display = "n/a"
    notes_pl_display = str(target_dir / metadata.notes_pl) if metadata.notes_pl else "n/a"
    notes_en_display = str(target_dir / metadata.notes_en) if metadata.notes_en else "n/a"
    if target_requires_runtime_artifacts(metadata):
        artifacts = ensure_runtime_artifacts(metadata, target_dir, repo_root)
        if artifacts is None:
            return 1
        bundle_compose_display = str(artifacts[0])
        images_display = str(artifacts[1])

    print(f"Target details: {target_display_path(metadata)}")
    print(f"  deployable:        {metadata.deployable}")
    print(f"  schema_version:    {metadata.schema_version or 'unknown'}")
    if metadata.timestamp:
        label = "updated_at" if metadata.kind == "channel" else "released_at"
        print(f"  {label}:        {metadata.timestamp}")
    print(f"  source_mode:       {metadata.source_mode or 'unknown'}")
    print(f"  compose_bundle:    {metadata.bundle or 'n/a'}")
    print(f"  target_dir:        {target_dir}")
    print(f"  manifest:          {manifest_file}")
    print(f"  images:            {images_display}")
    print(f"  bundle_compose:    {bundle_compose_display}")
    print(f"  notes_pl:          {notes_pl_display}")
    print(f"  notes_en:          {notes_en_display}")
    if target_requires_runtime_artifacts(metadata) and (repo_root / "compose.yaml").exists():
        print(f"  compose_yaml:      {repo_root / 'compose.yaml'}")
    print(f"  profiles:          {profiles}")
    return 0


def use_target(target: str, repo_root: Path = REPO_ROOT) -> int:
    relpath = resolve_target_relpath(target, repo_root)
    if relpath is None:
        return 1
    target_dir = repo_root / relpath
    manifest_file = target_dir / "manifest.yaml"
    if not _require_dir(target_dir, f"Target directory does not exist: {target_dir}"):
        return 1
    if not _require_file(manifest_file, f"Missing manifest file: {manifest_file}"):
        return 1
    metadata = load_target_metadata(manifest_file)
    if not ensure_target_is_deployable(metadata):
        return 1
    artifacts = ensure_runtime_artifacts(metadata, target_dir, repo_root)
    if artifacts is None:
        return 1
    bundle_compose_file, images_file = artifacts

    current_target = repo_root / "current-release"
    _replace_symlink(current_target, relpath)
    render_compose_file(bundle_compose_file, images_file, repo_root / "compose.yaml")

    print(f"Active target: {target_display_path(metadata)}")
    if not (repo_root / ".env").is_file():
        print("Local .env has not been created yet; run aurea init to complete configuration.")
    else:
        print("Running services were not changed.")
    return 0


def refresh_target(repo_root: Path = REPO_ROOT) -> int:
    current_target = repo_root / "current-release"
    if not current_target.exists() and not current_target.is_symlink():
        print("No active target found.")
        print("Use:")
        print("  aurea target use <target>")
        print("or:")
        print("  aurea target use-latest")
        return 1
    target_dir = current_target.resolve()
    manifest_file = target_dir / "manifest.yaml"
    images_file = target_dir / "images.env"
    if not _require_file(manifest_file, f"Missing active target manifest: {manifest_file}"):
        return 1
    metadata = load_target_metadata(manifest_file)
    if not ensure_target_is_deployable(metadata):
        return 1
    artifacts = ensure_runtime_artifacts(metadata, target_dir, repo_root)
    if artifacts is None:
        return 1
    render_compose_file(artifacts[0], images_file, repo_root / "compose.yaml")

    print(f"Active target refreshed: {target_display_path(metadata)}")
    return 0


def use_latest_release(repo_root: Path = REPO_ROOT) -> int:
    releases_dir = repo_root / "releases"
    if not releases_dir.is_dir():
        print("Error: releases/ directory does not exist.")
        return 1
    latest_version = ""
    for release_dir in sorted([p for p in releases_dir.iterdir() if p.is_dir() and re.match(r"^[0-9]{4}\.[0-9]{2}\.[0-9]+$", p.name)], key=lambda p: _version_key(p.name)):
        manifest_file = release_dir / "manifest.yaml"
        if not manifest_file.is_file():
            continue
        if load_target_metadata(manifest_file).deployable == "true":
            latest_version = release_dir.name
    if not latest_version:
        print("Error: No deployable release directories found in releases/.")
        return 1
    print(f"Latest release: releases/{latest_version}")
    return use_target(f"releases/{latest_version}", repo_root)


def resolve_target_relpath(target: str, repo_root: Path = REPO_ROOT) -> Path | None:
    if target.startswith("releases/") or target.startswith("channels/"):
        return Path(target)
    release_path = repo_root / "releases" / target
    channel_path = repo_root / "channels" / target
    if release_path.is_dir() and channel_path.is_dir():
        print(f"Error: Target name '{target}' is ambiguous. Use releases/{target} or channels/{target} explicitly.")
        return None
    if release_path.is_dir():
        return Path("releases") / target
    if channel_path.is_dir():
        return Path("channels") / target
    print(f"Error: Target '{target}' does not exist.")
    return None


def resolve_target_dir(target: str, repo_root: Path = REPO_ROOT) -> Path | None:
    current_target = repo_root / "current-release"
    if target == "current":
        if not current_target.exists() and not current_target.is_symlink():
            print("Error: No active target found (current-release does not exist).")
            return None
        return current_target.resolve()
    relpath = resolve_target_relpath(target, repo_root)
    if relpath is None:
        return None
    target_dir = repo_root / relpath
    if not _require_dir(target_dir, f"Target directory does not exist: {target_dir}"):
        return None
    return target_dir.resolve()


def ensure_target_is_deployable(metadata: TargetMetadata) -> bool:
    if metadata.kind == "release" and metadata.deployable != "true":
        print(f"Error: Release '{metadata.name}' is marked as deployable: false and cannot be activated on environment.")
        print("See https://docs.aurea.software/release-notes/upgrade-notes for historical upgrade instructions.")
        return False
    return True


def ensure_runtime_artifacts(metadata: TargetMetadata, target_dir: Path, repo_root: Path) -> tuple[Path, Path] | None:
    images_file = target_dir / "images.env"
    if not target_requires_runtime_artifacts(metadata):
        return repo_root / "compose-bundles" / (metadata.bundle or "") / "compose.yaml", images_file
    if not _require_file(images_file, f"Missing images file: {images_file}"):
        return None
    if not metadata.bundle:
        print(f"Error: Missing compose_bundle in {target_dir / 'manifest.yaml'}")
        return None
    bundle_compose_file = repo_root / "compose-bundles" / metadata.bundle / "compose.yaml"
    if not _require_file(bundle_compose_file, f"Compose bundle file not found: {bundle_compose_file}"):
        return None
    return bundle_compose_file, images_file


def render_compose_body(template_file: Path, images_file: Path) -> str:
    env_values = parse_env_file(images_file)
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)((?::[-+?])[^}]*)?\}")
    text = template_file.read_text(encoding="utf-8")
    return pattern.sub(lambda match: env_values.get(match.group(1), match.group(0)), text)


def render_compose_file(template_file: Path, images_file: Path, output_file: Path) -> None:
    rendered = render_compose_body(template_file, images_file)
    header = (
        "# ------------------------------------------------------------------------------\n"
        "# Generated by aurea target use. Do not edit manually.\n"
        f"# Source compose bundle: {template_file.as_posix()}\n"
        f"# Source images file: {images_file.as_posix()}\n"
        "# ------------------------------------------------------------------------------\n\n"
    )
    tmp_file = output_file.parent / f".compose.yaml.tmp.{os.getpid()}"
    tmp_file.write_text(header + rendered, encoding="utf-8")
    tmp_file.replace(output_file)
    output_file.chmod(0o644)


def _replace_symlink(path: Path, relpath: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    path.symlink_to(relpath, target_is_directory=True)


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _require_file(path: Path, message: str) -> bool:
    if not path.is_file():
        print(f"Error: {message}")
        return False
    return True


def _require_dir(path: Path, message: str) -> bool:
    if not path.is_dir():
        print(f"Error: {message}")
        return False
    return True
