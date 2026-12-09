from __future__ import annotations

import base64
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .env_file import parse_env_file, write_private_env_file
from .image_refs import image_registry


RELEASE_MANAGER_SERVICE = "aurea-release-manager"


def git_origin(repo_root: Path) -> tuple[str, str] | None:
    """Return sanitized HTTPS origin URL and its host, never embedded credentials."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
        )
        if result.returncode:
            return None
        raw = result.stdout.strip()
        if any(c.isspace() for c in raw):
            return None
        url = urlsplit(raw)
        if url.scheme != "https" or not url.hostname or url.query or url.fragment:
            return None
        host = url.netloc.rsplit("@", 1)[-1].lower()
        if not re.fullmatch(r"(?:[a-z0-9][a-z0-9.-]*|\[[0-9a-f:]+\])(?::[0-9]+)?", host):
            return None
        return urlunsplit(("https", host, url.path, "", "")), host
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def target_registries(repo_root: Path) -> set[str]:
    """Only platform images in the selected inventory, not arbitrary local overrides."""
    try:
        values = parse_env_file(repo_root / "current-release" / "images.env")
    except (OSError, ValueError):
        return set()
    return {host for key, image in values.items()
            if key.startswith("AUREA_") and key.endswith("_IMAGE") and (host := image_registry(image))}


def _noninteractive_git_env() -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
            "SSH_ASKPASS": "", "GCM_INTERACTIVE": "Never"}


def configure_release_manager_credentials(repo_root: Path) -> int:
    origin = git_origin(repo_root)
    if origin is not None:
        url, git_host = origin
        git_credentials = read_git_credentials(repo_root, url, git_host)
        if git_credentials is not None and not approve_git_credentials_in_container(
                repo_root, git_host, git_credentials):
            print("[WARN] Could not configure Git credentials in aurea-release-manager.")

    # Registry authentication never uses Git credentials.
    registry_config, warning = read_registry_config(target_registries(repo_root))
    if warning:
        print(f"[WARN] {warning}")
    if registry_config is not None and not write_registry_config_in_container(repo_root, registry_config):
        print("[WARN] Could not configure registry credentials in aurea-release-manager. "
              "Configure registry access separately if needed.")
    return 0


def read_git_credentials(repo_root: Path, url: str, host: str) -> dict[str, str] | None:
    path = urlsplit(url).path.lstrip("/")
    query = f"protocol=https\nhost={host}\n" + (f"path={path}\n" if path else "") + "\n"
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "-c", "core.askPass=", "credential", "fill"],
            input=query, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=15, env=_noninteractive_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    credentials = parse_git_credential_fill(completed.stdout or "")
    if (credentials.get("protocol") != "https" or credentials.get("host") != host
            or credentials.get("path") not in (None, path)
            or not credentials.get("username") or not credentials.get("password")):
        return None
    return credentials


def parse_git_credential_fill(output: str) -> dict[str, str]:
    credentials: dict[str, str] = {}
    for raw_line in output.splitlines():
        if not raw_line or "=" not in raw_line:
            continue
        key, value = raw_line.split("=", 1)
        credentials[key] = value
    return credentials


def approve_git_credentials_in_container(repo_root: Path, host: str, credentials: dict[str, str]) -> bool:
    # Preserve path-scoped credentials when the host helper uses credential.useHttpPath.
    path = f"path={credentials['path']}\n" if credentials.get("path") else ""
    payload = (
        "protocol=https\n"
        f"host={host}\n"
        f"{path}"
        f"username={credentials['username']}\n"
        f"password={credentials['password']}\n\n"
    )
    script = (
        "git config --global credential.helper store && "
        + (f"git config --global {shlex.quote(f'credential.https://{host}.useHttpPath')} true && " if path else "")
        + "git credential approve && "
        + 'if [ -f "$HOME/.git-credentials" ]; then chmod 600 "$HOME/.git-credentials"; fi'
    )
    return _docker_compose_exec(repo_root, script, payload)


DOCKER_HUB_HOSTS = {"docker.io", "index.docker.io", "registry-1.docker.io"}
DOCKER_HUB_AUTH_KEY = "https://index.docker.io/v1/"


def registry_auth_host(key: str) -> str | None:
    """Recognize host-scoped Docker auth keys, including the Docker Hub legacy URL."""
    try:
        url = urlsplit(key if "://" in key else "//" + key)
        if (url.scheme not in ("", "http", "https") or not url.hostname
                or url.username is not None or url.password is not None
                or url.query or url.fragment):
            return None
        host = url.netloc.lower()
        if host in DOCKER_HUB_HOSTS and url.path in ("", "/", "/v1", "/v1/"):
            return "docker.io"
        return host if url.path in ("", "/") else None
    except ValueError:
        return None


def registry_auth_key(host: str) -> str:
    return DOCKER_HUB_AUTH_KEY if host in DOCKER_HUB_HOSTS else host


def matching_registry_entries(entries: Any, host: str) -> list:
    if not isinstance(entries, dict):
        return []
    return [value for key, value in entries.items()
            if isinstance(key, str) and registry_auth_host(key) == registry_auth_host(host)]


def registry_entry(entries: Any, host: str) -> Any:
    """Prefer the standard key; reject conflicting aliases rather than guessing."""
    if not isinstance(entries, dict):
        return None
    key = registry_auth_key(host)
    if key in entries:
        return entries[key]
    matches = matching_registry_entries(entries, host)
    if matches and any(value != matches[0] for value in matches[1:]):
        raise ValueError("Ambiguous registry authentication entries.")
    return matches[0] if matches else None


def auth_entry(entry: Any) -> dict[str, str] | None:
    if not isinstance(entry, dict):
        return None
    return {key: value for key, value in entry.items()
            if key in {"auth", "identitytoken", "registrytoken"}
            and isinstance(value, str) and value} or None


def docker_config_path() -> Path:
    return Path(os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")) / "config.json"


def registry_config_paths() -> list[Path]:
    # Match the explicit Docker config used by the CLI/Skopeo. Otherwise honor
    # Podman's explicit authfile and its normal runtime/persistent auth locations.
    if os.environ.get("DOCKER_CONFIG"):
        return [docker_config_path()]
    if os.environ.get("REGISTRY_AUTH_FILE"):
        return [Path(os.environ["REGISTRY_AUTH_FILE"])]
    paths = []
    if os.environ.get("XDG_RUNTIME_DIR"):
        paths.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "containers" / "auth.json")
    paths.append(Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))
                 / "containers" / "auth.json")
    if any(path.is_file() for path in paths):
        try:
            result = subprocess.run(["docker", "--version"], text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            if result.returncode == 0 and "podman" in (result.stdout + result.stderr).lower():
                return paths + [docker_config_path()]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return [docker_config_path()]


def read_helper_credentials(helper: str, host: str) -> tuple[dict[str, str] | None, str]:
    """Retrieve only the requested registry, not the contents of the credential store."""
    if not isinstance(helper, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", helper):
        return None, "invalid"
    try:
        result = subprocess.run(
            [f"docker-credential-{helper}", "get"],
            input=registry_auth_key(host) + "\n", text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, "unavailable"
    if result.returncode:
        # Docker's standard helper protocol distinguishes absent credentials
        # from a broken/unavailable credential store.
        if "credentials not found in native keychain" in (result.stdout + result.stderr).lower():
            return None, "missing"
        return None, "unavailable"
    try:
        data = json.loads(result.stdout)
        username, secret = data["Username"], data["Secret"]
        server = data.get("ServerURL")
        if (not isinstance(username, str) or not username
                or not isinstance(secret, str) or not secret
                or (server and registry_auth_host(server) != registry_auth_host(host))):
            return None, "invalid"
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, "invalid"
    if username == "<token>":
        return {"identitytoken": secret}, "ok"
    encoded = base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
    return {"auth": encoded}, "ok"


def load_registry_config(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("Invalid registry config.")
    for key in ("auths", "credHelpers"):
        if key in config and not isinstance(config[key], dict):
            raise ValueError("Invalid registry config.")
    return config


def has_scoped_registry_entry(config: dict[str, Any], host: str) -> bool:
    # Podman supports repository-scoped auth. Never promote it to host-wide auth.
    for key in config.get("auths", {}):
        if registry_auth_host(key) is None:
            try:
                url = urlsplit(key if "://" in key else "//" + key)
                if registry_auth_host(url.netloc) == registry_auth_host(host) and url.path:
                    return True
            except ValueError:
                pass
    return False


def read_registry_config(registries: set[str]) -> tuple[str | None, str | None]:
    if not registries:
        return None, None
    selected = {}
    warnings = []
    configs = []
    for path in registry_config_paths():
        if not path.is_file():
            continue
        try:
            configs.append(load_registry_config(path))
        except (OSError, ValueError):
            return None, "Could not read registry authentication config. Configure registry access separately if needed."

    for host in sorted(registries):
        for config in configs:
            try:
                helper = registry_entry(config.get("credHelpers"), host) or config.get("credsStore")
                entry = auth_entry(registry_entry(config.get("auths"), host))
            except ValueError:
                warnings.append(f"Ambiguous registry credentials for {host}; configure access separately if needed.")
                break
            if has_scoped_registry_entry(config, host):
                warnings.append(f"Repository-scoped registry credentials for {host} are not synchronized; configure access separately if needed.")
            if helper:
                entry, status = read_helper_credentials(helper, host)
                if status == "unavailable":
                    warnings.append(f"Could not read registry credentials for {host} from its helper; configure registry access separately if needed.")
                    break
                if status == "invalid":
                    warnings.append(f"Invalid registry credential helper response for {host}; configure access separately if needed.")
                    break
            if entry:
                selected[registry_auth_key(host)] = entry
                break
    return (json.dumps({"auths": selected}, separators=(",", ":")) if selected else None,
            " ".join(warnings) or None)


def registry_configured(config: dict[str, Any], host: str) -> bool:
    # Never overwrite existing credentials or take over a configured helper.
    return (any(auth_entry(entry) for entry in matching_registry_entries(config.get("auths"), host))
            or bool(matching_registry_entries(config.get("credHelpers"), host))
            or bool(config.get("credsStore")))


def merge_registry_config(path: Path, incoming: dict[str, Any]) -> None:
    """Add missing host entries without replacing existing config or credentials."""
    config = load_registry_config(path) if path.exists() else {}
    auths = config.setdefault("auths", {})
    changed = False
    for key, entry in incoming["auths"].items():
        host = registry_auth_host(key)
        if not host or not auth_entry(entry):
            raise ValueError("Invalid incoming registry credentials.")
        if not registry_configured(config, host):
            auths[registry_auth_key(host)] = entry
            changed = True
    if changed:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private_env_file(path, json.dumps(config, separators=(",", ":")) + "\n")


def write_registry_config_in_container(repo_root: Path, config_json: str) -> bool:
    # Python 3 and the bootstrap checkout are already available in Release Manager.
    command = ("import json, sys; from installer.release_manager_credentials import "
               "docker_config_path, merge_registry_config; "
               "merge_registry_config(docker_config_path(), json.load(sys.stdin))")
    script = f"PYTHONDONTWRITEBYTECODE=1 python3 -c {shlex.quote(command)}"
    return _docker_compose_exec(repo_root, script, config_json)


def _docker_compose_exec(repo_root: Path, script: str, stdin: str, attempts: int = 3, delay_seconds: float = 1.0) -> bool:
    for attempt in range(attempts):
        try:
            completed = subprocess.run(
                ["docker", "compose", "exec", "-T", RELEASE_MANAGER_SERVICE, "sh", "-c", script],
                cwd=repo_root,
                input=stdin,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
            if completed.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        if attempt < attempts - 1:
            time.sleep(delay_seconds)
    return False
