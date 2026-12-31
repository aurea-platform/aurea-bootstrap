from __future__ import annotations

import os
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from .env_file import parse_env_file
from .init_env import LOCAL_ENDPOINTS
from .postgres_config import parse_compose_profiles
from .process import REPO_ROOT
from .targets import BUNDLE_SERVICES, load_active_target, target_display_path


RELEASE_MANAGER_SERVICE = "aurea-release-manager"
PROXY_SERVICE = "aurea-proxy"
KEYCLOAK_WAIT_TIMEOUT_SECONDS = 240
SERVICE_COMPOSE_NAMES = {
    "keycloak": "aurea-keycloak",
    "discovery": "aurea-discovery",
    "gateway": "aurea-gateway",
    "dashboards": "aurea-dashboards",
    "ocr": "aurea-ocr",
    "llm": "aurea-llm",
    "dashboard_frontend": "aurea-dashboard-frontend",
    "admin": "aurea-admin",
    "mailpit": "aurea-mailpit",
    "imgproxy": "aurea-imgproxy",
    "modeler_frontend": "aurea-modeler-frontend",
    "modeler_backend": "aurea-modeler",
    "release_manager": "aurea-release-manager",
    "proxy": "aurea-proxy",
    "postgresql": "aurea-postgresql",
    "postgresql_client": "aurea-postgresql-client",
    "rabbitmq": "aurea-rabbitmq",
}
SERVICE_GROUPS = {
    "dashboard": ("aurea-dashboard-frontend", "aurea-dashboards"),
    "modeler": ("aurea-modeler-frontend", "aurea-modeler"),
}


def run_up(
    *,
    pull: bool = False,
    plain_output: bool = False,
    exclude_release_manager: bool = False,
    exclude_proxy: bool = False,
    wait: bool = False,
    wait_timeout: int = KEYCLOAK_WAIT_TIMEOUT_SECONDS,
    local_only: bool = False,
    install_start: bool = False,
    services: Sequence[str] = (),
    verbose: bool = True,
) -> int:
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)
    _configure_plain_output(plain_output)
    selected_services = _expand_services(services, target.bundle)
    runtime = BUNDLE_SERVICES[target.bundle]
    if not _validate_features_database_config(runtime, features_requested=runtime["features"] in selected_services):
        return 1

    excluded = set()
    if exclude_release_manager:
        excluded.add(RELEASE_MANAGER_SERVICE)
    if exclude_proxy:
        excluded.add(PROXY_SERVICE)

    if excluded:
        requested = set(selected_services)
        all_services = _compose_services(verbose=verbose)
        if isinstance(all_services, int):
            return all_services
        selected_services = [service for service in all_services if service not in excluded]
        if services:
            selected_services = [service for service in selected_services if service in requested]
        if not selected_services:
            print("No services selected after applying exclusions.")
            return 0

    print(f"Starting Aurea target: {target_display_path(target)}")
    _print_profiles()
    if pull:
        print("  pull: enabled")
    excluded_display = [service for service in (RELEASE_MANAGER_SERVICE, PROXY_SERVICE) if service in excluded]
    if excluded_display:
        print(f"  excluded: {','.join(excluded_display)}")

    if pull:
        if local_only:
            raise ValueError("Cannot pull during local-only startup")
        exit_code = _pull_images(selected_services, plain_output=plain_output, verbose=verbose,
                                 include_client=not services)
        if exit_code != 0:
            return exit_code

    def start(args):
        if local_only:
            from .update_progress import stream_docker
            # Applies to Docker's single up and *every* staged Podman up.
            return stream_docker(["docker", "compose", "up", "--pull", "never", "--no-build", *args[1:]], REPO_ROOT)
        return _run_compose(args, verbose=verbose)

    compose_args = ["up", "-d"]
    if wait or install_start:
        from .compose_readiness import ReadinessError, is_podman, start_services
        try:
            podman = is_podman(REPO_ROOT)
        except ReadinessError as exc:
            print(str(exc))
            return 1
        if podman:
            return start_services(REPO_ROOT, selected_services, wait=wait,
                                  timeout=wait_timeout if wait else 900,
                                  start=start)
    if wait:
        compose_args.extend(["--wait", "--wait-timeout", str(wait_timeout)])
    return start([*compose_args, *selected_services])


def run_pull(
    *,
    plain_output: bool = False,
    services: Sequence[str] = (),
    verbose: bool = True,
    safe_progress: bool = False,
) -> int:
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)
    _configure_plain_output(plain_output)
    selected_services = _expand_services(services, target.bundle)
    print(f"Pulling Aurea target: {target_display_path(target)}")
    _print_profiles()
    return _pull_images(selected_services, plain_output=plain_output, verbose=verbose, safe_progress=safe_progress,
                        include_client=not services)


def run_install_services(*, verbose: bool = True, features_only: bool = False) -> int:
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)
    services = _compose_services(verbose=verbose)
    if isinstance(services, int):
        return services
    features = BUNDLE_SERVICES[target.bundle]["features"]
    selected = [name for name in services if (name == features) == features_only]
    if not selected:
        return 0
    return run_up(pull=True, services=selected, verbose=verbose, install_start=True)


def _validate_features_database_config(runtime: dict[str, str], *, features_requested: bool = False) -> bool:
    values = parse_env_file(REPO_ROOT / ".env")
    command = ["docker", "compose", "--profile", "*"]
    result = subprocess.run([*command, "config", "--format", "json"], cwd=REPO_ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        print("Error: could not validate effective Compose configuration; no services were started.")
        return False
    try:
        services = json.loads(result.stdout)["services"]
        features = services[runtime["features"]]
        profiles = features.get("profiles", [])
        active_profiles = parse_compose_profiles(values.get("COMPOSE_PROFILES", ""))
        if profiles and not features_requested and not any(p in active_profiles for p in profiles):
            return True

        environment = features.get("environment", {})
        engine = services[runtime["engine"]]["environment"]
        compatible = (
            not any(name.startswith(("LIQUIBASE_", "SPRING_LIQUIBASE_")) for name in environment)
            and bool(values.get("ENGINE_DATABASE_URL"))
            and environment.get("DATABASE_URL") == engine.get("AUREA_ENGINE_DB_URL") == values.get("ENGINE_DATABASE_URL")
            and all(values.get(f"FEATURES_DATABASE_{part}") and environment.get(f"DATABASE_{part}") == values[f"FEATURES_DATABASE_{part}"] for part in ("USERNAME", "PASSWORD"))
            and environment.get("DATABASE_USERNAME") not in {values.get("ENGINE_DATABASE_USERNAME"), values.get("ENGINE_RUNTIME_DATABASE_USERNAME"), engine.get("AUREA_ENGINE_DB_USER"), engine.get("AUREA_ENGINE_UPGRADE_DB_USER")}
        )
    except (KeyError, ValueError, TypeError):
        compatible = False
    if not compatible:
        print("Error: incompatible Features database configuration. Check the shared Engine database, dedicated Features credentials and legacy Liquibase settings in .env and Compose overrides.")
    return compatible


def run_down(args: Sequence[str] = (), *, verbose: bool = True) -> int:
    down_args = list(args)
    plain_output = False
    if "--plain-output" in down_args:
        plain_output = True
        down_args = [arg for arg in down_args if arg != "--plain-output"]
        down_args.insert(0, "--no-color")
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)
    _configure_plain_output(plain_output)

    print(f"Stopping Aurea target: {target_display_path(target)}")
    _print_profiles()
    return _run_compose(["down", *_expand_service_arguments(down_args, target.bundle)], verbose=verbose)


def run_status(args: Sequence[str] = (), *, verbose: bool = True) -> int:
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)

    print(f"Aurea environment: {target_display_path(target)}")
    _print_profiles()
    print()
    exit_code = _run_compose(["ps", *args], verbose=verbose)
    if exit_code != 0:
        return exit_code
    print()
    print("Configured services:")
    return _run_compose(["config", "--services"], verbose=verbose)


def run_logs(service: str, *, lines: int | None = None, follow: bool = False, verbose: bool = True) -> int:
    target = load_active_target(REPO_ROOT)
    if target is None:
        return 1
    _load_compose_profiles(REPO_ROOT)

    aliases = SERVICE_COMPOSE_NAMES | BUNDLE_SERVICES[target.bundle]
    compose_service = aliases.get(service)
    if compose_service is None:
        print(f"Unknown service '{service}'.")
        print("Available services: " + ", ".join(aliases))
        return 1
    if lines is not None and lines <= 0:
        print("The number of log lines must be greater than zero.")
        return 1

    args = ["logs"]
    if lines is not None:
        args.extend(["--tail", str(lines)])
    if follow or lines is None:
        args.append("--follow")
    args.append(compose_service)
    return _run_compose(args, verbose=verbose)


def _expand_services(services: Sequence[str], bundle: str) -> list[str]:
    aliases = SERVICE_COMPOSE_NAMES | BUNDLE_SERVICES[bundle]
    expanded: list[str] = []
    for service in services:
        names = SERVICE_GROUPS.get(service, (aliases.get(service, service),))
        for name in names:
            if name not in expanded:
                expanded.append(name)
    return expanded


def _expand_service_arguments(args: Sequence[str], bundle: str) -> list[str]:
    expanded: list[str] = []
    for argument in args:
        if argument.startswith("-"):
            expanded.append(argument)
            continue
        expanded.extend(name for name in _expand_services([argument], bundle) if name not in expanded)
    return expanded


def _compose_services(*, verbose: bool = True) -> list[str] | int:
    completed = subprocess.run(
        ["docker", "compose", "config", "--services"],
        cwd=REPO_ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=None if verbose else subprocess.PIPE,
    )
    if completed.returncode != 0:
        return completed.returncode
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def compose_default_platform(root: Path) -> str | None:
    # Compose pull also consults its project environment (.env, interpolation,
    # --env-file/COMPOSE_ENV_FILES). This default is not in config.services.
    # Read only this value; the rest of the output can contain secrets.
    result = subprocess.run(["docker", "compose", "config", "--environment"], cwd=root,
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("Could not resolve the Compose image platform.")
    values = [line.partition("=")[2] for line in result.stdout.splitlines() if line.startswith("DOCKER_DEFAULT_PLATFORM=")]
    if not values or values == [""]:
        return None
    if len(values) != 1 or not re.fullmatch(r"[\w.-]+/[\w.-]+(?:/[\w.-]+)?", values[0], re.ASCII):
        raise ValueError("Invalid or ambiguous DOCKER_DEFAULT_PLATFORM in the Compose environment.")
    return values[0]


def _pull_images(services: Sequence[str], *, plain_output: bool, verbose: bool, include_client: bool = False,
                 safe_progress: bool = False) -> int:
    commands = []
    pull_all = not services
    client = SERVICE_COMPOSE_NAMES["postgresql_client"]
    if include_client or client in services:
        # The tools service forbids implicit pulls. Explicit operator/install
        # downloads use the Docker/Podman-compatible image command so Compose
        # cannot skip them because of pull_policy: never.
        config = subprocess.run(["docker", "compose", "--profile", "*", "config", "--format", "json"],
                                cwd=REPO_ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            model = json.loads(config.stdout)["services"][client] if not config.returncode else {}
            image = model["image"]
            platform = model.get("platform") or compose_default_platform(REPO_ROOT)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            image = None
        if not isinstance(image, str) or not image:
            print("Could not resolve the PostgreSQL client image from effective Compose configuration; no images were pulled.",
                  file=sys.stdout if safe_progress else sys.stderr)
            return 1
        commands.append(["docker", "pull", *(["--platform", platform] if platform else []), image])
        services = [service for service in services if service != client]
    if pull_all or services or not commands:
        commands.append(["docker", "compose", "pull", *services])
    for command in commands:
        if safe_progress:
            from .update_progress import stream_docker
            print("Pulling PostgreSQL client image..." if command[1] == "pull" else "Pulling Compose service images...", flush=True)
            if stream_docker(command, REPO_ROOT):
                return 1
            continue
        exit_code = _stream_pull(command) if plain_output or not verbose else _run(command, verbose=verbose)
        if exit_code:
            if verbose and not plain_output:
                _print_registry_auth_hint()
            return exit_code
    return 0


def _stream_pull(command: Sequence[str]) -> int:
    """Keep layer progress visible in the install board and full output in its log.
    Pulls have no wall-clock timeout: large, progressing transfers may take hours.
    """
    from .cli_ui import report_step_message
    from .docker_images import classify_docker_error, docker_failure_details

    env = os.environ.copy()
    env.update(COMPOSE_PROGRESS="plain", COMPOSE_ANSI="never")
    output: list[str] = []
    try:
        with subprocess.Popen(list(command), cwd=REPO_ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            assert process.stdout is not None
            for line in process.stdout:
                output.append(line)
                sys.stdout.write(line)
                sys.stdout.flush()
                if line.strip():
                    report_step_message(line.strip())
            exit_code = process.wait()
    except OSError as exc:
        print(f"Docker pull could not be started: {exc}", file=sys.stderr)
        return 1
    if exit_code:
        category = classify_docker_error("".join(output), exit_code)
        if category:
            for detail in docker_failure_details("", category):
                if detail:
                    print(detail, file=sys.stderr)
        else:
            _print_registry_auth_hint()
    return exit_code


def _run_compose(args: Sequence[str], *, verbose: bool) -> int:
    return _run(["docker", "compose", *args], verbose=verbose)


def _run(command: Sequence[str], *, verbose: bool) -> int:
    if verbose:
        return subprocess.run(list(command), cwd=REPO_ROOT, text=True).returncode
    completed = subprocess.run(list(command), cwd=REPO_ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if completed.returncode != 0:
        if completed.stdout:
            sys.stdout.write(completed.stdout)
        if completed.stderr:
            sys.stderr.write(completed.stderr)
    return completed.returncode


def _load_compose_profiles(repo_root: Path) -> None:
    env_path = repo_root / ".env"
    values = parse_env_file(env_path) if env_path.is_file() else {}
    profiles = values.get("COMPOSE_PROFILES", "")
    # Also support enabling just the profile on an existing installation without rewriting .env.
    for profile in parse_compose_profiles(profiles):
        if profile in LOCAL_ENDPOINTS:
            key = f"AUREA_{profile.upper()}_ENDPOINT"
            if not (os.getenv(key) or values.get(key)):
                os.environ[key] = LOCAL_ENDPOINTS[profile]
    if profiles:
        os.environ["COMPOSE_PROFILES"] = profiles
    else:
        os.environ.pop("COMPOSE_PROFILES", None)


def _configure_plain_output(enabled: bool) -> None:
    if not enabled:
        return
    os.environ["COMPOSE_ANSI"] = "never"
    os.environ["COMPOSE_PROGRESS"] = "plain"
    os.environ["COMPOSE_STATUS_STDOUT"] = "1"


def _print_profiles() -> None:
    print(f"  profiles: {os.environ.get('COMPOSE_PROFILES') or 'core'}")


def _registries_from_images() -> list[str]:
    from .image_refs import image_registry

    try:
        completed = subprocess.run(
            ["docker", "compose", "config", "--images"],
            cwd=REPO_ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode:
        return []
    return sorted({host for image in completed.stdout.splitlines() if (host := image_registry(image))})


def _registry_auth_failed(output: str) -> bool:
    from .docker_images import classify_docker_error
    return classify_docker_error(output) in {"authentication", "access denied"}


def _print_registry_auth_hint() -> None:
    from .docker_images import docker_auth_context
    print("If this is a private registry authentication issue, try:", file=sys.stderr)
    registries = _registries_from_images()
    if registries:
        for host in registries:
            print(f"  docker login {host}", file=sys.stderr)
    else:
        print("  docker login <registry from effective Compose image>", file=sys.stderr)
    for detail in docker_auth_context():
        print(detail, file=sys.stderr)
