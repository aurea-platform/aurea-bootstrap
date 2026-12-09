from __future__ import annotations

import hmac
import json
import subprocess
from pathlib import Path
import os
import re
import sys
from urllib.parse import quote

from .checks import (
    CheckResult,
    check_docker_compose,
    check_docker_daemon,
    check_executable,
    check_file,
    check_port_available,
    check_python,
    check_questionary,
    check_rich,
    check_repo_shape,
    fail,
    info,
    ok,
    warn,
)
from .compose_services import classify_override_services, find_compose_service_definitions_file, find_compose_services_file
from .compose_vars import classify_variables, find_compose_variables, validate_required_variables
from .docker_gid import DOCKER_GID, DOCKER_SOCK
from .env_file import parse_env_file
from .secrets import APPLICATION_KEYS, ENCRYPTION_KEYS, ENCRYPTION_KEY_RECOVERY_HINT, encryption_key_init_hint
from .engine_credentials import ENGINE_GRANTS_MASTER_KEY, ENGINE_GRANTS_MASTER_KEY_ID, ENGINE_GRANTS_CONTAINER_MASTER_KEY, ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID, ENGINE_GRANTS_CONTAINER_ENGINE_CLIENT_ID, EngineCredentialsKeyError, engine_grants_master_key, is_valid_dashboard_origin
from .env_contract import is_known_env_variable
from .env_override import shell_env_override_warning_lines, shell_env_overrides
from .env_validate import DOCTOR_WARNING_ONLY_REQUIRED, validate_env_files
from .init_env import AUREA_PROXY_HTTP_PORT_DEFAULT, is_project_identifier
from .keycloak_bootstrap import (
    DEFAULT_KEYCLOAK_LOGIN_THEME,
    LEGACY_KEYCLOAK_LOGIN_THEME,
    KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR,
    SERVICE_ACCOUNT_ROLE_MAPPINGS,
    ADMIN_API_CLIENTS,
    ADMIN_API_SCOPE,
    required_admin_api_scope,
    AUREA_USER_PROFILE_ATTRIBUTES,
    AUREA_USER_PROFILE_LOCALIZATION,
    KeycloakAdminClient,
    KeycloakBootstrapError,
    KeycloakTlsTrustError,
    UrllibHttpClient,
    USER_PROFILE_ADMIN_PERMISSION,
    confidential_client_mapper_payloads,
    dashboards_audience_mapper_payload,
    engine_keycloak_client_id,
    expected_keycloak_realm_settings,
    find_client,
    get_admin_token,
    keycloak_connection_error_details,
    public_client_mapper_payloads,
    resolve_keycloak_url,
)
from .postgres_bootstrap import ADMIN_PASSWORD_FALLBACK, ENGINE_MESSAGE_QUEUE_CONFIG_QUERY, KEYCLOAK_FDW_READY_SQL, KEYCLOAK_FDW_SERVICES, MIN_POSTGRES_VERSION_NUM, BootstrapError, _managed_postgres_ready, _managed_postgres_status, decode_engine_message_queue_config, engine_message_queue_mismatches, run_psql
from .postgres_config import DATABASE_SERVICES, PostgresConfigError, PostgresConnection, PostgresPlan, build_postgres_plan, liquibase_connection_for_service, parse_compose_profiles, parse_jdbc_postgres_url
from .process import REPO_ROOT, run_command
from .redaction import secret_values
from .release_manager_filesystem import RELEASE_MANAGER_SERVICE, read_release_manager_uid
from .self_install import DEFAULT_LINK, command_resolves_to_target, path_contains_directory, select_install_link_path
from .cli_ui import CliConsole, display_details, plain_status
from .targets import read_active_target
from .webdav_diagnostics import check_webdav
from .docker_images import DockerImageError, check_required_images, classify_docker_error, docker_failure_details, installation_stage


SELF_MANAGED_RELOAD_SERVICES = (RELEASE_MANAGER_SERVICE, "aurea-proxy")
DOCTOR_POSTGRES_SERVICES = DATABASE_SERVICES
COMPOSE_OVERRIDE_FILENAMES = (
    ".override-compose.yaml",
    ".override-compose.yml",
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
    "override-compose.yaml",
    "override-compose.yml",
)
BASE_KEYCLOAK_CLIENTS = {
    "aurea-admin": "ADMIN_CLIENT_SECRET",
    "aurea-dashboards": "DASHBOARDS_CLIENT_SECRET",
    "aurea-engine": "ENGINE_CLIENT_SECRET",
    "aurea-features": "FEATURES_CLIENT_SECRET",
    "aurea-modeler": "MODELER_CLIENT_SECRET",
    "aurea-process-engine": "TASKS_CLIENT_SECRET",
}
BASE_RABBITMQ_CONSUMERS = {"aurea-admin", "aurea-dashboards", "aurea-features", "aurea-modeler", "aurea-engine", "aurea-process-engine"}


def run_doctor(verbose: bool = False, color: str = "auto") -> int:
    env_path = REPO_ROOT / ".env"
    console = CliConsole(color=color, secrets=secret_values(parse_env_file(env_path)) if env_path.exists() else ())
    console.header(
        "Aurea Doctor",
        [
            "Environment diagnostics",
            f"Repository: {REPO_ROOT}",
            f"Python: {sys.executable}",
        ],
    )
    readiness: list[CheckResult] = []
    stage = "unknown"
    try:
        stage = installation_stage(REPO_ROOT)
        check_required_images(REPO_ROOT, refresh=True)
        readiness.append(ok("Required Docker image manifests accessible",
                            inline_detail="registry metadata verified; no image layers downloaded"))
    except DockerImageError as exc:
        readiness.append(fail("Installation readiness could not be verified", [str(exc)]))
    runtime = stage == "runtime"
    images_ready = not any(result.failed for result in readiness)
    first_install = stage == "first-install" and images_ready
    readiness.append(info("Diagnostic stage", inline_detail=stage))
    section_specs = [
        (
            "Prerequisites",
            lambda: [
                check_python(),
                check_executable("docker", "Docker CLI"),
                check_docker_compose(),
                check_docker_daemon(),
                check_executable("git", "Git"),
                check_rich(),
                check_questionary(),
            ],
        ),
        (
            "Repository",
            lambda: [
                check_repo_shape(),
                check_file(REPO_ROOT / "aurea", "aurea"),
                _check_aurea_command(REPO_ROOT),
                check_file(REPO_ROOT / "installer", "installer/"),
                _check_repo_writable(REPO_ROOT),
            ]
            + _check_release_manager_repo_permissions(REPO_ROOT)
            + _check_release_manager_monitoring_mounts(REPO_ROOT / "compose.yaml"),
        ),
        (
            "Configuration",
            lambda: [
                check_file(REPO_ROOT / ".env", ".env", hint="Create local .env before starting the environment."),
                check_file(REPO_ROOT / "compose.yaml", "compose.yaml", hint="Run aurea target use <target> to generate compose.yaml."),
                check_file(REPO_ROOT / "current-release", "current-release", hint="Run aurea target use <target> to select a target."),
            ]
            + _check_generated_compose_freshness(REPO_ROOT)
            + _check_self_managed_service_images(REPO_ROOT)
            + _check_env_validation(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", verbose)
            + _check_engine_credentials_grants(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", REPO_ROOT,
                                               live=runtime and images_ready, first_install=first_install)
            + _check_obsolete_env_variables(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", REPO_ROOT)
            + _check_rabbitmq_services(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", REPO_ROOT, live=False)
            + _check_env_format(REPO_ROOT / ".env")
            + _check_bootstrap_root_env(REPO_ROOT / ".env", REPO_ROOT)
            + _check_public_proxy_env(REPO_ROOT / ".env")
            + _check_shell_env_overrides(REPO_ROOT / ".env")
            + _check_docker_gid(REPO_ROOT / ".env")
            + _check_managed_postgres_admin_password(REPO_ROOT / ".env")
            + _check_managed_postgres_data_volume(REPO_ROOT / ".env")
            + _check_keycloak_admin_password_note(REPO_ROOT / ".env")
            + _check_keycloak_tls_policy()
            + (_check_keycloak_client_configuration(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", REPO_ROOT, live=False)
               if not (runtime and images_ready) else []),
        ),
        ("Installation readiness", lambda: readiness),
        (
            "WebDAV",
            lambda: check_webdav(env_path) if runtime else [
                info("WebDAV checks not executed", ["Deferred until installation starts."], first_install_deferred=True),
            ],
        ),
        (
            "Runtime",
            lambda: (_check_keycloak_configuration(REPO_ROOT / ".env")
                     + _check_keycloak_client_configuration(REPO_ROOT / ".env", REPO_ROOT / "compose.yaml", REPO_ROOT))
            if runtime and images_ready else [
                info("Runtime checks deferred until after installation", inline_detail="Rerun aurea doctor after installation.")
                if first_install else info("Runtime checks not executed", ["See installation readiness checks."]),
            ],
        ),
        (
            "PostgreSQL",
            lambda: _check_postgres(REPO_ROOT / ".env", REPO_ROOT, live=images_ready and stage != "unknown", first_install=stage == "first-install"),
        ),
        (
            "Ports and Overrides",
            lambda: _check_ports(REPO_ROOT / "compose.yaml", REPO_ROOT / ".env") + _check_overrides(REPO_ROOT / "compose.yaml"),
        ),
    ]

    results: list[CheckResult] = []
    for title, collect_results in section_specs:
        section_results = collect_results()
        results.extend(section_results)
        if _print_doctor_section(console, section_results, verbose=verbose, first_install=first_install, title=title):
            print()

    failures = [result for result in results if result.failed]
    warnings = [result for result in results if result.status == "WARN"]
    console.print_summary(results)
    if not verbose:
        print("Use aurea doctor --verbose for details and additional INFO results.")
    print()
    if failures:
        console.print_error(f"Doctor completed with {len(failures)} critical issue(s).")
        return 1
    if warnings:
        console.print_warning("Doctor completed without critical issues.", [f"Review {len(warnings)} warning(s) above."])
    else:
        console.print_success_block("Doctor completed without critical issues.")
    return 0


def _print_doctor_section(console: CliConsole, results: list[CheckResult], *, verbose: bool,
                          first_install: bool = False, title: str | None = None) -> bool:
    # Filter presentation only: the summary always uses the original results.
    # Known first-install deferrals are represented by the single Runtime INFO.
    visible = results if verbose else [
        result for result in results
        if result.status != "INFO" or not (
            result.verbose_only or (first_install and result.first_install_deferred)
        )
    ]
    if not visible and not verbose:
        return False
    if title is not None:
        console.section(title)
    # Keep errors and warnings prominent, and all successful checks visible.
    ordered = visible if verbose else sorted(visible, key=lambda result: {"FAIL": 0, "WARN": 1}.get(result.status, 2))
    for result in ordered:
        # INFO without an explicit short form retains its explanatory details.
        compact = not verbose and (result.status == "OK" or (result.status == "INFO" and bool(result.inline_detail)))
        console.print_check(result, compact=compact)
    return True


def _check_aurea_command(repo_root: Path) -> CheckResult:
    target = (repo_root / "aurea").resolve()
    command_path, _matches = command_resolves_to_target(target)
    if command_path is None:
        return warn("aurea command is not available in PATH", _aurea_command_missing_details(target))

    result = _run_local_command(["aurea", "--help"], repo_root, timeout=15)
    if result.returncode == 0:
        return ok("aurea command can be invoked", inline_detail=str(command_path))

    return warn(
        "aurea command invocation failed",
        [
            f"Command: {command_path} --help",
            f"Exit code: {result.returncode}",
        ]
        + _command_output_lines(result.stdout, result.stderr)[:10]
        + [
            "Suggested fix:",
            "  ./aurea self install",
            "Then rerun:",
            "  aurea doctor",
        ],
    )


def _aurea_command_missing_details(target: Path) -> list[str]:
    details = [
        "Command `aurea` was not found in the current PATH.",
        f"Expected wrapper: {target}",
    ]
    if DEFAULT_LINK.exists() or DEFAULT_LINK.is_symlink():
        if not path_contains_directory(DEFAULT_LINK.parent):
            details.append(f"Existing link path is outside PATH: {DEFAULT_LINK}")
        else:
            details.append(f"Existing link path: {DEFAULT_LINK}")
    details.extend([
        "Suggested fix:",
        "  ./aurea self install",
    ])
    selected_link = select_install_link_path()
    if selected_link != DEFAULT_LINK or not path_contains_directory(DEFAULT_LINK.parent):
        details.extend([
            "Manual alternative:",
            f"  sudo ln -sfn {target} {selected_link}",
        ])
    if not path_contains_directory(DEFAULT_LINK.parent):
        details.extend([
            "Alternative if you want to keep /usr/local/bin:",
            f'  export PATH="{DEFAULT_LINK.parent}:$PATH"',
            "Add the same PATH update to the shell profile used by the server/user.",
        ])
    return details


def _check_ports(compose_path: Path, env_path: Path | None = None) -> list[CheckResult]:
    if not compose_path.exists():
        return [warn("Port checks skipped", ["compose.yaml does not exist."])]

    try:
        ports = _effective_compose_host_ports(compose_path, env_path)
    except RuntimeError as exc:
        return [warn("Port checks unavailable", [str(exc)])]
    if not ports:
        return [info("No host ports are published by the active Compose configuration")]

    running_compose = _compose_has_running_services(compose_path)
    return [check_port_available(port, running_compose=running_compose) for port in sorted(ports)]


def _effective_compose_host_ports(compose_path: Path, env_path: Path | None = None) -> set[int]:
    command = ["docker", "compose"]
    if env_path is not None and env_path.exists():
        command.extend(["--env-file", str(env_path)])
    command.extend(["-f", str(compose_path), "config", "--format", "json"])

    try:
        completed = subprocess.run(
            command,
            cwd=compose_path.parent,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not render the active Compose configuration: {exc}") from exc

    if completed.returncode != 0:
        details = [line.strip() for line in completed.stderr.splitlines() if line.strip()]
        message = details[0] if details else f"docker compose config failed with exit code {completed.returncode}."
        raise RuntimeError(f"Could not render the active Compose configuration: {message}")

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Docker Compose returned invalid JSON for the active configuration.") from exc

    services = payload.get("services") if isinstance(payload, dict) else None
    if not isinstance(services, dict):
        raise RuntimeError("Docker Compose JSON does not contain a services object.")

    ports: set[int] = set()
    for service in services.values():
        if not isinstance(service, dict):
            continue
        for item in service.get("ports") or []:
            if not isinstance(item, dict):
                continue
            published = item.get("published")
            if isinstance(published, int):
                port = published
            elif isinstance(published, str) and published.isdigit():
                port = int(published)
            else:
                continue
            if 0 < port <= 65535:
                ports.add(port)
    return ports


def _check_repo_writable(repo_root: Path) -> CheckResult:
    not_writable = _repo_update_permission_problem_paths(repo_root)
    if not not_writable:
        return ok("Repository is writable by current user")

    details = [
        "Repository is not writable by current user.",
        "This often happens when the repository was cloned or updated with sudo/root.",
        "Git updates may fail with errors like `unable to unlink old ...: Permission denied`.",
        "Suggested fix:",
        "  sudo chown -R \"$USER:$USER\" .",
        "Alternative if the primary group is not named like the user:",
        "  sudo chown -R \"$(id -u):$(id -g)\" .",
        _format_problem_path_summary("Not writable", not_writable, repo_root),
    ]
    return warn("Repository write permission issue", details)


def _repo_update_permission_problem_paths(repo_root: Path, limit: int = 25) -> list[Path]:
    problems: list[Path] = []
    for path in _iter_repo_permission_paths(repo_root):
        required = _repo_update_required_access(path)
        if required and not _has_access(path, required):
            problems.append(path)
            if len(problems) >= limit:
                break
    return problems


def _repo_update_required_access(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_dir():
            return os.R_OK | os.W_OK | os.X_OK
    except OSError:
        return os.R_OK
    return os.R_OK


def _iter_repo_permission_paths(repo_root: Path):
    yield repo_root
    for root, dirs, files in os.walk(repo_root, topdown=True, followlinks=False):
        current = Path(root)
        dirs[:] = [name for name in dirs if not _skip_repo_permission_path(current / name, repo_root)]
        for name in dirs:
            yield current / name
        for name in files:
            path = current / name
            if not _skip_repo_permission_path(path, repo_root):
                yield path


def _skip_repo_permission_path(path: Path, repo_root: Path) -> bool:
    try:
        parts = path.relative_to(repo_root).parts
    except ValueError:
        return False
    if _is_git_object_file(parts, path):
        return True
    return any(part in {".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".venv", "venv"} for part in parts)


def _is_git_object_file(parts: tuple[str, ...], path: Path) -> bool:
    return len(parts) >= 3 and parts[0] == ".git" and parts[1] == "objects" and path.is_file()


def _has_access(path: Path, mode: int) -> bool:
    try:
        return os.access(path, mode)
    except OSError:
        return False


def _check_release_manager_repo_permissions(repo_root: Path) -> list[CheckResult]:
    compose_path = repo_root / "compose.yaml"
    if not _release_manager_service_declared(compose_path):
        return []

    running = _release_manager_service_running(repo_root)
    if running is None:
        return [
            warn(
                "Release-manager repository permission check skipped",
                [
                    "Could not inspect docker compose state for aurea-release-manager.",
                    "Host-side repository permissions were still checked above.",
                ],
            )
        ]
    if not running:
        return [
            info(
                "Release-manager repository permission check skipped",
                ["aurea-release-manager is not running. Start it and rerun `aurea doctor` to verify container-side write permissions."],
                first_install_deferred=True,
            )
        ]

    result = _run_release_manager_repo_permission_probe(repo_root)
    if result.returncode == 0:
        return [ok("Release-manager can update repository files")]

    output_lines = _command_output_lines(result.stdout, result.stderr)
    uid = read_release_manager_uid(repo_root)
    details = [
        "aurea-release-manager does not have the repository access needed for safe update operations.",
        "This may break target changes or updates executed from the portal/API.",
    ]
    details.extend(output_lines[:10])
    details.extend(_release_manager_permission_fix_lines(uid))
    return [warn("Release-manager repository access issue", details)]


def _release_manager_service_declared(compose_path: Path) -> bool:
    if not compose_path.exists():
        return False
    try:
        return RELEASE_MANAGER_SERVICE in compose_path.read_text(encoding="utf-8")
    except OSError:
        return False


def _check_release_manager_monitoring_mounts(compose_path: Path) -> list[CheckResult]:
    if not compose_path.exists():
        return []
    try:
        text = compose_path.read_text(encoding="utf-8")
    except OSError:
        return [warn("Release-manager host monitoring check skipped", ["Could not read compose.yaml."])]
    if RELEASE_MANAGER_SERVICE not in text:
        return []
    required = ("/host/proc", "/host/sys", "/host/root")
    missing = [mount for mount in required if mount not in text]
    if missing:
        return [warn("Release-manager host monitoring mounts are incomplete", [
            "Missing mount target(s): " + ", ".join(missing),
            "Host CPU, RAM and disk metrics may be unavailable.",
            "Regenerate compose.yaml with the current Aurea target and rerun `aurea doctor`.",
        ])]
    return [ok("Release-manager host monitoring mounts are configured")]
def _release_manager_service_running(repo_root: Path) -> bool | None:
    result = _run_local_command(
        ["docker", "compose", "ps", "--status", "running", "--services", RELEASE_MANAGER_SERVICE],
        repo_root,
        timeout=20,
    )
    if result.returncode != 0:
        return None
    return RELEASE_MANAGER_SERVICE in {line.strip() for line in result.stdout.splitlines()}


def _run_release_manager_repo_permission_probe(repo_root: Path) -> subprocess.CompletedProcess[str]:
    return _run_local_command(["docker", "compose", "exec", "-T", RELEASE_MANAGER_SERVICE, "python3", "-c", _release_manager_repo_permission_probe_script()], repo_root, timeout=120)


def _release_manager_repo_permission_probe_script() -> str:
    return r"""
import os
import sys
from pathlib import Path

root = Path(os.environ.get("AUREA_BOOTSTRAP_ROOT", "/opt/aurea")).resolve()
excluded = {".pytest_cache", "__pycache__", ".mypy_cache", ".ruff_cache", ".venv", "venv"}
problems = []

def skip(path: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    if len(rel.parts) >= 3 and rel.parts[0] == ".git" and rel.parts[1] == "objects" and path.is_file():
        return True
    return any(part in excluded for part in rel.parts)

def record(path: Path) -> None:
    try:
        rel = "." if path == root else str(path.relative_to(root))
    except ValueError:
        rel = str(path)
    if path.is_dir():
        rel += "/"
    problems.append(rel)

def required_access(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_dir():
            return os.R_OK | os.W_OK | os.X_OK
    except OSError:
        return os.R_OK
    return os.R_OK

def has_required_access(path: Path) -> bool:
    mode = required_access(path)
    if not mode:
        return True
    try:
        return os.access(path, mode)
    except OSError:
        return False

if not root.exists():
    print(f"Bootstrap root does not exist in release-manager container: {root}")
    sys.exit(2)

if not has_required_access(root):
    record(root)

for current_root, dirs, files in os.walk(root, topdown=True, followlinks=False):
    current = Path(current_root)
    dirs[:] = [name for name in dirs if not skip(current / name)]
    for name in dirs:
        path = current / name
        if not has_required_access(path):
            record(path)
    for name in files:
        path = current / name
        if skip(path):
            continue
        if not has_required_access(path):
            record(path)
    if len(problems) >= 25:
        break

if problems:
    print(f"Not accessible/updatable by release-manager user: {len(problems)} sample path(s)")
    for path in problems[:25]:
        print(f"  {path}")
    sys.exit(1)

print("Repository paths required for updates are accessible by release-manager user.")
""".strip()


def _run_local_command(command: list[str], repo_root: Path, timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=repo_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(command, 124, exc.stdout or "", exc.stderr or "")
    except OSError as exc:
        return subprocess.CompletedProcess(command, 1, "", str(exc))


def _release_manager_permission_fix_lines(uid: str | None) -> list[str]:
    uid_value = uid if uid is not None else f"$(docker compose exec -T {RELEASE_MANAGER_SERVICE} id -u)"
    return [
        "Suggested fix:",
        "  sudo chown -R \"$USER:$USER\" .",
        "Then reapply release-manager ACLs:",
        f"  rm_uid={uid_value}",
        "  sudo setfacl -R -m u:$rm_uid:rwX,u:$(id -u):rwX .",
        "  sudo find . -type d -exec setfacl -m d:u:$rm_uid:rwX,d:u:$(id -u):rwX {} +",
    ]


def _command_output_lines(stdout: str, stderr: str) -> list[str]:
    return [line.strip() for line in (stdout + "\n" + stderr).splitlines() if line.strip()]


def _format_problem_path_summary(label: str, paths: list[Path], repo_root: Path) -> str:
    rendered = ", ".join(_display_path(path, repo_root) for path in paths[:10])
    if len(paths) > 10:
        rendered += f", ... (+{len(paths) - 10} more)"
    return f"{label}: {rendered}"


def _check_generated_compose_freshness(repo_root: Path) -> list[CheckResult]:
    compose_path = repo_root / "compose.yaml"
    current_target = repo_root / "current-release"
    manifest_path = current_target / "manifest.yaml"
    images_path = current_target / "images.env"
    if not compose_path.exists() or not manifest_path.exists():
        return []

    source_paths = [manifest_path]
    if images_path.exists():
        source_paths.append(images_path)
    bundle = _manifest_value(manifest_path, "compose_bundle")
    if bundle:
        source_paths.append(repo_root / "compose-bundles" / bundle / "compose.yaml")

    try:
        compose_mtime = compose_path.stat().st_mtime
        stale = any(path.exists() and path.stat().st_mtime > compose_mtime for path in source_paths)
    except OSError:
        return []
    if not stale:
        return []
    return [warn("Generated compose.yaml may be stale", ["Run:", "  aurea target refresh"])]


def _manifest_value(manifest_path: Path, key: str) -> str:
    try:
        lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    prefix = f"{key}:"
    for line in lines:
        if line.startswith(prefix):
            value = line[len(prefix):].strip().split(" #", 1)[0].strip()
            return value.strip("'\"")
    return ""


def _check_self_managed_service_images(repo_root: Path) -> list[CheckResult]:
    compose_path = repo_root / "compose.yaml"
    if not compose_path.exists():
        return []

    declared_services = _declared_self_managed_reload_services(compose_path)
    if not declared_services:
        return []

    image_refs, config_details = _compose_config_image_refs(repo_root, declared_services)
    if config_details:
        return [warn("Self-managed service image check skipped", config_details)]

    results: list[CheckResult] = []
    for service in declared_services:
        image_ref = image_refs.get(service, "")
        if not image_ref:
            results.append(info(f"{service} image check skipped", ["No image is configured for this service in docker compose config."]))
            continue
        results.append(_check_service_uses_current_local_image(repo_root, service, image_ref))
    return results


def _declared_self_managed_reload_services(compose_path: Path) -> list[str]:
    try:
        declared = set(find_compose_services_file(compose_path))
    except OSError:
        return []
    return [service for service in SELF_MANAGED_RELOAD_SERVICES if service in declared]


def _compose_config_image_refs(repo_root: Path, services: list[str]) -> tuple[dict[str, str], list[str]]:
    result = _run_local_command(["docker", "compose", "config", "--format", "json"], repo_root, timeout=30)
    if result.returncode != 0:
        return {}, ["Could not render docker compose config."] + _command_output_lines(result.stdout, result.stderr)[:10]

    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return {}, [f"Could not parse docker compose config JSON: {exc}"]

    compose_services = config.get("services")
    if not isinstance(compose_services, dict):
        return {}, ["docker compose config JSON does not contain a services object."]

    image_refs: dict[str, str] = {}
    for service in services:
        service_config = compose_services.get(service)
        if isinstance(service_config, dict):
            image = service_config.get("image")
            if isinstance(image, str):
                image_refs[service] = image.strip()
    return image_refs, []


def _check_service_uses_current_local_image(repo_root: Path, service: str, image_ref: str) -> CheckResult:
    container_ids_result = _run_local_command(["docker", "compose", "ps", "-q", service], repo_root, timeout=20)
    if container_ids_result.returncode != 0:
        return warn(
            f"{service} image check skipped",
            ["Could not inspect docker compose containers for this service."] + _command_output_lines(container_ids_result.stdout, container_ids_result.stderr)[:10],
        )

    container_ids = [line.strip() for line in container_ids_result.stdout.splitlines() if line.strip()]
    if not container_ids:
        return info(
            f"{service} image check skipped",
            [
                f"{service} is not running.",
                "Start it and rerun aurea doctor to verify whether it uses the current local image.",
            ],
            first_install_deferred=True,
        )

    running_image_ids_result = _run_local_command(["docker", "inspect", "--format", "{{.Image}}", *container_ids], repo_root, timeout=20)
    if running_image_ids_result.returncode != 0:
        return warn(
            f"{service} image check skipped",
            ["Could not inspect running container image ID."] + _command_output_lines(running_image_ids_result.stdout, running_image_ids_result.stderr)[:10],
        )
    running_image_ids = {line.strip() for line in running_image_ids_result.stdout.splitlines() if line.strip()}
    if not running_image_ids:
        return warn(f"{service} image check skipped", ["docker inspect did not return a running container image ID."])

    local_image_id_result = _run_local_command(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], repo_root, timeout=20)
    if local_image_id_result.returncode != 0:
        return warn(
            f"{service} local image is not available",
            [
                f"Configured image: {image_ref}",
                "Could not inspect the configured local image.",
                "Run:",
                f"  docker compose pull {service}",
            ]
            + _command_output_lines(local_image_id_result.stdout, local_image_id_result.stderr)[:10],
        )
    local_image_id = local_image_id_result.stdout.strip().splitlines()[0].strip() if local_image_id_result.stdout.strip() else ""
    if not local_image_id:
        return warn(f"{service} local image check skipped", [f"Configured image: {image_ref}", "docker image inspect did not return an image ID."])

    if running_image_ids == {local_image_id}:
        return ok(f"{service} uses current local image")

    details = [
        f"Configured image: {image_ref}",
        "The running container image differs from the current local image for this tag.",
        f"Running image ID(s): {', '.join(_short_image_id(image_id) for image_id in sorted(running_image_ids))}",
        f"Current local image ID: {_short_image_id(local_image_id)}",
        "Reload this self-managed service to use the pulled image:",
        f"  docker compose up -d {service}",
    ]
    return warn(f"{service} should be reloaded", details)


def _short_image_id(image_id: str) -> str:
    value = image_id.strip()
    if value.startswith("sha256:"):
        return value[:19]
    return value[:12] if len(value) > 12 else value


def _is_writable(path: Path) -> bool:
    try:
        return os.access(path, os.W_OK)
    except OSError:
        return False


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return str(path.relative_to(repo_root)) or "."
    except ValueError:
        return str(path)


def _check_overrides(compose_path: Path) -> list[CheckResult]:
    override_paths = _compose_override_paths(REPO_ROOT)
    existing_overrides = [path for path in override_paths if path.exists()]

    if not existing_overrides:
        return [info("No compose override file found", ["This is fine if no local service overrides are needed."], verbose_only=True)]

    if not compose_path.exists():
        return [warn("Override checks skipped", ["compose.yaml does not exist."])]

    active_services = find_compose_services_file(compose_path)
    results: list[CheckResult] = []

    for override_path in existing_overrides:
        override_services = find_compose_service_definitions_file(override_path)
        classification = classify_override_services(active_services, override_services)
        if classification.existing:
            results.append(ok("Existing compose service overrides detected", [f"{override_path.name}: {len(classification.existing)} services override base compose services."]))
        if classification.custom:
            results.append(ok("Custom compose services detected", [f"{override_path.name}: {len(classification.custom)} custom services define image/build."]))
        if classification.suspicious:
            details = [
                f"{override_path.name} defines service {service}, but active compose.yaml has no such service and the override does not define image/build."
                for service in classification.suspicious
            ]
            details.append("This may be a stale service name or incomplete custom service definition.")
            results.append(warn("Unknown override-only service without image/build", details))
        if not classification.existing and not classification.custom and not classification.suspicious:
            results.append(info("Override file has no active services", inline_detail=override_path.name))

    return results


def _compose_override_paths(repo_root: Path) -> list[Path]:
    return [repo_root / filename for filename in COMPOSE_OVERRIDE_FILENAMES]


def _compose_config_command(
    repo_root: Path,
    compose_path: Path,
    env_path: Path | None = None,
    no_interpolate: bool = False,
) -> list[str]:
    command = ["docker", "compose"]
    if env_path is not None and env_path.exists():
        command.extend(["--env-file", str(env_path)])
    command.extend(["-f", str(compose_path)])
    for path in _compose_override_paths(repo_root):
        if path.exists():
            command.extend(["-f", str(path)])
    command.append("config")
    if no_interpolate:
        command.append("--no-interpolate")
    command.extend(["--format", "json"])
    return command


def _render_compose_config(repo_root: Path, compose_path: Path, env_path: Path | None = None) -> tuple[dict[str, object] | None, list[str]]:
    if not compose_path.exists():
        return None, ["compose.yaml does not exist."]

    result = _run_local_command(_compose_config_command(repo_root, compose_path, env_path), repo_root, timeout=30)
    if result.returncode != 0:
        return None, ["Could not render the effective docker compose configuration."] + _command_output_lines(result.stdout, result.stderr)[:10]
    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return None, [f"Could not parse docker compose config JSON: {exc}"]
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict):
        return None, ["docker compose config JSON does not contain a services object."]
    return config, []


def _engine_grants_environment(value: object) -> dict[str, str]:
    if isinstance(value, dict):
        # Compose null means explicitly unset, not inheritance from the image.
        return {name: str(item) if item is not None else "" for name, item in value.items()}
    if isinstance(value, list):
        return dict(item.split("=", 1) for item in value if isinstance(item, str) and "=" in item)
    return {}


def _engine_grants_metadata(command: list[str], repo_root: Path) -> tuple[list[dict[str, object]] | None, bool]:
    """Return inspected records and whether an image is explicitly absent."""
    # inspect is local metadata only, on Docker and Podman. Never pull an image
    # or print raw output: Config.Env and even failure diagnostics may be secret.
    result = _run_local_command(command, repo_root, timeout=20)
    if result.returncode:
        missing = False
        if command[:3] == ["docker", "image", "inspect"] and result.returncode in (1, 125):
            # Docker reports "No such image/object"; Podman also reports
            # "<image>: image not known". Other failures (including timeout,
            # daemon/permission errors) must not be downgraded to deferred.
            missing = any(
                re.match(r"^(?:error(?: response from daemon)?:\s*)?(?:no such (?:image|object)(?:\s|:|$)|.+:\s*image not known\s*$)",
                         line.strip(), re.IGNORECASE)
                for output in (result.stderr, result.stdout) if isinstance(output, str)
                for line in output.splitlines()
            )
        return None, missing
    try:
        records = json.loads(result.stdout)
    except (ValueError, TypeError):
        return None, False
    if not isinstance(records, list) or not records or not all(isinstance(row, dict) and isinstance(row.get("Config"), dict) for row in records):
        return None, False
    return records, False


def _engine_grants_key_checks(environment: dict[str, str], label: str, expected_key: str | None = None, expected_id: str | None = None) -> list[CheckResult]:
    try:
        key = engine_grants_master_key(environment, variable=ENGINE_GRANTS_CONTAINER_MASTER_KEY)
    except EngineCredentialsKeyError as exc:
        return [fail(f"{label}: invalid engine grants master key", [str(exc), ENCRYPTION_KEY_RECOVERY_HINT])]
    key_id = environment.get(ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID, "engine-key-v1")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", key_id):
        return [fail(f"{label}: invalid engine grants key identifier", ["Restore the original key identifier; changing it does not rotate or recover encrypted keys."])]
    if expected_key is not None and not hmac.compare_digest(key.encode("utf-8"), expected_key.encode("utf-8")):
        return [fail(f"{label}: engine grants master key not propagated", ["The effective key differs from the configured .env/shell or Compose key, or is missing. Restore the intended original key before recreating containers."])]
    if expected_id is not None and key_id != expected_id:
        return [fail(f"{label}: engine grants key identifier differs from deployment", ["Restore the original .env/shell or Compose identifier and ensure every replica uses the same configuration."])]
    if not key:
        return [warn(f"{label}: engine grants master key is not initialized", ["Unrelated engine functions can start; Credentials key/grant operations are unavailable.", *encryption_key_init_hint(ENGINE_GRANTS_MASTER_KEY).splitlines()])]
    if any(any(marker in environment.get(name, "") for marker in ("-Daurea.credentials.grants.masterKey", "-DCREDENTIALS_GRANTS_"))
           for name in ("JAVA_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "CATALINA_OPTS")):
        return [warn(f"{label}: JVM grants key selection not verified", ["A Java system-property override was detected. Environment comparison does not establish the selected JVM key/identifier; verify the original values securely."])]
    verified = "format and propagation" if expected_key is not None else "format"
    return [ok(f"{label}: engine grants key {verified} verified", ["This does not verify decryption of existing database records."], inline_detail="configuration only; decryption not checked")]


def _check_engine_credentials_grants(env_path: Path, compose_path: Path, repo_root: Path, live: bool = True,
                                     first_install: bool = False) -> list[CheckResult]:
    target = read_active_target(repo_root)
    if target is None or target.bundle != "v5" or not env_path.is_file() or not compose_path.is_file():
        return []
    values = parse_env_file(env_path)
    config, _details = _render_compose_config(repo_root, compose_path, env_path)
    if config is None:
        return [warn("Engine grants configuration not verified", ["Effective Compose configuration is unavailable; no repair or image pull was attempted."])]
    service = config["services"].get("aurea-engine")
    profiles = parse_compose_profiles(os.environ.get("COMPOSE_PROFILES", values.get("COMPOSE_PROFILES", "")))
    process = config["services"].get("aurea-process-engine")
    engine_active = isinstance(service, dict) and ("*" in profiles or _compose_service_is_active(service, profiles))
    process_active = isinstance(process, dict) and ("*" in profiles or _compose_service_is_active(process, profiles))
    if not engine_active and process_active:
        return [warn("Engine grants service comparison not verified", ["aurea-engine is missing or inactive in effective Compose; shared key and target client identity cannot be verified. No services were changed."])]
    if not engine_active:
        return [info("Engine grants checks skipped", ["aurea-engine is not active in the selected Compose profiles."], verbose_only=True)]

    source = {ENGINE_GRANTS_MASTER_KEY: os.environ.get(ENGINE_GRANTS_MASTER_KEY, values.get(ENGINE_GRANTS_MASTER_KEY, ""))}
    try:
        expected_key = engine_grants_master_key(source)
    except EngineCredentialsKeyError as exc:
        return [fail("Engine grants deployment key is invalid", [str(exc), ENCRYPTION_KEY_RECOVERY_HINT])]

    environment: dict[str, str] = {}
    image = service.get("image")
    metadata, image_missing = _engine_grants_metadata(["docker", "image", "inspect", image], repo_root) if isinstance(image, str) and image else (None, False)
    if metadata is not None:
        environment.update(_engine_grants_environment(metadata[0]["Config"].get("Env")))
    compose_environment = _engine_grants_environment(service.get("environment"))
    environment.update(compose_environment)
    source_key_id = os.environ.get(ENGINE_GRANTS_MASTER_KEY_ID, values.get(ENGINE_GRANTS_MASTER_KEY_ID))
    results = _engine_grants_key_checks(environment, "Compose", expected_key or None, source_key_id)
    deferred_images: list[str] | None = [] if first_install and not live else None
    engine_image_deferred = deferred_images is not None and image_missing
    if metadata is None:
        if engine_image_deferred:
            deferred_images.append("Engine image defaults")
        else:
            results.append(warn("Engine image defaults not verified", ["The configured image is not locally inspectable. Inherited values are unverified; no image was downloaded."]))

    origin = environment.get("AUREA_DASHBOARD_BASE_URL")
    if origin is None and metadata is None:
        if engine_image_deferred:
            deferred_images.append("Engine Dashboard address inherited from the image")
        else:
            results.append(warn("Engine Dashboard address not verified", ["No Compose override is set and the image defaults are unavailable. Absence of a Compose mapping is not a configuration error."]))
    elif origin is None or not is_valid_dashboard_origin(origin):
        results.append(fail("Engine Dashboard address is invalid", ["AUREA_DASHBOARD_BASE_URL must be an exact HTTP(S) origin without a trailing slash, path, credentials, query or fragment."]))
    else:
        results.append(ok("Engine Dashboard address configured", ["Uses the Compose override or the inspected image default; no Dashboard self-URL setting is required."]))

    expected_client = os.environ.get("ENGINE_CLIENT_ID", values.get("ENGINE_CLIENT_ID", ""))
    engine_client = environment.get("KEYCLOAK_CLIENT_ID", "")
    if not _engine_grants_client_matches(engine_client, expected_client):
        results.append(fail("Engine grants technical client identity not propagated", ["Engine KEYCLOAK_CLIENT_ID must match ENGINE_CLIENT_ID; no identity is inferred from an administrator or process-engine token."]))
    results.extend(_check_process_engine_credentials_grants(config, profiles, environment, expected_client,
                                                           repo_root, compose_path, env_path, live, deferred_images))

    if deferred_images:
        results.append(info("Image-based Engine checks deferred", [
            "The required manifests are accessible, but the following local images are not present before installation. No image was downloaded.",
            "Not yet verified: " + "; ".join(deferred_images) + ".",
            "Rerun aurea doctor after installation.",
        ], inline_detail="; ".join(deferred_images)))
    if not live:
        results.append(info("Engine grants runtime configuration not verified", ["Container checks are deferred until runtime is available."], first_install_deferred=True))
        return results

    command = _compose_config_command(repo_root, compose_path, env_path)[:-3] + ["ps", "-q", "aurea-engine"]
    listed = _run_local_command(command, repo_root, timeout=20)
    ids = listed.stdout.split() if listed.returncode == 0 else []
    if not ids:
        results.append(warn("Engine grants runtime configuration not verified", ["No running engine containers could be inspected; no services were started or recreated."]))
        return results
    containers, _ = _engine_grants_metadata(["docker", "inspect", *ids], repo_root)
    if containers is None or len(containers) != len(ids):
        results.append(warn("Engine grants runtime configuration not verified", ["Container metadata is unavailable; no repair was attempted."]))
        return results

    try:
        desired_key = engine_grants_master_key(environment, variable=ENGINE_GRANTS_CONTAINER_MASTER_KEY)
    except EngineCredentialsKeyError:
        desired_key = expected_key
    key_known = metadata is not None or ENGINE_GRANTS_CONTAINER_MASTER_KEY in compose_environment
    runtime_expected_key = desired_key or expected_key or ("" if key_known else None)
    desired_id = environment.get(ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID, "engine-key-v1" if metadata is not None else source_key_id)
    replica_keys: set[str] = set()
    for index, container in enumerate(containers, 1):
        label = f"Engine replica {index}"
        state = container.get("State")
        if not isinstance(state, dict) or state.get("Running") is not True:
            results.append(warn(f"{label}: runtime configuration not verified", ["The container is not running; it was not started."]))
            continue
        actual = _engine_grants_environment(container["Config"].get("Env"))
        results.extend(_engine_grants_key_checks(actual, label, runtime_expected_key, desired_id))
        if not _engine_grants_client_matches(actual.get("KEYCLOAK_CLIENT_ID"), engine_client):
            results.append(fail(f"{label}: technical client identity differs from Compose", ["Verify ENGINE_CLIENT_ID and engine overrides before recreating affected containers."]))
        try:
            replica_keys.add(engine_grants_master_key(actual, variable=ENGINE_GRANTS_CONTAINER_MASTER_KEY))
        except EngineCredentialsKeyError:
            pass
        actual_origin = actual.get("AUREA_DASHBOARD_BASE_URL", "")
        if not is_valid_dashboard_origin(actual_origin):
            results.append(fail(f"{label}: Dashboard address is invalid", ["Restore a valid AUREA_DASHBOARD_BASE_URL in the engine deployment."]))
        elif origin is not None and actual_origin != origin:
            results.append(fail(f"{label}: Dashboard address differs from Compose/image", ["The container configuration is stale or overridden; verify before recreating the engine."]))
        else:
            results.append(ok(f"{label}: Dashboard address configured"))
    if len(replica_keys) > 1:
        results.append(fail("Engine replicas use different grants master keys", ["Every replica must use the original shared master key. Do not repair by generating another one."]))
    return results


def _engine_grants_client_matches(actual: str | None, expected: str) -> bool:
    return bool(expected and expected.strip() and expected == expected.strip() and len(expected) <= 255
                and not any(ord(char) < 32 or ord(char) == 127 for char in expected) and actual == expected)


def _check_process_engine_credentials_grants(config: dict, profiles: set[str], engine: dict[str, str],
                                             expected_client: str, repo_root: Path, compose_path: Path,
                                             env_path: Path, live: bool,
                                             deferred_images: list[str] | None = None) -> list[CheckResult]:
    """Read-only comparison of both writers/readers of the same encrypted DB records."""
    service = config["services"].get("aurea-process-engine")
    if not isinstance(service, dict):
        return [warn("Process-engine grants configuration not verified", ["aurea-process-engine is missing from effective Compose. Refresh the bundle separately before applying configuration."])]
    if "*" not in profiles and not _compose_service_is_active(service, profiles):
        return [info("Process-engine grants checks skipped", ["aurea-process-engine is not active in the selected Compose profiles."], verbose_only=True)]
    image = service.get("image")
    metadata, image_missing = _engine_grants_metadata(["docker", "image", "inspect", image], repo_root) if isinstance(image, str) and image else (None, False)
    environment = _engine_grants_environment(metadata[0]["Config"].get("Env")) if metadata else {}
    compose_environment = _engine_grants_environment(service.get("environment"))
    environment.update(compose_environment)
    key = engine.get(ENGINE_GRANTS_CONTAINER_MASTER_KEY)
    key_id = engine.get(ENGINE_GRANTS_CONTAINER_MASTER_KEY_ID, "engine-key-v1")
    results = _engine_grants_key_checks(environment, "Process-engine Compose", key, key_id)
    if not _engine_grants_client_matches(environment.get(ENGINE_GRANTS_CONTAINER_ENGINE_CLIENT_ID), expected_client):
        results.append(fail("Process-engine grants target client differs from engine", ["CREDENTIALS_GRANTS_ENGINE_CLIENT_ID must equal ENGINE_CLIENT_ID and engine KEYCLOAK_CLIENT_ID. Do not pass the engine client secret to process-engine."]))
    else:
        results.append(ok("Process-engine grants target client matches engine"))
    if metadata is None:
        if deferred_images is not None and image_missing:
            deferred_images.append("Process-engine image defaults")
        else:
            results.append(warn("Process-engine image defaults not verified", ["The configured image is not locally inspectable; no image was downloaded."]))
    if not live:
        results.append(info("Process-engine grants runtime configuration not verified", ["Container checks are deferred until runtime is available."], first_install_deferred=True))
        return results
    command = _compose_config_command(repo_root, compose_path, env_path)[:-3] + ["ps", "-q", "aurea-process-engine"]
    listed = _run_local_command(command, repo_root, timeout=20)
    ids = listed.stdout.split() if listed.returncode == 0 else []
    containers, _ = _engine_grants_metadata(["docker", "inspect", *ids], repo_root) if ids else (None, False)
    if containers is None or len(containers) != len(ids):
        results.append(warn("Process-engine grants runtime configuration not verified", ["Running container metadata is unavailable; no services were started/recreated and no repair was attempted."]))
        return results
    for index, container in enumerate(containers, 1):
        label = f"Process-engine replica {index}"
        if not isinstance(container.get("State"), dict) or container["State"].get("Running") is not True:
            results.append(warn(f"{label}: runtime configuration not verified", ["The container is not running; it was not started."]))
            continue
        actual = _engine_grants_environment(container["Config"].get("Env"))
        results.extend(_engine_grants_key_checks(actual, label, key, key_id))
        if not _engine_grants_client_matches(actual.get(ENGINE_GRANTS_CONTAINER_ENGINE_CLIENT_ID), expected_client):
            results.append(fail(f"{label}: grants target client differs from engine", ["Verify effective Compose overrides and recreate affected containers separately."]))
    return results


def _check_obsolete_env_variables(env_path: Path, compose_path: Path, repo_root: Path) -> list[CheckResult]:
    if not env_path.exists() or not compose_path.exists():
        return []

    result = _run_local_command(
        _compose_config_command(repo_root, compose_path, env_path, no_interpolate=True),
        repo_root,
        timeout=30,
    )
    if result.returncode != 0:
        return [warn(
            "Obsolete .env variable check unavailable",
            ["Could not render the effective docker compose configuration."]
            + _command_output_lines(result.stdout, result.stderr)[:10],
        )]

    try:
        config = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return [warn("Obsolete .env variable check unavailable", [f"Could not parse docker compose config JSON: {exc}"])]

    env_values = parse_env_file(env_path)
    used_variables: set[str] = set()
    if "COMPOSE_PROFILES" in env_values:
        # Compose consumes this built-in variable to select service profiles.
        used_variables.add("COMPOSE_PROFILES")

    def collect_variables(value: object, parent_key: str = "") -> None:
        if isinstance(value, str):
            used_variables.update(variable.name for variable in find_compose_variables(value))
        elif isinstance(value, dict):
            for key, item in value.items():
                if parent_key == "environment" and item is None and key in env_values:
                    used_variables.add(key)
                collect_variables(item, key)
        elif isinstance(value, list):
            for item in value:
                collect_variables(item, parent_key)

    collect_variables(config)
    obsolete_variables = sorted(name for name in env_values if name not in used_variables and not is_known_env_variable(name))
    if not obsolete_variables:
        return [ok("No obsolete .env variables detected")]

    return [warn(
        f"{len(obsolete_variables)} obsolete .env variable(s) detected",
        [item for name in obsolete_variables for item in (name, f"  Remove: aurea env unset {name}")],
    )]


def _check_env_validation(env_path: Path, compose_path: Path, verbose: bool) -> list[CheckResult]:
    if not env_path.exists() or not compose_path.exists():
        return [info("Environment validation skipped", [".env or compose.yaml does not exist."])]

    result = validate_env_files(env_path, compose_path, warning_only_required=DOCTOR_WARNING_ONLY_REQUIRED)
    checks: list[CheckResult] = []
    if not result.missing:
        details = [f"Required: {', '.join(result.required) if result.required else 'none'}"] if result.ok else []
        checks.append(ok("Required environment variables complete", details,
                         inline_detail=f"{result.set_required}/{len(result.required)} set"))
    else:
        details = [f"Missing required variables: {', '.join(result.missing)}"] + _missing_environment_repair_details(result.missing)
        if verbose:
            details.extend([f"[FAIL] {name}" for name in result.missing])
        checks.append(fail("Required environment variables missing", details))

    for issue in result.validation_errors:
        details = [issue.message]
        if issue.hint:
            details.extend(issue.hint.splitlines())
        checks.append(fail(f"Invalid {issue.variable}", details))

    optional_detail = f"{result.set_optional} optional variables explicitly set; {len(result.optional)} covered by value or default."
    checks.append(ok("Optional environment variables available", [optional_detail]))

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(os.environ.get("COMPOSE_PROFILES", env_values.get("COMPOSE_PROFILES", "")))
    for name in APPLICATION_KEYS:
        if name not in result.optional or env_values.get(name):
            continue
        if name == "MODELER_ENCRYPTION_KEY" and not {"bpmn", "*"}.intersection(profiles):
            continue
        if os.environ.get(name):
            checks.append(warn(f"{name} is not persisted in .env", ["Persist the effective original key securely; do not generate a replacement."]))
        else:
            checks.append(warn(f"{name} is missing", encryption_key_init_hint(name).splitlines()))

    checks.extend(_check_override_environment(env_path, compose_path.parent))
    return checks


def _missing_environment_repair_details(missing: list[str]) -> list[str]:
    key_details = [line for name in missing if name in ENCRYPTION_KEYS
                   for line in encryption_key_init_hint(name).splitlines()]
    missing = [name for name in missing if name not in ENCRYPTION_KEYS]
    if not missing:
        return key_details
    repairable_services = ("admin", "dashboards", "engine", "features", "keycloak", "modeler")
    missing_service = next(
        (service for service in repairable_services if any(name.startswith(f"{service.upper()}_") for name in missing)),
        None,
    )
    if missing_service is not None:
        details = [
            f"Add only the missing {missing_service} values without replacing .env:",
            f"  aurea env repair {missing_service}",
        ]
        if missing_service == "features":
            details.extend([
                "With maintenance access, run:",
                "  aurea db create features",
                "Without maintenance access, use this operator/DBA sequence:",
                "  aurea target refresh",
                "  aurea db create features --sql > aurea-features-provisioning.sql",
                "  scp aurea-features-provisioning.sql <db-admin>@<db-host>:/tmp/aurea-features-provisioning.sql",
                "DBA executes on the database server:",
                "  sudo -u postgres psql -d postgres -v ON_ERROR_STOP=1 -f /tmp/aurea-features-provisioning.sql",
                "Before execution, verify that FEATURES_DATABASE_USERNAME/PASSWORD match the existing features role; the SQL may update its password.",
                "Then verify and start only the new service:",
                "  aurea env validate",
                "  aurea doctor",
                 "  aurea install",
            ])
        else:
            details.extend([
                "Then verify the environment and retry:",
                "  aurea env validate",
                "  aurea install",
            ])
        return key_details + details
    return key_details + [
        "Add the missing values with aurea env set <NAME> <VALUE>.",
        "Then verify the environment and retry:",
        "  aurea env validate",
        "  aurea install",
    ]


def _check_override_environment(env_path: Path, repo_root: Path) -> list[CheckResult]:
    env_values = parse_env_file(env_path)
    results: list[CheckResult] = []
    for override_path in _compose_override_paths(repo_root):
        if not override_path.exists():
            continue
        variables = find_compose_variables(override_path.read_text(encoding="utf-8"))
        required, _optional = classify_variables(variables)
        missing = validate_required_variables(required, env_values)
        if missing:
            results.append(
                fail(
                    "Override environment variables missing",
                    [f"File: {override_path.name}", "Missing: " + ", ".join(missing), "Set the variables in .env or remove the override block."],
                )
            )
        else:
            results.append(ok("Override environment variables complete", [override_path.name]))
    return results


def _check_rabbitmq_services(env_path: Path, compose_path: Path, repo_root: Path, live: bool = True) -> list[CheckResult]:
    """Verify RabbitMQ settings reach the broker and active consumers."""
    if not env_path.exists() or not compose_path.exists():
        return []

    env_values = parse_env_file(env_path)
    config, config_details = _render_compose_config(repo_root, compose_path, env_path)
    if config is None:
        return [warn("RabbitMQ service environment check skipped", config_details)]

    services = config["services"]
    assert isinstance(services, dict)
    rabbit = services.get("aurea-rabbitmq")
    results: list[CheckResult] = []
    if not isinstance(rabbit, dict):
        results.append(info("RabbitMQ broker checks skipped", ["aurea-rabbitmq is not present in the effective Compose configuration."]))
    else:
        broker_environment = rabbit.get("environment", {})
        broker_environment = broker_environment if isinstance(broker_environment, dict) else {}
        broker_mapping = {
            "RABBITMQ_DEFAULT_USER": "AUREA_RABBITMQ_USERNAME",
            "RABBITMQ_DEFAULT_PASS": "AUREA_RABBITMQ_PASSWORD",
            "RABBITMQ_DEFAULT_VHOST": "AUREA_RABBITMQ_VHOST",
        }
        defaults = {
            "AUREA_RABBITMQ_USERNAME": "aurea",
            "AUREA_RABBITMQ_VHOST": "aurea",
        }
        missing = [
            env_name
            for compose_name, env_name in broker_mapping.items()
            if not env_values.get(env_name) and env_name not in defaults
        ]
        mismatched = [
            compose_name
            for compose_name, env_name in broker_mapping.items()
            if broker_environment.get(compose_name) != (env_values.get(env_name) or defaults.get(env_name, ""))
        ]
        if missing or mismatched:
            details = []
            if missing:
                details.append("Missing in .env: " + ", ".join(missing))
            if mismatched:
                details.append("Broker settings do not match .env: " + ", ".join(mismatched))
            details.extend(["Run:", "  aurea target refresh", "Then recreate RabbitMQ and affected consumers."])
            results.append(warn("RabbitMQ broker settings do not match .env", details))
        else:
            details = ["RABBITMQ_DEFAULT_USER and RABBITMQ_DEFAULT_VHOST use Compose defaults when not set in .env: aurea."]
            results.append(ok("RabbitMQ broker settings match .env/defaults", details))

    consumer_mismatches: list[str] = []
    consumer_missing: list[str] = []
    compose_sources = [compose_path.read_text(encoding="utf-8")]
    compose_sources.extend(path.read_text(encoding="utf-8") for path in _compose_override_paths(repo_root) if path.exists())
    rabbit_consumer_configuration_exists = "RABBITMQ_PASSWORD" in "\n".join(compose_sources)
    if rabbit_consumer_configuration_exists:
        for service_name in ("aurea-admin", "aurea-dashboards", "aurea-features", "aurea-modeler"):
            service_config = services.get(service_name)
            if not isinstance(service_config, dict) or not _compose_service_is_active(service_config, parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))):
                continue
            environment = service_config.get("environment", {})
            if not isinstance(environment, dict) or "RABBITMQ_PASSWORD" not in environment:
                consumer_missing.append(f"{service_name}:RABBITMQ_PASSWORD")
    expected = _rabbitmq_expected_settings(env_values)
    for service_name, service_config in services.items():
        if service_name not in BASE_RABBITMQ_CONSUMERS or not isinstance(service_config, dict):
            continue
        environment = service_config.get("environment", {})
        if not isinstance(environment, dict):
            continue
        for setting, key, value in _extract_rabbitmq_settings(environment):
            if not expected[setting]:
                consumer_missing.append(f"{service_name}:{key}")
            elif not _rabbitmq_settings_match(setting, value, expected[setting]):
                consumer_mismatches.append(f"{service_name}:{key}")
    if consumer_missing or consumer_mismatches:
        details = []
        if consumer_missing:
            details.append("Missing service settings: " + ", ".join(consumer_missing))
        if consumer_mismatches:
            details.append("Service settings do not match .env: " + ", ".join(consumer_mismatches))
        details.extend(["Run:", "  aurea target refresh", "Then recreate the affected services."])
        results.append(warn("RabbitMQ settings are not propagated consistently", details))
    else:
        results.append(ok("RabbitMQ consumer settings match .env"))
    results.extend(_check_additional_rabbitmq_services(services, env_values))
    if live:
        results.extend(_check_engine_rabbitmq_configuration(env_path, repo_root))
    return results


def _check_additional_rabbitmq_services(services: dict[str, object], env_values: dict[str, str]) -> list[CheckResult]:
    expected = _rabbitmq_expected_settings(env_values)
    results: list[CheckResult] = []
    for service_name, service_config in services.items():
        if service_name == "aurea-rabbitmq" or service_name in BASE_RABBITMQ_CONSUMERS or not isinstance(service_config, dict):
            continue
        environment = service_config.get("environment", {})
        if not isinstance(environment, dict):
            continue
        settings = _extract_rabbitmq_settings(environment)
        hosts = [value for setting, _key, value in settings if setting == "host"]
        if not hosts or any(host != expected["host"] for host in hosts):
            continue
        mismatches = [key for setting, key, value in settings if expected[setting] and not _rabbitmq_settings_match(setting, value, expected[setting])]
        if mismatches:
            results.append(
                warn(
                    "Additional RabbitMQ service settings differ from defaults",
                    [f"Service: {service_name}", "Different settings: " + ", ".join(mismatches), "Align the service with the internal RabbitMQ configuration and recreate it."],
                )
            )
    return results


def _rabbitmq_expected_settings(env_values: dict[str, str]) -> dict[str, str]:
    return {
        "username": env_values.get("AUREA_RABBITMQ_USERNAME", "aurea") or "aurea",
        "password": env_values.get("AUREA_RABBITMQ_PASSWORD", ""),
        "vhost": env_values.get("AUREA_RABBITMQ_VHOST", "aurea") or "aurea",
        "host": "aurea-rabbitmq",
        "port": "5672",
    }


def _extract_rabbitmq_settings(environment: dict[object, object]) -> list[tuple[str, str, str]]:
    return [
        (setting, str(key), str(value))
        for key, value in environment.items()
        if (setting := _rabbitmq_setting_name(key)) is not None
    ]


def _rabbitmq_settings_match(setting: str, actual: str, expected: str) -> bool:
    return hmac.compare_digest(actual, expected) if setting == "password" else actual == expected


def _rabbitmq_setting_name(key: object) -> str | None:
    normalized = str(key).upper()
    mappings = {
        "RABBITMQ_USERNAME": "username",
        "RABBITMQ_USER": "username",
        "RABBITMQ_DEFAULT_USER": "username",
        "SPRING_RABBITMQ_USERNAME": "username",
        "RABBITMQ_PASSWORD": "password",
        "RABBITMQ_PASS": "password",
        "RABBITMQ_DEFAULT_PASS": "password",
        "SPRING_RABBITMQ_PASSWORD": "password",
        "RABBITMQ_VHOST": "vhost",
        "RABBITMQ_DEFAULT_VHOST": "vhost",
        "SPRING_RABBITMQ_VIRTUAL_HOST": "vhost",
        "RABBITMQ_HOST": "host",
        "SPRING_RABBITMQ_HOST": "host",
        "RABBITMQ_PORT": "port",
        "SPRING_RABBITMQ_PORT": "port",
    }
    return mappings.get(normalized)


def _check_engine_rabbitmq_configuration(env_path: Path, repo_root: Path) -> list[CheckResult]:
    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "bpmn" not in profiles and "*" not in profiles:
        return []
    try:
        plan = build_postgres_plan(env_values, services=DOCTOR_POSTGRES_SERVICES, repo_root=repo_root)
    except PostgresConfigError as exc:
        return [info("Engine RabbitMQ configuration check skipped", [str(exc)])]
    engine = next((service.connection for service in plan.service_connections if service.service == "engine"), None)
    if engine is None:
        return [info("Engine RabbitMQ configuration check skipped", ["Engine database connection is not configured."])]
    result = _run_postgres_doctor_query(repo_root, engine, ENGINE_MESSAGE_QUEUE_CONFIG_QUERY)
    if result.returncode != 0:
        return [fail("Engine RabbitMQ configuration check unavailable", ["Could not read Engine MESSAGE_QUEUE configuration.", "Check Engine migrations and database access; rerun aurea doctor."])]
    try:
        raw_xml = decode_engine_message_queue_config(result.stdout)
    except ValueError:
        return [fail("Engine RabbitMQ configuration check unavailable", ["MESSAGE_QUEUE query returned an invalid or ambiguous result."])]
    if raw_xml is None:
        return [warn("Engine RabbitMQ configuration missing", ["The Engine database has no MESSAGE_QUEUE configuration.", *_engine_rabbitmq_expected_details(env_values), "Run:", "  aurea db configure-message-queue"])]
    mismatches = engine_message_queue_mismatches(raw_xml, env_values)
    if mismatches is None:
        return [warn("Engine RabbitMQ configuration is invalid", ["MESSAGE_QUEUE does not contain a valid XML/AMQP BootstrapAddress.", *_engine_rabbitmq_expected_details(env_values), "Run:", "  aurea db configure-message-queue"])]
    if mismatches:
        return [warn("Engine RabbitMQ configuration does not match .env", ["Different settings: " + ", ".join(mismatches), *_engine_rabbitmq_expected_details(env_values), "Run:", "  aurea db configure-message-queue"])]
    return [ok("Engine RabbitMQ configuration matches .env")]


def _engine_rabbitmq_expected_details(env_values: dict[str, str]) -> list[str]:
    username = env_values.get("AUREA_RABBITMQ_USERNAME", "aurea") or "aurea"
    vhost = env_values.get("AUREA_RABBITMQ_VHOST", "aurea") or "aurea"
    return [
        f"Expected host: aurea-rabbitmq:5672",
        f"Expected username: {username}",
        f"Expected vhost: {vhost}",
        "Expected password: the value of AUREA_RABBITMQ_PASSWORD (value is hidden).",
    ]


def _check_rabbitmq_password_services(env_path: Path, compose_path: Path, repo_root: Path) -> list[CheckResult]:
    """Backward-compatible entry point for callers and older tests."""
    if not env_path.exists() or not compose_path.exists():
        return []
    password = parse_env_file(env_path).get("AUREA_RABBITMQ_PASSWORD", "")
    if not password:
        return []
    config, config_details = _render_compose_config(repo_root, compose_path, env_path)
    if config is None:
        return [warn("RabbitMQ service environment check skipped", config_details)]
    services = config["services"]
    assert isinstance(services, dict)
    missing: list[str] = []
    mismatched: list[str] = []
    for service_name in ("aurea-admin", "aurea-modeler"):
        service_config = services.get(service_name)
        if not isinstance(service_config, dict):
            continue
        environment = service_config.get("environment", {})
        value = environment.get("RABBITMQ_PASSWORD") if isinstance(environment, dict) else None
        if value is None:
            missing.append(service_name)
        elif value != password:
            mismatched.append(service_name)
    if missing or mismatched:
        details = []
        if missing:
            details.append(f"RABBITMQ_PASSWORD is missing from: {', '.join(missing)}")
        if mismatched:
            details.append(f"RABBITMQ_PASSWORD does not match .env in: {', '.join(mismatched)}")
        details.extend(["Refresh the generated Compose file and recreate the affected services:", "  aurea target refresh", "  aurea up aurea-admin aurea-modeler"])
        return [warn("RabbitMQ password is not propagated to all services", details)]
    return [ok("RabbitMQ password propagated to services")]


def _check_managed_postgres_admin_password(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "database" not in profiles:
        return [ok("Managed PostgreSQL admin password not required", ["database profile is not active."])]

    password = env_values.get("AUREA_POSTGRESQL_ADMIN_PASSWORD", "")
    if password and password != ADMIN_PASSWORD_FALLBACK:
        return [
            ok("Managed PostgreSQL admin password configured"),
            info(
                "Managed PostgreSQL password note",
                [
                    "Existing PostgreSQL volumes keep the password used during first initialization.",
                    "Changing AUREA_POSTGRESQL_ADMIN_PASSWORD in .env does not change an already initialized volume.",
                    "For disposable test resets, see the documentation section: Resetting a test installation.",
                ],
                verbose_only=True,
            ),
        ]
    return [
        fail(
            "Managed PostgreSQL admin password missing",
            ["AUREA_POSTGRESQL_ADMIN_PASSWORD is required when COMPOSE_PROFILES contains database."],
        )
    ]


def _check_postgres_plan(env_path: Path) -> list[CheckResult]:
    return _check_postgres(env_path, REPO_ROOT, live=False)


KEYCLOAK_DOCTOR_RESOLVE_ATTEMPTS = 3
KEYCLOAK_DOCTOR_RESOLVE_SLEEP_SECONDS = 1.0
KEYCLOAK_DOCTOR_TOKEN_TIMEOUT_SECONDS = 3.0
KEYCLOAK_DOCTOR_TOKEN_SLEEP_SECONDS = 0.5


def _check_keycloak_tls_policy() -> list[CheckResult]:
    if os.environ.get(KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR) != "1":
        return []
    return [warn(
        "Keycloak TLS certificate verification is disabled",
        [
            f"{KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR}=1 is set for this invocation.",
            "Certificate and hostname verification are disabled for all doctor Keycloak requests; TLS trust is not verified.",
            "This is insecure: administrator credentials, tokens and client secrets are vulnerable to interception.",
            "Use only temporarily. Install the issuing CA and rerun aurea doctor without this switch.",
        ],
    )]


def _keycloak_http_client_for_doctor() -> UrllibHttpClient:
    # Invocation-only policy, scoped to Keycloak; never change global TLS defaults.
    return UrllibHttpClient(insecure_tls=os.environ.get(KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR) == "1")


def _resolve_keycloak_url_for_doctor(configured_url: str) -> str:
    return resolve_keycloak_url(
        configured_url,
        http_client=_keycloak_http_client_for_doctor(),
        attempts=KEYCLOAK_DOCTOR_RESOLVE_ATTEMPTS,
        sleep_seconds=KEYCLOAK_DOCTOR_RESOLVE_SLEEP_SECONDS,
        quiet=True,
    )


def _get_admin_token_for_doctor(base_url: str, username: str, password: str) -> str:
    return get_admin_token(
        base_url,
        username,
        password,
        http_client=_keycloak_http_client_for_doctor(),
        timeout_seconds=KEYCLOAK_DOCTOR_TOKEN_TIMEOUT_SECONDS,
        sleep_seconds=KEYCLOAK_DOCTOR_TOKEN_SLEEP_SECONDS,
        quiet=True,
    )


def _keycloak_doctor_error_details(exc: KeycloakBootstrapError, next_action: str) -> list[str]:
    if isinstance(exc, KeycloakTlsTrustError):
        return [
            "Keycloak TLS certificate is not trusted by this host.",
            "See the Keycloak TLS trust check above for CA import commands.",
            next_action,
        ]
    details = [line for line in str(exc).splitlines() if line.strip()]
    if not details:
        details = ["Keycloak is not available yet."]
    details.append(next_action)
    return details


def _check_keycloak_configuration(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [fail("Keycloak configuration incomplete", ["Missing: " + ", ".join(missing)])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(
            base_url,
            env_values["KEYCLOAK_ADMIN_USERNAME"],
            env_values["KEYCLOAK_ADMIN_PASSWORD"],
        )
    except KeycloakTlsTrustError as exc:
        return [
            fail(
                "Keycloak TLS certificate is not trusted",
                keycloak_connection_error_details(exc)
                + ["After importing the issuing CA certificate, rerun:", "  aurea doctor"],
            )
        ]
    except KeycloakBootstrapError as exc:
        details = [line for line in str(exc).splitlines() if line.strip()]
        if not details:
            details = ["Keycloak is not available yet."]
        details.extend(
            [
                "Installation has started; Keycloak runtime readiness could not be verified.",
                "Check Keycloak availability and configured administrator credentials; rerun aurea doctor.",
            ]
        )
        return [fail("Keycloak runtime connection failed", details)]

    client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
    realm_name = env_values["KEYCLOAK_REALM"]
    results: list[CheckResult] = []

    try:
        missing_mappers = _missing_keycloak_webdav_mappers(client, realm_name)
        if missing_mappers:
            results.append(fail("Keycloak WebDAV mappers missing", missing_mappers + ["Run: aurea keycloak bootstrap"]))
        else:
            results.append(ok("Keycloak WebDAV mappers configured"))
    except KeycloakBootstrapError as exc:
        results.append(fail("Keycloak WebDAV mapper check failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap")))

    realm: object = {}
    try:
        realm = client.get(f"/admin/realms/{quote(realm_name)}") or {}
        mismatches = _keycloak_realm_setting_mismatches(realm, expected_keycloak_realm_settings(env_values))
        if mismatches:
            results.append(warn("Keycloak realm settings drift detected", mismatches + ["Run: aurea keycloak bootstrap"]))
        else:
            results.append(ok("Keycloak realm settings configured"))

        results.extend(_check_mailpit_smtp_settings(realm))
        login_theme = realm.get("loginTheme") if isinstance(realm, dict) else None
        if not isinstance(login_theme, str) or not login_theme.strip():
            results.append(warn("Keycloak login theme missing", ["loginTheme is not configured.", "Run: aurea keycloak bootstrap"]))
        elif login_theme == DEFAULT_KEYCLOAK_LOGIN_THEME:
            results.append(ok("Keycloak login theme configured", inline_detail=f"loginTheme={login_theme}"))
        elif login_theme == LEGACY_KEYCLOAK_LOGIN_THEME:
            results.append(
                warn(
                    "Legacy Keycloak login theme in use",
                    [
                        f"Current loginTheme: {login_theme}",
                        f"Recommended loginTheme: {DEFAULT_KEYCLOAK_LOGIN_THEME}",
                        f"Run: aurea keycloak theme set {DEFAULT_KEYCLOAK_LOGIN_THEME}",
                    ],
                )
            )
        else:
            results.append(info("Custom Keycloak login theme configured", [f"Current loginTheme: {login_theme}"], verbose_only=True))
    except KeycloakBootstrapError as exc:
        results.append(fail("Keycloak realm checks failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap")))

    try:
        profile = client.get(f"/admin/realms/{quote(realm_name)}/users/profile") or {}
        issues = _keycloak_user_profile_issues(profile)
        if issues:
            results.append(warn("Keycloak User Profile attributes need attention", issues + ["Run: aurea keycloak bootstrap"]))
        else:
            results.append(ok("Keycloak User Profile attributes configured"))
    except KeycloakBootstrapError as exc:
        results.append(fail("Keycloak User Profile check failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap")))

    try:
        missing_localizations = _missing_keycloak_user_profile_localizations(client, realm_name)
        if missing_localizations:
            results.append(warn("Keycloak User Profile localizations missing", missing_localizations + ["Run: aurea keycloak bootstrap"]))
        else:
            results.append(ok("Keycloak User Profile localizations configured"))
    except KeycloakBootstrapError as exc:
        results.append(fail("Keycloak User Profile localization check failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap")))

    results.extend(_check_admin_api_client_scopes(client, realm_name))

    for client_id, mappings in SERVICE_ACCOUNT_ROLE_MAPPINGS.items():
        try:
            service_account_user_id = _service_account_user_id(client, realm_name, client_id)
            missing_mappings = _missing_service_account_role_mappings(
                client,
                realm_name,
                client_id,
                service_account_user_id,
                mappings,
            )
            if missing_mappings:
                results.append(warn(f"{client_id} service account roles missing", missing_mappings + ["Run: aurea keycloak bootstrap"]))
            else:
                results.append(ok(f"{client_id} service account roles configured"))
        except KeycloakBootstrapError as exc:
            results.append(fail(f"{client_id} service account role check failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap")))

    return results


def _check_mailpit_smtp_settings(realm: dict) -> list[CheckResult]:
    smtp = (realm.get("smtpServer") or {}) if isinstance(realm, dict) else {}
    if smtp.get("host") != "aurea-mailpit":
        return []
    if any(str(smtp.get(key, "")).lower() == "true" for key in ("starttls", "ssl")):
        return [warn("Keycloak Mailpit SMTP encryption enabled", [
            "The bundled Mailpit does not provide TLS by default.",
            "For the local test sink, disable SSL and STARTTLS in Keycloak realm Email settings, unless you configured custom Mailpit TLS.",
        ])]
    return []


def _check_admin_api_client_scopes(client: KeycloakAdminClient, realm: str) -> list[CheckResult]:
    try:
        scope = required_admin_api_scope(client, realm)
        if scope is None:
            return []
        missing = []
        for name in ADMIN_API_CLIENTS:
            service = find_client(client, realm, name)
            if service is None:
                missing.append(f"{name}: client missing")
                continue
            path = f"/admin/realms/{quote(realm)}/clients/{quote(service['id'])}/default-client-scopes"
            if not any(item.get("id") == scope["id"] for item in (client.get(path) or [])):
                missing.append(f"{name}: default scope {ADMIN_API_SCOPE} missing")
        if missing:
            return [fail("Keycloak Admin API client scopes missing", missing + ["Run: aurea keycloak bootstrap"])]
        return [ok("Keycloak Admin API client scopes configured")]
    except KeycloakBootstrapError as exc:
        return [fail("Keycloak Admin API client scope check failed", _keycloak_doctor_error_details(exc, "Run: aurea keycloak bootstrap"))]


def _check_keycloak_client_configuration(env_path: Path, compose_path: Path, repo_root: Path, live: bool = True) -> list[CheckResult]:
    if not env_path.exists() or not compose_path.exists():
        return []

    env_values = parse_env_file(env_path)
    config, config_details = _render_compose_config(repo_root, compose_path, env_path)
    if config is None:
        return [warn("Keycloak client checks skipped", config_details)]
    services = config["services"]
    assert isinstance(services, dict)
    active_profiles = parse_compose_profiles(os.environ.get("COMPOSE_PROFILES", env_values.get("COMPOSE_PROFILES", "")))
    configured_clients: list[tuple[str, str, str, str]] = []
    invalid_ids: list[str] = []
    for service_name, secret_variable in BASE_KEYCLOAK_CLIENTS.items():
        service_config = services.get(service_name)
        if not isinstance(service_config, dict) or ("*" not in active_profiles and not _compose_service_is_active(service_config, active_profiles)):
            continue
        environment = service_config.get("environment", {})
        if not isinstance(environment, dict):
            continue
        secret = environment.get("KEYCLOAK_CLIENT_SECRET")
        if not isinstance(secret, str) or not secret:
            continue
        default_client_id = "aurea-tasks" if service_name == "aurea-process-engine" else service_name
        expected_client_id = default_client_id
        if service_name == "aurea-engine":
            try:
                expected_client_id = engine_keycloak_client_id(env_values)
            except KeycloakBootstrapError as exc:
                invalid_ids.append(str(exc))
                continue
        configured_client_id = environment.get("KEYCLOAK_CLIENT_ID")
        client_id = configured_client_id if isinstance(configured_client_id, str) and configured_client_id else default_client_id
        if client_id != expected_client_id:
            invalid_ids.append(f"{service_name}: configured {client_id}; expected {expected_client_id}")
            continue
        configured_clients.append((service_name, client_id, secret, secret_variable))

    results: list[CheckResult] = []
    if invalid_ids:
        results.append(
            fail(
                "Keycloak base service client IDs are invalid",
                invalid_ids + ["Use ENGINE_CLIENT_ID for the engine; keep the other base client IDs unchanged.", "Correct .env/override and run:", "  aurea target refresh"],
            )
        )
    if not configured_clients:
        results.append(info("Keycloak client secret checks skipped", ["No active base service exposes a client secret in the effective Compose configuration."]))
        return results

    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        results.append(fail("Keycloak client configuration incomplete", ["Missing: " + ", ".join(missing)]))
        return results
    if not live:
        return results + [info("Keycloak runtime client checks not executed", ["Effective Compose configuration checked; live client checks require an available runtime."], first_install_deferred=True)]
    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
    except KeycloakBootstrapError as exc:
        results.append(fail("Keycloak client secret checks unavailable", _keycloak_doctor_error_details(exc, "Rerun aurea doctor when Keycloak is available.")))
        return results

    client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
    realm = env_values["KEYCLOAK_REALM"]
    missing_clients: list[str] = []
    mismatched_secrets: list[str] = []
    query_failed = False
    for service_name, client_id, secret, _secret_variable in configured_clients:
        try:
            keycloak_client = find_client(client, realm, client_id)
            if keycloak_client is None:
                missing_clients.append(f"{service_name}: {client_id}")
                continue
            path = f"/admin/realms/{quote(realm)}/clients/{quote(keycloak_client['id'])}"
            stored = client.get(path + "/client-secret") or {}
            stored_secret = stored.get("value") if isinstance(stored, dict) else None
            if not isinstance(stored_secret, str) or not hmac.compare_digest(secret, stored_secret):
                mismatched_secrets.append(service_name)
            if service_name == "aurea-engine":
                results.append(_check_keycloak_engine_grants_audience(client, path))
        except KeycloakBootstrapError as exc:
            query_failed = True
            results.append(fail(f"Keycloak client check failed for {service_name}", _keycloak_doctor_error_details(exc, "Rerun aurea doctor when Keycloak is available.")))

    if missing_clients:
        results.append(fail("Keycloak clients missing", missing_clients + ["Run: aurea keycloak bootstrap"]))
    if mismatched_secrets:
        results.append(fail("Keycloak client secrets do not match", ["Services: " + ", ".join(mismatched_secrets), "Update the matching *_CLIENT_SECRET value and run aurea keycloak bootstrap."]))
    if not missing_clients and not mismatched_secrets and not query_failed:
        results.append(ok("Base service Keycloak clients and secrets match"))
    return results


def _check_keycloak_engine_grants_audience(client: KeycloakAdminClient, client_path: str) -> CheckResult:
    expected = dashboards_audience_mapper_payload()
    try:
        mappers = client.get(client_path + "/protocol-mappers/models")
    except (KeycloakBootstrapError, ValueError):
        mappers = None
    if not isinstance(mappers, list):
        return fail("Keycloak engine Credentials audience not verified", ["Could not read the engine client mappers. Check Keycloak and administrator permissions."])
    if any(isinstance(mapper, dict) and mapper.get("name") == expected["name"] and _keycloak_mapper_matches(mapper, expected)
           for mapper in mappers):
        return ok("Keycloak engine Credentials audience mapper configured")
    return fail(
        "Keycloak engine Credentials audience mapper missing or outdated",
        ["The engine access token needs audience aurea-dashboards for Credentials.", "Run: aurea keycloak bootstrap"],
    )


def _compose_service_is_active(service_config: dict[str, object], active_profiles: set[str]) -> bool:
    profiles = service_config.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        return True
    return bool(active_profiles.intersection(profile for profile in profiles if isinstance(profile, str)))


def _check_keycloak_tls_trust(env_path: Path) -> list[CheckResult]:
    policy = _check_keycloak_tls_policy()
    if policy:
        return policy
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    keycloak_url = env_values.get("KEYCLOAK_SERVER_PATH", "")
    if not keycloak_url:
        return []

    try:
        _resolve_keycloak_url_for_doctor(keycloak_url)
    except KeycloakTlsTrustError as exc:
        return [
            warn(
                "Keycloak TLS certificate is not trusted",
                keycloak_connection_error_details(exc)
                + [
                    "After importing the issuing CA certificate, rerun:",
                    "  aurea doctor",
                ],
            )
        ]
    except KeycloakBootstrapError:
        return []

    return []


def _check_keycloak_webdav_mappers(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [warn("Keycloak WebDAV mapper check skipped", ["Missing: " + ", ".join(missing), "Run aurea keycloak bootstrap after Keycloak credentials are configured."])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
        client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
        missing_mappers = _missing_keycloak_webdav_mappers(client, env_values["KEYCLOAK_REALM"])
    except KeycloakBootstrapError as exc:
        return [warn("Keycloak WebDAV mapper check skipped", _keycloak_doctor_error_details(exc, "Run aurea keycloak bootstrap after Keycloak is available."))]

    if missing_mappers:
        return [
            fail(
                "Keycloak WebDAV mappers missing",
                missing_mappers + ["Run: aurea keycloak bootstrap"],
            )
        ]
    return [ok("Keycloak WebDAV mappers configured")]


def _missing_keycloak_webdav_mappers(client: KeycloakAdminClient, realm: str) -> list[str]:
    expected_by_client = {
        "public": public_client_mapper_payloads(),
        "aurea-dashboards": confidential_client_mapper_payloads("aurea-dashboards"),
    }
    missing: list[str] = []
    for client_id, expected_mappers in expected_by_client.items():
        keycloak_client = find_client(client, realm, client_id)
        if keycloak_client is None:
            missing.append(f"Missing client: {client_id}")
            continue
        existing = client.get(f"/admin/realms/{quote(realm)}/clients/{quote(keycloak_client['id'])}/protocol-mappers/models") or []
        existing_by_name = {mapper.get("name"): mapper for mapper in existing}
        for expected in expected_mappers:
            current = existing_by_name.get(expected["name"])
            if current is None or not _keycloak_mapper_matches(current, expected):
                missing.append(f"Missing or outdated mapper: {client_id}/{expected['name']}")
    return missing


def _keycloak_mapper_matches(current: dict[str, object], expected: dict[str, object]) -> bool:
    if current.get("protocolMapper") != expected.get("protocolMapper"):
        return False
    current_config = current.get("config") or {}
    expected_config = expected.get("config") or {}
    if not isinstance(current_config, dict) or not isinstance(expected_config, dict):
        return False
    return all(current_config.get(key) == value for key, value in expected_config.items())


def _check_keycloak_realm_settings(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [warn("Keycloak realm settings check skipped", ["Missing: " + ", ".join(missing), "Run aurea keycloak bootstrap after Keycloak credentials are configured."])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
        client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
        realm = client.get(f"/admin/realms/{quote(env_values['KEYCLOAK_REALM'])}") or {}
    except KeycloakBootstrapError as exc:
        return [warn("Keycloak realm settings check skipped", _keycloak_doctor_error_details(exc, "Run aurea doctor again after Keycloak is available."))]

    mismatches = _keycloak_realm_setting_mismatches(realm, expected_keycloak_realm_settings(env_values))
    if mismatches:
        return [warn("Keycloak realm settings drift detected", mismatches + ["Run: aurea keycloak bootstrap"])]
    return [ok("Keycloak realm settings configured")]


def _check_keycloak_user_profile(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [warn("Keycloak User Profile check skipped", ["Missing: " + ", ".join(missing), "Run aurea keycloak bootstrap after Keycloak credentials are configured."])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
        client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
        profile = client.get(f"/admin/realms/{quote(env_values['KEYCLOAK_REALM'])}/users/profile") or {}
    except KeycloakBootstrapError as exc:
        return [warn("Keycloak User Profile check skipped", _keycloak_doctor_error_details(exc, "Run aurea doctor again after Keycloak is available."))]

    issues = _keycloak_user_profile_issues(profile)
    if issues:
        return [warn("Keycloak User Profile attributes need attention", issues + ["Run: aurea keycloak bootstrap"])]
    return [ok("Keycloak User Profile attributes configured")]


def _keycloak_user_profile_issues(profile: object) -> list[str]:
    if not isinstance(profile, dict):
        return ["Keycloak User Profile representation is invalid."]
    attributes = profile.get("attributes")
    if not isinstance(attributes, list):
        return ["Keycloak User Profile attributes representation is invalid."]
    attributes_by_name = {
        attribute.get("name"): attribute
        for attribute in attributes
        if isinstance(attribute, dict) and isinstance(attribute.get("name"), str)
    }
    issues: list[str] = []
    for name in AUREA_USER_PROFILE_ATTRIBUTES:
        attribute = attributes_by_name.get(name)
        if attribute is None:
            issues.append(f"Missing User Profile attribute: {name}")
            continue
        permissions = attribute.get("permissions")
        if not isinstance(permissions, dict):
            issues.append(f"{name} missing admin view permission")
            issues.append(f"{name} missing admin edit permission")
            continue
        if USER_PROFILE_ADMIN_PERMISSION not in _keycloak_user_profile_string_list(permissions.get("view")):
            issues.append(f"{name} missing admin view permission")
        if USER_PROFILE_ADMIN_PERMISSION not in _keycloak_user_profile_string_list(permissions.get("edit")):
            issues.append(f"{name} missing admin edit permission")

    policy = profile.get("unmanagedAttributePolicy")
    if policy in {"DISABLED", "ADMIN_VIEW"}:
        issues.append(f"unmanagedAttributePolicy is restrictive: {policy}")
    return issues


def _missing_keycloak_user_profile_localizations(client: KeycloakAdminClient, realm: str) -> list[str]:
    missing: list[str] = []
    for locale, labels in AUREA_USER_PROFILE_LOCALIZATION.items():
        localization = client.get(f"/admin/realms/{quote(realm)}/localization/{quote(locale)}") or {}
        if not isinstance(localization, dict):
            raise KeycloakBootstrapError(f"Keycloak realm localization representation is invalid: {locale}.")
        missing.extend(f"Missing realm localization [{locale}]: {key}" for key in labels if key not in localization)
    return missing


def _keycloak_user_profile_string_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _check_keycloak_login_theme(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [warn("Keycloak login theme check skipped", ["Missing: " + ", ".join(missing), "Run aurea keycloak bootstrap after Keycloak credentials are configured."])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
        client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())
        realm = client.get(f"/admin/realms/{quote(env_values['KEYCLOAK_REALM'])}") or {}
    except KeycloakBootstrapError as exc:
        return [warn("Keycloak login theme check skipped", _keycloak_doctor_error_details(exc, "Run aurea doctor again after Keycloak is available."))]

    login_theme = realm.get("loginTheme") if isinstance(realm, dict) else None
    if not isinstance(login_theme, str) or not login_theme.strip():
        return [warn("Keycloak login theme missing", ["loginTheme is not configured.", "Run: aurea keycloak bootstrap"])]
    if login_theme == DEFAULT_KEYCLOAK_LOGIN_THEME:
        return [ok("Keycloak login theme configured", inline_detail=f"loginTheme={login_theme}")]
    if login_theme == LEGACY_KEYCLOAK_LOGIN_THEME:
        return [warn("Legacy Keycloak login theme in use", [
            f"Current loginTheme: {login_theme}",
            f"Recommended loginTheme: {DEFAULT_KEYCLOAK_LOGIN_THEME}",
            f"Run: aurea keycloak theme set {DEFAULT_KEYCLOAK_LOGIN_THEME}",
        ])]
    return [info("Custom Keycloak login theme configured", [
        f"Current loginTheme: {login_theme}",
        "aurea keycloak bootstrap will not overwrite it.",
    ], verbose_only=True)]


def _check_keycloak_service_account_realm_roles(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    required = ["KEYCLOAK_SERVER_PATH", "KEYCLOAK_REALM", "KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"]
    missing = [name for name in required if not env_values.get(name)]
    if missing:
        return [warn("Keycloak service account role check skipped", ["Missing: " + ", ".join(missing), "Run aurea keycloak bootstrap after Keycloak credentials are configured."])]

    try:
        base_url = _resolve_keycloak_url_for_doctor(env_values["KEYCLOAK_SERVER_PATH"])
        token = _get_admin_token_for_doctor(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"], env_values["KEYCLOAK_ADMIN_PASSWORD"])
        client = KeycloakAdminClient(base_url, token, http_client=_keycloak_http_client_for_doctor())

        results: list[CheckResult] = []
        for client_id, mappings in SERVICE_ACCOUNT_ROLE_MAPPINGS.items():
            service_account_user_id = _service_account_user_id(client, env_values["KEYCLOAK_REALM"], client_id)
            missing_mappings = _missing_service_account_role_mappings(client, env_values["KEYCLOAK_REALM"], client_id, service_account_user_id, mappings)
            if missing_mappings:
                results.append(warn(f"{client_id} service account roles missing", missing_mappings + ["Run: aurea keycloak bootstrap"]))
            else:
                results.append(ok(f"{client_id} service account roles configured"))
        return results
    except KeycloakBootstrapError as exc:
        return [warn("Keycloak service account role check skipped", _keycloak_doctor_error_details(exc, "Run aurea doctor again after Keycloak is available."))]


def _check_keycloak_engine_tenant_role(env_path: Path) -> list[CheckResult]:
    return _check_keycloak_service_account_realm_roles(env_path)


def _service_account_user_id(client: KeycloakAdminClient, realm: str, client_id: str) -> str:
    keycloak_client = find_client(client, realm, client_id)
    if keycloak_client is None:
        raise KeycloakBootstrapError(f"Keycloak client is missing: {client_id}.")
    service_account = client.get(f"/admin/realms/{quote(realm)}/clients/{quote(keycloak_client['id'])}/service-account-user") or {}
    user_id = service_account.get("id")
    if not user_id:
        raise KeycloakBootstrapError(f"Keycloak service account is missing: {client_id}.")
    return user_id


def _service_account_realm_roles(client: KeycloakAdminClient, realm: str, client_id: str) -> set[str]:
    user_id = _service_account_user_id(client, realm, client_id)
    roles = client.get(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}/role-mappings/realm") or []
    return {role.get("name") for role in roles if isinstance(role, dict) and role.get("name")}


def _service_account_client_roles(client: KeycloakAdminClient, realm: str, service_account_user_id: str, role_client_id: str) -> set[str]:
    role_client = find_client(client, realm, role_client_id)
    if role_client is None:
        raise KeycloakBootstrapError(f"Keycloak role client is missing: {role_client_id}.")
    roles = client.get(f"/admin/realms/{quote(realm)}/users/{quote(service_account_user_id)}/role-mappings/clients/{quote(role_client['id'])}") or []
    return {role.get("name") for role in roles if isinstance(role, dict) and role.get("name")}


def _missing_service_account_role_mappings(
    client: KeycloakAdminClient,
    realm: str,
    service_client_id: str,
    service_account_user_id: str,
    mappings: dict[str, list[str]],
) -> list[str]:
    missing: list[str] = []
    for scope, expected_roles in mappings.items():
        if scope == "realm":
            current_roles = client.get(f"/admin/realms/{quote(realm)}/users/{quote(service_account_user_id)}/role-mappings/realm") or []
            assigned_roles = {role.get("name") for role in current_roles if isinstance(role, dict) and role.get("name")}
        else:
            assigned_roles = _service_account_client_roles(client, realm, service_account_user_id, scope)
        for role in expected_roles:
            if role not in assigned_roles:
                missing.append(f"Missing role mapping: service-account-{service_client_id}/{scope}/{role}")
    return missing


def _keycloak_realm_setting_mismatches(realm: dict[str, object], expected_settings: dict[str, bool | int] | None = None) -> list[str]:
    mismatches: list[str] = []
    for key, expected in (expected_settings or expected_keycloak_realm_settings({})).items():
        current = realm.get(key)
        if current != expected:
            mismatches.append(f"{key}: expected {expected}, current {current}")
    return mismatches


def _check_postgres(env_path: Path, repo_root: Path = REPO_ROOT, live: bool = True, first_install: bool = False) -> list[CheckResult]:
    try:
        results = _collect_postgres_checks(env_path, repo_root, live, first_install)
        if live and not first_install and not any(result.failed for result in results):
            results.extend(_check_engine_rabbitmq_configuration(env_path, repo_root))
        return results
    except (DockerImageError, BootstrapError) as exc:
        return [fail("PostgreSQL client cannot be executed", [str(exc)]),
                info("PostgreSQL dependent tests not executed", ["Connections, privileges, FDW and schema tests are blocked by the client failure."])]


def _collect_postgres_checks(env_path: Path, repo_root: Path, live: bool, first_install: bool) -> list[CheckResult]:
    if not env_path.exists():
        return []
    env_values = parse_env_file(env_path)
    from .targets import shared_features_target
    shared = shared_features_target(repo_root)
    config_results = _check_postgres_env_values(env_values, shared_features=shared)
    try:
        plan = build_postgres_plan(env_values, services=DOCTOR_POSTGRES_SERVICES, repo_root=repo_root)
    except PostgresConfigError as exc:
        return config_results + [fail("PostgreSQL configuration incomplete", [str(exc)])]

    results: list[CheckResult] = []
    if plan.compose_managed:
        results.append(ok("PostgreSQL deployment", inline_detail="compose-managed"))
    elif plan.admin_connection is not None:
        results.append(ok("PostgreSQL deployment", inline_detail="external"))
    else:
        results.append(ok("PostgreSQL deployment", inline_detail="external/prepared"))

    results.extend(config_results)
    if any(result.failed for result in config_results):
        results.append(warn("PostgreSQL live checks skipped", ["Fix PostgreSQL .env configuration first."]))
        return results

    results.append(ok("PostgreSQL service databases configured", inline_detail=f"{len(plan.service_connections)} connections"))

    if not live:
        return results + [info("PostgreSQL live checks not executed", ["See installation readiness checks."])]

    maintenance_available = plan.admin_connection is not None
    if plan.compose_managed:
        status_result = _check_managed_postgres_live_status(repo_root)
        if status_result is not None:
            if not first_install:
                status_result = fail(status_result.title, status_result.details)
            results.append(status_result)
            return results

    if plan.admin_connection is not None:
        maintenance_results = _check_postgres_connection(repo_root, "maintenance", plan.admin_connection, maintenance=True)
        results.extend(maintenance_results)
        if maintenance_results and maintenance_results[0].failed and _is_postgres_connectivity_failure(maintenance_results[0]):
            return results

    if first_install and plan.admin_connection is not None:
        results.append(_check_postgres_fdw_extension(repo_root, plan.admin_connection))
        results.append(info("Installer-owned PostgreSQL objects not checked yet", ["Service databases/roles, Keycloak FDW and Engine schema will be created by aurea install."], first_install_deferred=True))
        return results

    for index, service in enumerate(plan.service_connections):
        migration_service = liquibase_connection_for_service(env_values, service)
        service_results = _check_postgres_connection(
            repo_root,
            service.service,
            service.connection,
            maintenance=False,
            privilege_connection=migration_service.connection,
            **({"features_installed": not first_install} if service.service == "features" else {}),
        )
        results.extend(service_results)
        if index == 0 and service_results and service_results[0].failed and _is_postgres_connectivity_failure(service_results[0]):
            return results

    if shared and "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
        engine = next((service.connection for service in plan.service_connections if service.service == "engine"), None)
        if engine is not None:
            results.append(_check_project_migration_account(repo_root, engine, env_values, maintenance_available))

    extension_connection = plan.admin_connection or plan.service_connections[0].connection
    results.append(_check_postgres_fdw_extension(repo_root, extension_connection))
    results.append(_check_manager_resolver(repo_root, "Keycloak", plan.keycloak_connection.connection, foreign=False))
    for service_name in KEYCLOAK_FDW_SERVICES:
        connection = next((service.connection for service in plan.service_connections if service.service == service_name), None)
        if connection is not None:
            results.append(_check_keycloak_fdw(repo_root, service_name, connection, maintenance_available))
            results.append(_check_manager_resolver(repo_root, service_name, connection, foreign=True))
            service = next(service for service in plan.service_connections if service.service == service_name)
            migration_connection = liquibase_connection_for_service(env_values, service).connection
            if migration_connection.username != connection.username:
                results.append(_check_manager_resolver(repo_root, service_name, migration_connection, foreign=True))
    return results


def _check_managed_postgres_live_status(repo_root: Path) -> CheckResult | None:
    try:
        status = _managed_postgres_status(repo_root)
    except BootstrapError as exc:
        return fail("Managed PostgreSQL status could not be read", [str(exc), "Live PostgreSQL checks not executed."])
    if status is None:
        return info(
            "Managed PostgreSQL is not running",
            [
                "This is expected after aurea init.",
                "Live PostgreSQL checks will run after aurea install starts the database.",
            ],
            first_install_deferred=True,
        )
    if not _managed_postgres_ready(status):
        return warn(
            "Managed PostgreSQL is not ready",
            [
                f"Current status: {status}",
                "The environment may not be started yet; live PostgreSQL checks skipped.",
            ],
        )
    return None


def _check_postgres_env_values(env_values: dict[str, str], shared_features: bool = True) -> list[CheckResult]:
    results: list[CheckResult] = []
    missing = _missing_postgres_env_vars(env_values, shared_features=shared_features)
    if missing:
        results.append(
            fail(
                "PostgreSQL service database configuration incomplete",
                ["Missing: " + ", ".join(missing), *_postgres_env_repair_details(missing)],
            )
        )
    else:
        results.append(ok("PostgreSQL service database configuration complete"))

    for name in ["ADMIN_DATABASE_URL", "DASHBOARDS_DATABASE_URL", "ENGINE_DATABASE_URL", "MODELER_DATABASE_URL"]:
        value = env_values.get(name, "")
        if not value:
            continue
        try:
            parse_jdbc_postgres_url(value)
        except PostgresConfigError as exc:
            results.append(fail(f"Invalid {name}", [str(exc)]))

    keycloak_port = env_values.get("KEYCLOAK_DATABASE_PORT", "")
    if keycloak_port and not keycloak_port.isdigit():
        results.append(fail("Invalid KEYCLOAK_DATABASE_PORT", ["KEYCLOAK_DATABASE_PORT must be a port number."]))

    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "database" not in profiles:
        localhost_vars = _postgres_localhost_service_vars(env_values)
        if localhost_vars:
            results.append(fail("PostgreSQL service database host is not reachable from containers", ["Do not use localhost/127.0.0.1/::1 for external PostgreSQL service connections: " + ", ".join(localhost_vars)]))
    return results


def _missing_postgres_env_vars(env_values: dict[str, str], shared_features: bool = True) -> list[str]:
    required = [
        "KEYCLOAK_DATABASE_HOST",
        "KEYCLOAK_DATABASE_NAME",
        "KEYCLOAK_DATABASE_USERNAME",
        "KEYCLOAK_DATABASE_PASSWORD",
    ]
    prefixes = ["ADMIN", "DASHBOARDS", "ENGINE", "MODELER"]
    if shared_features and "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
        required.extend(["FEATURES_DATABASE_USERNAME", "FEATURES_DATABASE_PASSWORD"])
    for prefix in prefixes:
        required.extend([f"{prefix}_DATABASE_URL", f"{prefix}_DATABASE_USERNAME", f"{prefix}_DATABASE_PASSWORD"])
    for prefix in ["ADMIN", "DASHBOARDS", "MODELER"]:
        required.extend([f"{prefix}_LIQUIBASE_USER", f"{prefix}_LIQUIBASE_PASSWORD"])
    return [name for name in required if not env_values.get(name)]


def _postgres_env_repair_details(missing: list[str]) -> list[str]:
    services = [
        service
        for service in ("admin", "dashboards", "engine", "features", "keycloak", "modeler")
        if any(name.startswith(f"{service.upper()}_") for name in missing)
    ]
    if not services:
        return []
    return [
        "Add only the missing service values without replacing .env:",
        *(f"  aurea env repair {service}" for service in services),
    ]


def _postgres_localhost_service_vars(env_values: dict[str, str]) -> list[str]:
    localhost = {"localhost", "127.0.0.1", "::1"}
    bad: list[str] = []
    if env_values.get("KEYCLOAK_DATABASE_HOST", "").strip().lower() in localhost:
        bad.append("KEYCLOAK_DATABASE_HOST")
    for name in ["ADMIN_DATABASE_URL", "DASHBOARDS_DATABASE_URL", "ENGINE_DATABASE_URL", "MODELER_DATABASE_URL"]:
        try:
            parsed = parse_jdbc_postgres_url(env_values.get(name, ""))
        except PostgresConfigError:
            continue
        if parsed.host.lower() in localhost:
            bad.append(name)
    return bad


def _check_postgres_connection(
    repo_root: Path,
    label: str,
    connection: PostgresConnection,
    maintenance: bool,
    privilege_connection: PostgresConnection | None = None,
    features_installed: bool = True,
) -> list[CheckResult]:
    display = label.upper() if label != "maintenance" else "maintenance"
    result = _run_postgres_doctor_query(
        repo_root,
        connection,
        "select current_database() || '|' || current_user || '|' || current_setting('server_version_num')",
    )
    if result.returncode != 0:
        failure = _postgres_query_failure(f"PostgreSQL {display} reachable", result)
        failure.public_identifiers = {"database": connection.database, "user": connection.username}
        if label == "features" and _is_missing_postgres_database_or_role(result):
            failure.details.extend(_features_database_provisioning_details())
        return [failure]

    parts = _first_output_line(result.stdout).split("|")
    if len(parts) != 3 or not parts[2].isdigit():
        return [fail(f"PostgreSQL version unknown for {display}", ["Could not parse server_version_num from psql output; version readiness is not verified."])]

    results: list[CheckResult] = [ok(f"Service database {display} reachable" if not maintenance else "PostgreSQL maintenance connection reachable",
                                    public_identifiers={"database": parts[0], "user": parts[1]})]
    version = int(parts[2])
    if version < MIN_POSTGRES_VERSION_NUM:
        results.append(fail(f"PostgreSQL version unsupported for {display}", ["PostgreSQL 16 or newer is required.", f"server_version_num={version}"]))
    else:
        results.append(ok(f"PostgreSQL version 16+ for {display}", [f"server_version_num={version}"],
                          inline_detail=f"{version // 10000}.{version % 10000}"))

    if maintenance:
        results.append(_check_postgres_maintenance_privileges(repo_root, connection))
    else:
        if label == "features":
            results.append(_check_features_privileges(repo_root, connection, installed=features_installed))
        else:
            results.append(_check_postgres_service_privileges(repo_root, display, privilege_connection or connection))
    return results


def _check_project_migration_account(repo_root: Path, engine: PostgresConnection, values: dict[str, str], maintenance_available: bool) -> CheckResult:
    title = "Project migration database login"
    repair = (
        ["Run aurea db create project-migrations, then aurea doctor."]
        if maintenance_available else
        ["Run aurea db create project-migrations --sql > project-migrations.sql.",
         "Ask the DBA to execute the SQL on the Engine PostgreSQL server, then rerun aurea doctor."]
    )
    username = values.get("ENGINE_PROJECT_MIGRATION_USERNAME")
    password = values.get("ENGINE_PROJECT_MIGRATION_PASSWORD")
    if username:
        from .postgres_bootstrap import validate_project_migration_username
        try:
            validate_project_migration_username(username, values)
        except BootstrapError as exc:
            return fail(title + " invalid", [str(exc), "Set a distinct ENGINE_PROJECT_MIGRATION_USERNAME in .env.", *repair])
    if not username or not password:
        return fail(title + " not configured", repair)
    connection = PostgresConnection(engine.host, engine.port, engine.database, username, password)
    result = _run_postgres_doctor_query(repo_root, connection,
        "select has_database_privilege(current_user, current_database(), 'CREATE')")
    if result.returncode:
        failure = _postgres_query_failure(title + " unavailable", result)
        failure.details.extend(repair)
        return failure
    if not _truthy(_first_output_line(result.stdout)):
        return fail(title + " missing CREATE privilege", repair)
    return ok(title + " configured", public_identifiers={"user": username, "database": engine.database})


def _check_features_privileges(repo_root: Path, connection: PostgresConnection, *, installed: bool) -> CheckResult:
    from .postgres_bootstrap import public_schema_dba_action, render_features_api_check_sql, render_features_read_role_check_sql, render_features_verify_sql
    values = parse_env_file(repo_root / ".env")
    membership = _run_postgres_doctor_query(repo_root, connection, render_features_read_role_check_sql(values))
    if membership.returncode:
        return _postgres_query_failure("Features pg_read_all_data membership", membership)
    if not _truthy(_first_output_line(membership.stdout)):
        details = ["DBA/maintenance must grant pg_read_all_data with INHERIT TRUE; this does not bypass RLS."]
        if installed:
            details.append("Run aurea db grant-features, then aurea doctor; without maintenance access it prints minimal DBA SQL.")
        return fail("Features pg_read_all_data inheritance missing", details)
    if installed:
        api = _run_postgres_doctor_query(repo_root, connection, render_features_api_check_sql())
        if api.returncode or not _truthy(_first_output_line(api.stdout)):
            return fail("Features Engine platform SQL API incomplete", ["Check Engine Liquibase migrations and aurea API/outbox objects; rerun aurea db grant-features after repair."])
    result = _run_postgres_doctor_query(repo_root, connection, render_features_verify_sql(values, installed=installed))
    if result.returncode:
        return _postgres_query_failure("Features Engine SQL API and privileges", result)
    if not _truthy(_first_output_line(result.stdout)):
        diagnostic = _run_postgres_doctor_query(repo_root, connection, render_features_verify_sql(values, installed=installed, diagnostic=True))
        if diagnostic.returncode:
            return _postgres_query_failure("Features privilege diagnostics", diagnostic)
        details = [line for line in diagnostic.stdout.splitlines() if line.strip()]
        if "schema public" in diagnostic.stdout:
            details.extend(public_schema_dba_action(values).splitlines())
        if installed:
            details.extend(["Reapply and verify Features grants without restarting services:", "  aurea db grant-features"])
        details.append("If the login has incorrect role restrictions or excessive privileges, ask Engine object owner/DBA to prepare a restricted Features account.")
        return fail("Features Engine DB privileges invalid", details)
    return ok("Features pg_read_all_data inheritance, API/outbox grants and role restrictions configured")


def _check_postgres_service_privileges(repo_root: Path, label: str, connection: PostgresConnection) -> CheckResult:
    result = _run_postgres_doctor_query(
        repo_root,
        connection,
        "select has_database_privilege(current_user, current_database(), 'CONNECT')::text || '|' || has_database_privilege(current_user, current_database(), 'CREATE')::text",
    )
    if result.returncode != 0:
        return _postgres_query_failure(f"PostgreSQL {label} privileges", result)
    can_connect, can_create = _bool_pair(_first_output_line(result.stdout))
    if not can_connect:
        return fail(f"PostgreSQL {label} CONNECT privilege missing", ["Grant CONNECT on the service database to the configured service user."])
    if not can_create:
        return fail(f"PostgreSQL {label} CREATE privilege missing", ["Grant CREATE on the service database; application migrations may need to create objects."])
    return ok(f"PostgreSQL {label} privileges ok")


def _check_postgres_maintenance_privileges(repo_root: Path, connection: PostgresConnection) -> CheckResult:
    result = _run_postgres_doctor_query(
        repo_root,
        connection,
        "select rolsuper::text || '|' || rolcreatedb::text || '|' || rolcreaterole::text from pg_roles where rolname = current_user",
    )
    if result.returncode != 0:
        return _postgres_query_failure("PostgreSQL maintenance privileges", result)
    values = _first_output_line(result.stdout).split("|")
    if len(values) != 3:
        return fail("PostgreSQL maintenance privileges unknown", ["Could not read pg_roles for current_user; installation privileges are not verified."])
    rolsuper, rolcreatedb, rolcreaterole = (_truthy(value) for value in values)
    if rolsuper or (rolcreatedb and rolcreaterole):
        return ok("PostgreSQL maintenance privileges ok")
    return fail("PostgreSQL maintenance privileges insufficient", ["Maintenance user must be superuser or have CREATEDB and CREATEROLE."])


def _check_postgres_fdw_extension(repo_root: Path, connection: PostgresConnection) -> CheckResult:
    result = _run_postgres_doctor_query(
        repo_root,
        connection,
        "select coalesce(installed_version, '') || '|' || coalesce(default_version, '') from pg_available_extensions where name = 'postgres_fdw'",
    )
    if result.returncode != 0:
        return _postgres_query_failure("postgres_fdw extension availability", result)
    line = _first_output_line(result.stdout)
    if not line:
        return fail("postgres_fdw extension unavailable", ["Install PostgreSQL postgres_fdw extension support on the database server."])
    return ok("postgres_fdw extension available", [line])


def _check_keycloak_fdw(repo_root: Path, label: str, connection: PostgresConnection, maintenance_available: bool) -> CheckResult:
    result = _run_postgres_doctor_query(repo_root, connection, KEYCLOAK_FDW_READY_SQL)
    if result.returncode != 0:
        return _postgres_query_failure(f"Keycloak FDW in {label} database", result)
    if _truthy(_first_output_line(result.stdout)):
        return ok(f"Keycloak FDW configured in {label} database")
    details = [f"Keycloak FDW not configured in {label} database."]
    if maintenance_available:
        details.append("Run aurea install or aurea db configure-fdw.")
        return warn(f"Keycloak FDW missing in {label} database", details)
    details.append("If you have maintenance access, provide AUREA_POSTGRES_MAINTENANCE_* and run aurea db configure-fdw.")
    details.append("If you do not have maintenance access, ask a DBA to configure Keycloak FDW manually.")
    return fail(f"Keycloak FDW missing in {label} database", details)


def _check_manager_resolver(repo_root: Path, label: str, connection: PostgresConnection, *, foreign: bool) -> CheckResult:
    schema, kind = ("keycloak", "f") if foreign else ("public", "v")
    relation = f"{schema}.user_manager_organization_view"
    title = f"Manager resolver in {label} database"
    identifiers = {"role": connection.username}
    # Catalog lookup avoids regclass errors for missing objects and distinguishes a
    # native view from an imported foreign table. Check the actual configured login.
    result = _run_postgres_doctor_query(repo_root, connection, f"""
        select c.relkind::text || '|' ||
          has_schema_privilege(current_user, n.oid, 'USAGE')::text || '|' ||
          has_table_privilege(current_user, c.oid, 'SELECT')::text
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = '{schema}' and c.relname = 'user_manager_organization_view'
    """)
    if result.returncode:
        failure = _postgres_query_failure(title, result)
        failure.public_identifiers = identifiers
        return failure
    parts = _first_output_line(result.stdout).split("|")
    if not parts[0] or parts[0] != kind:
        if foreign:
            return fail(title + " foreign table missing", [
                f"Required foreign table: {relation}.",
                "After the Keycloak source view is migrated, run: aurea db configure-fdw",
                "No arguments required; uses .env and PostgreSQL maintenance credentials. Without maintenance access, ask the DBA to configure FDW.",
                "Then retry the failed application migration. Doctor does not repair the database.",
            ], public_identifiers=identifiers)
        return fail(title + " source view missing", [
            f"Required native view: {relation}.",
            "Deploy the Keycloak manager provider and complete its Liquibase migration first.",
            "Reconfiguring FDW cannot create the missing Keycloak source view.",
        ], public_identifiers=identifiers)
    if len(parts) != 3:
        return fail(title + " privileges unknown", ["Could not parse PostgreSQL resolver privileges."], public_identifiers=identifiers)
    if not all(_truthy(value) for value in parts[1:]):
        details = [f"The configured role requires USAGE on schema {schema} and SELECT on {relation}."]
        details.append("Run aurea db configure-fdw with PostgreSQL maintenance access, then retry the migration/read." if foreign
                       else "Ask the Keycloak object owner/DBA to restore source view SELECT and schema USAGE for the configured Keycloak database role.")
        return fail(title + " SELECT/schema privilege missing", details, public_identifiers=identifiers)
    return ok(title + " available with SELECT", public_identifiers=identifiers)


def _run_postgres_doctor_query(repo_root: Path, connection: PostgresConnection, sql: str) -> subprocess.CompletedProcess[str]:
    result = run_psql(repo_root, connection, ["-tAc", sql], input_text="", allow_pull=False)
    if result.returncode and "PostgreSQL diagnostic client configuration is unsafe" in result.stderr:
        raise DockerImageError(result.stderr)
    if result.returncode and "no such image" in (result.stderr or result.stdout).lower():
        raise DockerImageError("PostgreSQL client image is not cached locally. Doctor does not download images; database checks are unverified. Run aurea pull postgresql_client (or aurea install), then rerun aurea doctor.")
    category = classify_docker_error(result.stderr or result.stdout, result.returncode) if result.returncode else None
    if category:
        from .redaction import redact
        raise DockerImageError("\n".join(docker_failure_details(redact(result.stderr or result.stdout, [connection.password]), category)))
    return result


def _postgres_query_failure(title: str, result: subprocess.CompletedProcess[str]) -> CheckResult:
    category = classify_docker_error(result.stderr or result.stdout, result.returncode)
    if category:
        raise DockerImageError("\n".join(docker_failure_details(result.stderr or result.stdout, category)))
    classification = _classify_postgres_error(result.stderr or result.stdout)
    return fail(title, classification)


def _is_missing_postgres_database_or_role(result: subprocess.CompletedProcess[str]) -> bool:
    output = (result.stderr or result.stdout).lower()
    return (
        ("database" in output and "does not exist" in output)
        or ("role" in output and "does not exist" in output)
    )


def _features_database_provisioning_details() -> list[str]:
    return [
        "The Features login in Engine DB is not provisioned yet.",
        "Safe path A - when PostgreSQL maintenance access is available:",
        "  aurea db create features",
        "Safe path B - without maintenance access (recommended for prepared/external PostgreSQL):",
        "  aurea target refresh",
        "  aurea db create features --sql > aurea-features-provisioning.sql",
        "  scp aurea-features-provisioning.sql <db-admin>@<db-host>:/tmp/aurea-features-provisioning.sql",
        "DBA executes on the database server:",
        "  sudo -u postgres psql -d postgres -v ON_ERROR_STOP=1 -f /tmp/aurea-features-provisioning.sql",
        "Before execution, verify that FEATURES_DATABASE_USERNAME/PASSWORD match the existing features role; the SQL may update its password.",
        "It creates or updates only the Features login and grants inherited pg_read_all_data; it does not drop data or change database ownership.",
        "pg_read_all_data is cluster-wide (all databases with CONNECT), read-only and does not bypass RLS.",
        "After the login is ready, install applies Engine-owner grants before starting Features:",
        "  aurea doctor",
        "  aurea install",
    ]


def _is_postgres_connectivity_failure(result: CheckResult) -> bool:
    details = "\n".join(result.details).lower()
    return "dns lookup failed" in details or "connection failed or timed out" in details


def _classify_postgres_error(output: str) -> list[str]:
    text = " ".join(line.strip() for line in output.splitlines() if line.strip())
    lower = text.lower()
    if "could not translate host name" in lower or "name or service not known" in lower or "temporary failure in name resolution" in lower:
        return ["DNS lookup failed for PostgreSQL host.", "Check database hostname in .env from the Docker network perspective."]
    if "connection refused" in lower or "timeout expired" in lower or "operation timed out" in lower or "could not connect to server" in lower:
        return ["PostgreSQL connection failed or timed out.", "Check host, port, firewall, Docker network access, and whether PostgreSQL is running. If PostgreSQL does not listen on 5432, set the port explicitly in .env."]
    if "password authentication failed" in lower:
        return ["PostgreSQL password authentication failed.", "Check the configured PostgreSQL username and password in .env."]
    if "role" in lower and "does not exist" in lower:
        return ["PostgreSQL role does not exist.", "Create the configured role or update the service database username."]
    if "database" in lower and "does not exist" in lower:
        return ["PostgreSQL database does not exist.", "Create the configured database or update the service database URL/name."]
    if "no pg_hba.conf entry" in lower:
        return ["PostgreSQL pg_hba.conf rejects this connection.", "Allow the Aurea/Docker client network, user, database, and SSL mode on the PostgreSQL server."]
    if "permission denied" in lower:
        return ["PostgreSQL permission denied.", "Grant the required database/schema privileges to the configured user."]
    if text:
        return ["PostgreSQL check failed.", text[:240]]
    return ["PostgreSQL check failed without stderr details."]


def _first_output_line(output: str) -> str:
    return next((line.strip() for line in output.splitlines() if line.strip()), "")


def _bool_pair(value: str) -> tuple[bool, bool]:
    parts = value.split("|")
    return (_truthy(parts[0]) if len(parts) > 0 else False, _truthy(parts[1]) if len(parts) > 1 else False)


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"t", "true", "1", "yes", "on"}


def _check_docker_gid(env_path: Path, sock_path: Path = DOCKER_SOCK) -> list[CheckResult]:
    results: list[CheckResult] = []
    socket_gid: str | None = None

    if sock_path.exists():
        try:
            socket_gid = str(sock_path.stat().st_gid)
            results.append(ok("Docker socket exists", inline_detail=f"GID {socket_gid}"))
        except OSError as exc:
            results.append(warn("Docker socket GID could not be read", [str(exc)]))
    else:
        results.append(warn("Docker socket does not exist", [str(sock_path)]))

    if not env_path.exists():
        return results + [warn("DOCKER_GID is not configured", [".env does not exist.", "aurea-release-manager will start, but Docker-based update operations may not work."])]

    docker_gid = parse_env_file(env_path).get(DOCKER_GID, "")
    if not docker_gid:
        details = ["aurea-release-manager will start, but Docker-based update operations may not work."]
        if socket_gid is not None:
            details.append(f"Suggested value: DOCKER_GID={socket_gid}")
        return results + [warn("DOCKER_GID is not configured", details)]

    if not docker_gid.isdigit():
        return results + [fail("DOCKER_GID is not numeric", [f".env DOCKER_GID: {docker_gid}"])]

    if socket_gid is None:
        return results + [ok("DOCKER_GID is numeric", [f".env DOCKER_GID: {docker_gid}"])]

    if docker_gid != socket_gid:
        return results + [
            fail(
                "DOCKER_GID does not match Docker socket group",
                [
                    f".env DOCKER_GID: {docker_gid}",
                    f"/var/run/docker.sock GID: {socket_gid}",
                    f"Suggested fix: update DOCKER_GID in .env to {socket_gid} and recreate aurea-release-manager container",
                ],
            )
        ]

    return results + [ok("DOCKER_GID matches Docker socket group", inline_detail=f"GID {docker_gid}")]


def _check_keycloak_admin_password_note(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    missing = [name for name in ["KEYCLOAK_ADMIN_USERNAME", "KEYCLOAK_ADMIN_PASSWORD"] if not env_values.get(name)]
    if missing:
        return [
            warn(
                "Keycloak bootstrap admin credentials incomplete",
                [
                    "Missing: " + ", ".join(missing),
                    "Existing Keycloak installations may continue to work.",
                    "Full Keycloak bootstrap/reconfiguration may not be available until this is set.",
                ],
            )
        ]

    return [
        info(
            "Keycloak bootstrap admin note",
            [
                "Bootstrap admin variables are used only when Keycloak creates the master realm for the first time.",
                "Existing Keycloak databases keep their existing admin users.",
            ],
            verbose_only=True,
        )
    ]


def _check_managed_postgres_data_volume(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "database" not in profiles:
        return []

    project_name = env_values.get("COMPOSE_PROJECT_NAME") or env_values.get("PROJECT_NAME") or "aurea"
    candidates = [f"{project_name}_aurea-postgresql-data", "aurea_aurea-postgresql-data"]
    for volume_name in dict.fromkeys(candidates):
        try:
            result = run_command(["docker", "volume", "inspect", volume_name], timeout=10)
        except Exception:
            return []
        if result.returncode == 0:
            return [
                info(
                    "Managed PostgreSQL data volume exists",
                    ["Keycloak and PostgreSQL data may already be initialized."],
                    verbose_only=True,
                )
            ]
    return []


def _check_env_format(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    text = env_path.read_text(encoding="utf-8-sig")
    env_values = parse_env_file(env_path)
    results: list[CheckResult] = []

    project_name = env_values.get("PROJECT_NAME")
    if project_name and not is_project_identifier(project_name):
        results.append(
            warn(
                "PROJECT_NAME is not a safe technical identifier",
                [
                    f"Current value: {project_name}",
                    "Recommended format: lowercase letters, digits, dash or underscore, e.g. aurea-local.",
                ],
            )
        )

    unquoted_whitespace = _find_unquoted_env_whitespace(text)
    if unquoted_whitespace:
        results.append(
            warn(
                "`.env` contains an unquoted value with whitespace.",
                [
                    "This may break shell sourcing.",
                    "Lines: " + ", ".join(str(line_number) for line_number in unquoted_whitespace[:5]),
                    "Fix automatically without replacing .env:",
                    "  aurea env repair quote-whitespace",
                ],
            )
        )

    return results


def _check_bootstrap_root_env(env_path: Path, repo_root: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    expected = repo_root.resolve()
    env_values = parse_env_file(env_path)
    current = env_values.get("AUREA_BOOTSTRAP_ROOT", "").strip()
    if not current:
        return [
            warn(
                "AUREA_BOOTSTRAP_ROOT is not configured",
                [
                    f"Expected value: AUREA_BOOTSTRAP_ROOT={expected}",
                    "AUREA_BOOTSTRAP_ROOT tells release-manager where this bootstrap checkout is mounted.",
                    *_bootstrap_root_repair_details(expected),
                ],
            )
        ]

    current_path = Path(current).expanduser().resolve(strict=False)
    if current_path != expected:
        return [
            warn(
                "AUREA_BOOTSTRAP_ROOT points to a different directory",
                [
                    f"Current value: {current}",
                    f"Expected value: AUREA_BOOTSTRAP_ROOT={expected}",
                    "AUREA_BOOTSTRAP_ROOT should match the current bootstrap checkout.",
                    *_bootstrap_root_repair_details(expected),
                ],
            )
        ]

    return [ok("AUREA_BOOTSTRAP_ROOT matches current checkout", inline_detail=str(expected))]


def _bootstrap_root_repair_details(expected: Path) -> list[str]:
    return [
        "Run:",
        f"  aurea env set AUREA_BOOTSTRAP_ROOT {expected}",
    ]


def _check_public_proxy_env(env_path: Path) -> list[CheckResult]:
    if not env_path.exists():
        return []

    env_values = parse_env_file(env_path)
    results: list[CheckResult] = []
    if env_values.get("AUREA_PUBLIC_URL"):
        results.append(ok("AUREA_PUBLIC_URL configured", inline_detail=env_values["AUREA_PUBLIC_URL"]))
    else:
        results.append(warn("AUREA_PUBLIC_URL missing", _public_url_missing_details(env_values)))

    if env_values.get("AUREA_PROXY_HTTP_PORT"):
        results.append(ok("AUREA_PROXY_HTTP_PORT configured", inline_detail=env_values["AUREA_PROXY_HTTP_PORT"]))
    else:
        results.append(
            info(
                "AUREA_PROXY_HTTP_PORT uses default",
                [
                    f"Effective host port: {AUREA_PROXY_HTTP_PORT_DEFAULT}",
                    "compose.yaml uses this default when AUREA_PROXY_HTTP_PORT is not set.",
                    "To make the value explicit in .env:",
                    _set_env_value_command("AUREA_PROXY_HTTP_PORT", AUREA_PROXY_HTTP_PORT_DEFAULT),
                    "Alternative: run aurea init to regenerate standard environment values.",
                ],
                inline_detail=str(AUREA_PROXY_HTTP_PORT_DEFAULT),
            )
        )
    return results


def _public_url_missing_details(env_values: dict[str, str]) -> list[str]:
    details = ["AUREA_PUBLIC_URL is used as the standard public base URL for Aurea."]
    suggested = _suggest_public_url_from_keycloak(env_values.get("KEYCLOAK_SERVER_PATH", ""))
    if suggested:
        details.extend(
            [
                f"Suggested value from KEYCLOAK_SERVER_PATH: {suggested}",
                "Run:",
                f"  aurea config public-url set {suggested}",
            ]
        )
    else:
        details.extend(
            [
                "Run:",
                "  aurea config public-url set https://aurea.example.com",
            ]
        )
    details.append("Alternative: run aurea init to regenerate standard environment values.")
    return details


def _suggest_public_url_from_keycloak(keycloak_server_path: str) -> str:
    value = keycloak_server_path.strip().rstrip("/")
    if not value.startswith(("http://", "https://")):
        return ""
    if value.lower().endswith("/auth"):
        return value[:-len("/auth")]
    return ""


def _set_env_value_command(name: str, value: str) -> str:
    return f"  grep -q '^{name}=' .env && sed -i 's#^{name}=.*#{name}={value}#' .env || printf '\\n{name}={value}\\n' >> .env"


def _check_shell_env_overrides(env_path: Path) -> list[CheckResult]:
    names = shell_env_overrides(env_path)
    if not names:
        return []
    return [warn("Shell environment overrides .env values", shell_env_override_warning_lines(names))]


def _find_unquoted_env_whitespace(text: str) -> list[int]:
    line_numbers: list[int] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        _key, value = line.split("=", 1)
        value = value.strip()
        if not value or value.startswith(("'", '"')):
            continue
        if any(char.isspace() for char in value):
            line_numbers.append(line_number)
    return line_numbers


def _compose_has_running_services(compose_path: Path) -> bool:
    if not compose_path.exists():
        return False
    try:
        result = run_command(["docker", "compose", "ps", "--services", "--filter", "status=running"], timeout=10)
    except Exception:
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _print_result(result: CheckResult, use_color: bool) -> None:
    console = CliConsole(color="always" if use_color else "never")
    console.print_check(result)


def _display_details(result: CheckResult) -> list[str]:
    return display_details(result)


def _should_color(mode: str) -> bool:
    if mode == "never" or os.environ.get("NO_COLOR") is not None:
        return False
    if mode == "always":
        return True
    return sys.stdout.isatty()


def _section(title: str, use_color: bool) -> str:
    text = f"== {title} =="
    return f"\033[1m{text}\033[0m" if use_color else text


def _print_banner(use_color: bool) -> None:
    # Kept as a compatibility hook for older tests/integrations. The default
    # doctor output now uses the compact shared Aurea header instead of the
    # previous large ASCII art banner.
    return None


def _status(status: str, use_color: bool) -> str:
    return plain_status(status, use_color=use_color)


def _supports_unicode() -> bool:
    encoding = (sys.stdout.encoding or "").lower()
    return "utf" in encoding
