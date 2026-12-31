from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .env_file import parse_env_file
from .process import REPO_ROOT
from .targets import (
    BUNDLE_SERVICES, RELEASE_VERSION, check_update_path, ensure_target_is_deployable, upgrade_instructions,
    load_target_metadata, runtime_artifacts, target_display_path, unsupported_bundle_message, version_key,
)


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
    if metadata.can_deploy:
        artifacts = runtime_artifacts(metadata, target_dir, repo_root)
        if artifacts is None:
            return 1
        bundle_compose_display = str(artifacts[0])
        images_display = str(artifacts[1])

    print(f"Target details: {target_display_path(metadata)}")
    print(f"  deployable:        {str(metadata.can_deploy).lower()}")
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
    if metadata.can_deploy and (repo_root / "compose.yaml").exists():
        print(f"  compose_yaml:      {repo_root / 'compose.yaml'}")
    print(f"  profiles:          {profiles}")
    if metadata.bundle and metadata.bundle not in BUNDLE_SERVICES:
        print(unsupported_bundle_message(metadata.bundle, metadata.name if metadata.kind == "release" else ""))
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
    artifacts = runtime_artifacts(metadata, target_dir, repo_root)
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
        check_update_path(repo_root, metadata, advisory=True)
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
    if not _require_file(manifest_file, f"Missing active target manifest: {manifest_file}"):
        return 1
    metadata = load_target_metadata(manifest_file)
    artifacts = runtime_artifacts(metadata, target_dir, repo_root)
    if artifacts is None:
        return 1
    render_compose_file(*artifacts, repo_root / "compose.yaml")

    print(f"Active target refreshed: {target_display_path(metadata)}")
    return 0


def use_latest_release(repo_root: Path = REPO_ROOT) -> int:
    releases_dir = repo_root / "releases"
    if not releases_dir.is_dir():
        print("Error: releases/ directory does not exist.")
        return 1
    releases = (p for p in releases_dir.iterdir() if p.is_dir() and RELEASE_VERSION.fullmatch(p.name))
    latest = None
    for release_dir in sorted(releases, key=lambda p: version_key(p.name), reverse=True):
        manifest_file = release_dir / "manifest.yaml"
        if not manifest_file.is_file():
            continue
        metadata = load_target_metadata(manifest_file)
        latest = latest or metadata
        if metadata.can_deploy:
            print(f"Latest release: releases/{release_dir.name}")
            return use_target(f"releases/{release_dir.name}", repo_root)
    print("Error: No deployable release directories found in releases/.")
    if latest:
        ensure_target_is_deployable(latest)
    return 1


def resolve_target_relpath(target: str, repo_root: Path = REPO_ROOT) -> Path | None:
    version = target.removeprefix("releases/")
    release_path = repo_root / "releases" / version
    channel_path = repo_root / "channels" / target
    if RELEASE_VERSION.fullmatch(version) and not release_path.is_dir() and not channel_path.is_dir():
        print(f"Error: Release '{version}' is absent from this distribution.")
        print(upgrade_instructions(version))
        return None
    if target.startswith("releases/") or target.startswith("channels/"):
        return Path(target)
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


def render_compose_body(template_file: Path, images_file: Path) -> str:
    env_values = parse_env_file(images_file)
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)((?::[-+?])[^}]*)?\}")
    text = template_file.read_text(encoding="utf-8")
    # Older v5 inventories share the template but lack the optional model services.
    for profile in ("ocr", "llm"):
        if f"AUREA_{profile.upper()}_IMAGE" not in env_values:
            text = re.sub(rf"(?m)^  aurea-{profile}:\n(?:    .*\n|\n)*", "", text)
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
