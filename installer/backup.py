from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Sequence

from .cli_ui import CliConsole, DIM_STYLE, InstallProgress, StepExecution, extract_warning_lines, redact_sensitive_output, report_step_message, step_reporting
from .env_file import parse_env_file
from .postgres_bootstrap import (
    FEATURES_FUNCTIONS,
    VALID_IDENTIFIER,
    BootstrapError,
    render_engine_runtime_schema_grants_sql,
    render_runtime_public_schema_grants_sql,
    run_psql,
)
from .postgres_config import (
    DATABASE_SERVICES,
    MANAGED_POSTGRES_SERVICE,
    OWNED_DATABASE_SERVICES,
    RLS_DATABASE_SERVICES,
    PostgresConfigError,
    PostgresConnection,
    ServiceDatabaseConnection,
    admin_connection_from_env,
    bpmn_enabled,
    has_compose_managed_postgres,
    liquibase_connection_for_service,
    service_connections_from_env,
)
from .process import REPO_ROOT
from .redaction import redact
from .targets import (
    TargetMetadata, ensure_target_is_deployable, print_no_active_installation_target,
    read_active_target, target_display_path,
)


CONFIG_BACKUP_FILES = (
    ".env",
    ".aurea-initial-access.env",
    ".override-compose.yaml",
    "docker-compose.override.yaml",
    "compose.override.yaml",
    "override-compose.yaml",
)

DATABASE_DUMP_FORMAT = "postgresql-custom"
DATABASE_DUMP_OPTIONS = {
    "format": "custom",
    "no_owner": False,
    "no_privileges": False,
    "restore_tool": "pg_restore",
    "restore_clean": False,
    "if_exists": False,
    "preclean_application_schemas": True,
    "preclean_large_objects": True,
    "exclude_database_infrastructure": True,
    "preflight_foreign_key_integrity": True,
}
DEFAULT_BACKUP_DIR = Path(".aurea") / "backups"
DEFAULT_BACKUP_SECTIONS = ("config", "databases", "volumes")
SELECTED_VOLUME_SPECS = (
    ("aurea-rabbitmq-data", "aurea-rabbitmq", "/var/lib/rabbitmq"),
    ("aurea-release-manager-home", "aurea-release-manager", "/home/javauser"),
)
CHECKSUM_READ_CHUNK_SIZE = 1024 * 1024
DATABASE_INFRASTRUCTURE_SCHEMAS = ("cron",)
PROJECT_SCHEMA_PATTERN = r"^p_[a-z0-9_]{1,8}_[a-z2-7]{5}$"
ENGINE_PROJECT_BACKUP_KEY = "engine_project_schema_backup"
ENGINE_ROLE_VARIABLES = (
    "ENGINE_DATABASE_USERNAME",
    "ENGINE_RUNTIME_DATABASE_USERNAME",
    "ENGINE_PROJECT_MIGRATION_USERNAME",
    "FEATURES_DATABASE_USERNAME",
)
FK_INTEGRITY_MAX_NOT_VALID_VIOLATIONS = 20
FK_INTEGRITY_MAX_ORPHAN_VIOLATIONS = 20
FK_INTEGRITY_ERROR_DISPLAY_LIMIT_PER_GROUP = 10
BACKUP_DATABASE_SERVICES = OWNED_DATABASE_SERVICES
ARCHIVE_DATABASE_SERVICES = [*DATABASE_SERVICES, "notification"]


@dataclass(frozen=True)
class BackupOptions:
    config_only: bool = False
    database_only: bool = False
    volumes_only: bool = False
    no_volumes: bool = False
    databases: tuple[str, ...] = ()
    output_dir: Path | None = None
    name: str | None = None
    plain_output: bool = False
    exclude_large_objects: bool = False


@dataclass(frozen=True)
class BackupResult:
    archive_path: Path
    sections: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class _BackupStep:
    label: str
    running_label: str
    action: Callable[[], None]


@dataclass(frozen=True)
class _ForeignKeyIntegrityViolation:
    violation_type: str
    child_schema: str
    child_table: str
    constraint_name: str
    parent_schema: str
    parent_table: str
    sample_key: str


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class RestoreOptions:
    archive_path: Path
    config_only: bool = False
    database_only: bool = False
    volumes_only: bool = False
    no_volumes: bool = False
    databases: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    dry_run: bool = False
    yes: bool = False
    force_running: bool = False
    allow_target_mismatch: bool = False
    plain_output: bool = False


@dataclass(frozen=True)
class RestorePlan:
    archive_path: Path
    target_path: str
    sections: tuple[str, ...]
    config_files: tuple[str, ...]
    databases: tuple[str, ...]
    volumes: tuple[str, ...]


@dataclass(frozen=True)
class _VerifiedBackup:
    root: Path
    manifest: dict[str, object]
    plan: RestorePlan


def run_backup_create(options: BackupOptions, repo_root: Path | None = None) -> int:
    root = repo_root or REPO_ROOT
    try:
        result = create_backup(options, root)
    except BackupError as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1
    except PostgresConfigError as exc:
        print(f"Backup failed: PostgreSQL configuration error: {exc}", file=sys.stderr)
        return 1

    print()
    print("Backup created successfully:")
    print(f"  {result.archive_path}")
    if result.warnings:
        print()
        print("Warnings recorded in manifest:")
        for warning in result.warnings:
            print(f"  - {warning}")
    return 0


def run_backup_restore(options: RestoreOptions, repo_root: Path | None = None) -> int:
    root = repo_root or REPO_ROOT
    console = _restore_console(options)
    try:
        restore_backup(options, root)
    except BackupError as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        return 1
    except PostgresConfigError as exc:
        print(f"Restore failed: PostgreSQL configuration error: {exc}", file=sys.stderr)
        return 1

    if options.dry_run:
        console.print_success_block("Restore dry run completed", ["No changes were made."])
    else:
        console.print_success_block("Restore completed successfully", ["Run aurea doctor before starting the environment."])
    return 0


def _backup_target(repo_root: Path, *, allow_target_mismatch: bool = False) -> TargetMetadata | None:
    try:
        target = read_active_target(repo_root)
    except (OSError, UnicodeError) as exc:
        if allow_target_mismatch:
            return None
        raise BackupError("cannot read the active installation target") from exc
    if target is not None and not ensure_target_is_deployable(target, compose_path=repo_root / "compose.yaml"):
        raise BackupError("active target is incompatible with this installer")
    return target


def restore_backup(options: RestoreOptions, repo_root: Path) -> RestorePlan:
    active_target = _backup_target(repo_root, allow_target_mismatch=options.allow_target_mismatch)
    archive_path = options.archive_path if options.archive_path.is_absolute() else repo_root / options.archive_path
    if not archive_path.is_file():
        raise BackupError(f"backup archive was not found: {archive_path}")

    with tempfile.TemporaryDirectory(prefix=".aurea-restore-", dir=repo_root / ".aurea" if (repo_root / ".aurea").is_dir() else None) as temp_name:
        verified = _extract_verified_backup(archive_path, Path(temp_name), options)
        plan = verified.plan
        _print_restore_plan(plan, options, verified.manifest, active_target)
        _check_restore_target(active_target, plan.target_path, options)
        _check_restore_running_services(repo_root, options, plan)
        if options.dry_run:
            return plan
        _confirm_restore(options)
        _apply_restore(verified, options, repo_root)
        return plan


def create_backup(options: BackupOptions, repo_root: Path) -> BackupResult:
    sections = _resolve_sections(options)
    target = _backup_target(repo_root)
    if target is None:
        print_no_active_installation_target()
        raise BackupError("active installation target is required")

    env_path = repo_root / ".env"
    env_values = parse_env_file(env_path) if env_path.is_file() else {}
    if "databases" in sections and not env_path.is_file():
        raise BackupError(".env is required for database backup")

    database_connections: list[ServiceDatabaseConnection] = []
    if "databases" in sections:
        database_connections = _ordered_service_connections(service_connections_from_env(env_values, BACKUP_DATABASE_SERVICES))
        database_connections = _filter_backup_databases(database_connections, options.databases)

    command_env = _command_env(env_values, options.plain_output)
    output_dir = _resolve_output_dir(options.output_dir, repo_root)
    output_dir.mkdir(parents=True, exist_ok=True)
    _chmod_private(output_dir, directory=True)

    created_at = datetime.now().astimezone()
    archive_path = _archive_path(output_dir, created_at, options.name)
    _ensure_archive_path_available(archive_path)
    warnings: list[str] = []
    runtime: dict[str, object] = {}

    header_lines = [
        f"target: {target_display_path(target)}",
        f"sections: {', '.join(sections)}",
        f"output: {archive_path}",
        "Backup archives may contain secrets. Store them securely.",
    ]
    console = CliConsole()

    with tempfile.TemporaryDirectory(prefix=".aurea-backup-", dir=output_dir) as temp_name:
        staging_dir = Path(temp_name) / "payload"
        staging_dir.mkdir(parents=True)
        _chmod_private(Path(temp_name), directory=True)
        _chmod_private(staging_dir, directory=True)

        def prepare_scope() -> None:
            if any(section in sections for section in ("databases", "volumes")):
                _check_running_services(repo_root, command_env, sections, warnings)
            if "volumes" in sections:
                config = _compose_config_json(repo_root, command_env)
                runtime["compose_config"] = config
                runtime["declared_volumes"] = _declared_volumes(config, repo_root, command_env)
            if "databases" in sections:
                _estimate_database_sizes(repo_root, database_connections, command_env, runtime)

        def write_metadata() -> None:
            roles = {db.service: _database_roles(db.service, env_values) for db in database_connections
                     if db.service != "engine" or ENGINE_PROJECT_BACKUP_KEY not in runtime}
            _write_manifest(staging_dir, created_at, target, sections, warnings, roles, runtime.get(ENGINE_PROJECT_BACKUP_KEY))
            _write_checksums(staging_dir)
            report_step_message("Manifest and checksums are ready.")

        steps: list[_BackupStep] = [
            _BackupStep("Analyze backup scope", "Checking target, services and estimated database sizes...", prepare_scope),
        ]
        if "config" in sections:
            steps.append(_BackupStep("Copy local configuration", "Collecting local .env and compose override files...", lambda: _backup_config(repo_root, staging_dir, warnings)))
        if "databases" in sections:
            for service in database_connections:
                label = f"Dump database: {service.service}"
                steps.append(
                    _BackupStep(
                        label,
                        _database_running_label(service.service, runtime),
                        lambda service=service: _backup_database_service(
                            repo_root,
                            staging_dir,
                            service,
                            env_values,
                            command_env,
                            warnings,
                            options.exclude_large_objects,
                            runtime,
                        ),
                    )
                )
        if "volumes" in sections:
            for logical_name, service_name, mount_path in SELECTED_VOLUME_SPECS:
                steps.append(
                    _BackupStep(
                        f"Backup volume: {logical_name}",
                        "Streaming selected Docker named volume to gzip archive...",
                        lambda logical_name=logical_name, service_name=service_name, mount_path=mount_path: _backup_volume_spec(
                            repo_root,
                            staging_dir,
                            logical_name,
                            service_name,
                            mount_path,
                            env_values,
                            command_env,
                            warnings,
                            runtime,
                        ),
                    )
                )
        steps.append(_BackupStep("Write backup metadata", "Writing manifest and checksums...", write_metadata))
        steps.append(_BackupStep("Create archive", "Compressing staged backup payload into final archive...", lambda: _create_archive(staging_dir, archive_path)))

        with console.install_progress(
            "Aurea Backup",
            header_lines,
            len(steps),
            live=not options.plain_output,
            activity_title="Creating backup",
        ) as progress:
            for index, step in enumerate(steps, start=1):
                _run_backup_step(progress, index, len(steps), step, warnings)

    _chmod_private(archive_path, directory=False)
    return BackupResult(archive_path=archive_path, sections=sections, warnings=tuple(warnings))


def _run_backup_step(progress: InstallProgress, index: int, total: int, step: _BackupStep, warnings: list[str]) -> None:
    reporter = progress.step_started(index, total, step.label, step.running_label)
    started = time.monotonic()
    stdout = io.StringIO()
    stderr = io.StringIO()
    warning_start = len(warnings)
    error: BaseException | None = None
    try:
        with step_reporting(reporter):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                step.action()
        exit_code = 0
    except BaseException as exc:
        error = exc
        exit_code = 1
    captured_stdout = redact_sensitive_output(stdout.getvalue())
    captured_stderr = redact_sensitive_output(stderr.getvalue())
    step_warnings = _display_warnings(warnings[warning_start:]) + extract_warning_lines(captured_stdout, captured_stderr)
    progress.step_finished(
        StepExecution(
            exit_code=exit_code,
            stdout=captured_stdout,
            stderr=captured_stderr,
            duration_seconds=time.monotonic() - started,
            warnings=step_warnings,
            error_message=str(error) if error else "",
        )
    )
    if error is not None:
        raise error


def _display_warnings(codes: Sequence[str]) -> list[str]:
    display: list[str] = []
    for code in codes:
        if code == "services-were-running":
            display.append("Services were running; backup consistency is per database/volume only.")
        elif code == "services-running-state-unknown":
            display.append("Could not check whether Docker Compose services are running.")
        elif code == "no-config-files-found":
            display.append("No local configuration files were found.")
        elif code.startswith("database-dump-used-admin-connection:"):
            display.append(f"Used admin/maintenance credentials to dump {code.split(':', 1)[1]}.")
        elif code.startswith("database-large-objects-excluded:"):
            display.append(f"Excluded PostgreSQL large objects from {code.split(':', 1)[1]} dump.")
        elif code.startswith("volume-not-declared:"):
            display.append(f"Docker volume is not declared: {code.split(':', 1)[1]}.")
        elif code.startswith("volume-not-found:"):
            display.append(f"Docker volume was not found: {code.split(':', 1)[1]}.")
        else:
            display.append(code)
    return display



def _resolve_sections(options: BackupOptions) -> tuple[str, ...]:
    only_flags = [options.config_only, options.database_only, options.volumes_only]
    if sum(1 for flag in only_flags if flag) > 1:
        raise BackupError("use at most one of --config-only, --database-only or --volumes-only")
    if options.volumes_only and options.no_volumes:
        raise BackupError("--volumes-only cannot be combined with --no-volumes")
    if options.databases and (options.config_only or options.volumes_only):
        raise BackupError("--database can only be used when database backups are included")
    if options.config_only:
        return ("config",)
    if options.databases and not options.no_volumes:
        return ("databases",)
    if options.database_only:
        return ("databases",)
    if options.volumes_only:
        return ("volumes",)
    if options.no_volumes:
        return ("config", "databases")
    return DEFAULT_BACKUP_SECTIONS


def _resolve_output_dir(output_dir: Path | None, repo_root: Path) -> Path:
    if output_dir is None:
        return repo_root / DEFAULT_BACKUP_DIR
    return output_dir if output_dir.is_absolute() else repo_root / output_dir


def _archive_path(output_dir: Path, created_at: datetime, name: str | None) -> Path:
    timestamp = created_at.strftime("%Y%m%d-%H%M%S")
    suffix = f"-{_safe_name(name)}" if name else ""
    return output_dir / f"aurea-backup-{timestamp}{suffix}.tar.gz"


def _ensure_archive_path_available(archive_path: Path) -> None:
    if archive_path.exists():
        raise BackupError(f"backup archive already exists: {archive_path}")


def _safe_name(value: str | None) -> str:
    if value is None:
        return ""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-._")
    if not safe:
        raise BackupError("backup name contains no usable characters")
    return safe


def _backup_config(repo_root: Path, staging_dir: Path, warnings: list[str]) -> None:
    config_dir = staging_dir / "config"
    copied = 0
    copied_names: list[str] = []
    for relative_name in CONFIG_BACKUP_FILES:
        source = repo_root / relative_name
        if not source.is_file():
            continue
        destination = config_dir / relative_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied += 1
        copied_names.append(relative_name)
    if copied == 0:
        warnings.append("no-config-files-found")
        report_step_message("No local configuration files matched the backup allow-list.")
        return
    report_step_message(f"Copied {copied} file(s): {', '.join(copied_names)}")


def _check_running_services(repo_root: Path, command_env: dict[str, str], sections: Sequence[str], warnings: list[str]) -> None:
    running_services = _running_services(repo_root, command_env)
    if running_services is None:
        warnings.append("services-running-state-unknown")
        report_step_message("Could not verify Docker Compose running state.")
        return
    if not running_services:
        report_step_message("No running Aurea services detected.")
        return

    warnings.append("services-were-running")
    preview = ", ".join(running_services[:8])
    suffix = f" and {len(running_services) - 8} more" if len(running_services) > 8 else ""
    report_step_message(f"Detected {len(running_services)} running service(s): {preview}{suffix}.")
    if "volumes" in sections:
        report_step_message("Volume backup consistency depends on whether owning services write during backup.")


def _estimate_database_sizes(
    repo_root: Path,
    connections: Sequence[ServiceDatabaseConnection],
    command_env: dict[str, str],
    runtime: dict[str, object],
) -> None:
    estimates: dict[str, int] = {}
    for service in connections:
        estimate = _estimate_database_size(repo_root, service, command_env)
        if estimate is not None:
            estimates[service.service] = estimate
    runtime["database_size_estimates"] = estimates
    if estimates:
        total = sum(estimates.values())
        report_step_message(f"Estimated logical database source size: {_format_bytes(total)}.")
    elif connections:
        report_step_message("Database size estimates are unavailable; backup will continue without them.")


def _pg_client(tool: str, connection: PostgresConnection | None = None) -> list[str]:
    command = ["docker", "compose", "run", "--rm", "--no-deps", "-T"]
    if connection:
        command.extend([
            "-e", f"PGHOST={connection.host}", "-e", f"PGPORT={connection.port}",
            "-e", f"PGDATABASE={connection.database}", "-e", f"PGUSER={connection.username}",
            "-e", "PGPASSWORD", "-e", "PGSSLMODE=disable", "-e", "PGCONNECT_TIMEOUT=20",
        ])
    return [*command, "--entrypoint", tool, "aurea-postgresql-client"]


def _estimate_database_size(repo_root: Path, service: ServiceDatabaseConnection, command_env: dict[str, str]) -> int | None:
    connection = service.connection
    command = [*_pg_client("psql", connection), "-XqAtc", "select pg_database_size(current_database())"]
    try:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env=dict(command_env, PGPASSWORD=connection.password),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    try:
        return int((completed.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None


def _database_running_label(service_name: str, runtime: dict[str, object]) -> str:
    estimates = runtime.get("database_size_estimates")
    if isinstance(estimates, dict):
        size = estimates.get(service_name)
        if isinstance(size, int):
            return f"Streaming PostgreSQL custom dump ({_format_bytes(size)} source estimate)..."
    return "Streaming PostgreSQL custom dump..."


def _backup_database_service(
    repo_root: Path,
    staging_dir: Path,
    service: ServiceDatabaseConnection,
    env_values: dict[str, str],
    command_env: dict[str, str],
    warnings: list[str],
    exclude_large_objects: bool,
    runtime: dict[str, object],
) -> None:
    database_dir = staging_dir / "db"
    database_dir.mkdir(parents=True, exist_ok=True)
    destination = database_dir / f"{service.service}.dump"
    estimate = _database_size_estimate(service.service, runtime)
    if estimate is not None:
        report_step_message(f"Source estimate: {_format_bytes(estimate)}; writing db/{service.service}.dump.")
    else:
        report_step_message(f"Writing db/{service.service}.dump.")
    dump_service = liquibase_connection_for_service(env_values, service)
    projects = _read_project_schema_owners(repo_root, dump_service) if service.service == "engine" else {}
    if projects:
        if exclude_large_objects:
            raise BackupError("--exclude-large-objects is not supported for Engine backups containing project schemas.")
        roles = _database_roles("engine", env_values, projects=True)
        if any(owner != roles["ENGINE_PROJECT_MIGRATION_USERNAME"] for owner in projects.values()):
            raise BackupError("Project schemas must be owned by the configured migration login.")
        dump_service = _maintenance_service(service, env_values, required=True)
        if not _database_json_query(repo_root, dump_service,
                "select to_json(rolsuper or rolbypassrls) from pg_roles where rolname = current_user"):
            raise BackupError("Engine backup with project schemas requires maintenance access that bypasses RLS.")
        _check_project_schema_infrastructure(repo_root, dump_service)
        runtime[ENGINE_PROJECT_BACKUP_KEY] = roles
        warnings.append("database-dump-used-admin-connection:engine")
    _check_database_foreign_key_integrity(repo_root, dump_service, command_env)
    try:
        _run_pg_dump(repo_root, dump_service, destination, command_env, exclude_large_objects=exclude_large_objects)
    except BackupError as exc:
        if projects or not _is_database_permission_error(str(exc)):
            raise
        admin_service = _maintenance_service(dump_service, env_values)
        if admin_service == dump_service:
            raise
        warnings.append(f"database-dump-used-admin-connection:{service.service}")
        report_step_message("Service user cannot read all database objects; retrying with admin/maintenance credentials.")
        _run_pg_dump(repo_root, admin_service, destination, command_env, exclude_large_objects=exclude_large_objects)
    if exclude_large_objects:
        warnings.append(f"database-large-objects-excluded:{service.service}")
    if service.service == "engine":
        toc = _pg_restore_toc_list(repo_root, dump_service, destination, command_env)
        if set(projects) != _project_schemas(_schemas_from_toc(toc)):
            raise BackupError("Project schema inventory changed during Engine backup. Stop application services and retry.")
    report_step_message(f"Custom dump size: {_format_bytes(destination.stat().st_size)}.")


def _database_json_query(repo_root: Path, service: ServiceDatabaseConnection, sql: str):
    try:
        result = run_psql(repo_root, service.connection, ["-X", "-qAt", "-c", sql], input_text="")
    except BootstrapError as exc:
        raise BackupError(str(exc)) from exc
    if result.returncode:
        raise BackupError(f"Could not inspect {service.service} database: "
                          + _redact((result.stderr or result.stdout).strip(), [service.connection.password]))
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise BackupError(f"Invalid PostgreSQL catalog response for {service.service}.") from exc


def _read_project_schema_owners(repo_root: Path, service: ServiceDatabaseConnection) -> dict[str, str]:
    return _database_json_query(repo_root, service, f"""
        select coalesce(json_object_agg(nspname, pg_get_userbyid(nspowner)), '{{}}'::json)
        from pg_namespace where nspname ~ '{PROJECT_SCHEMA_PATTERN}'
    """)


def _check_project_schema_infrastructure(repo_root: Path, service: ServiceDatabaseConnection) -> None:
    unsupported = _database_json_query(repo_root, service, f"""
        select to_json(exists (
            select 1 from pg_namespace n where n.nspname ~ '{PROJECT_SCHEMA_PATTERN}' and (
                exists (select 1 from pg_class c where c.relnamespace = n.oid and c.relkind = 'f')
                or exists (select 1 from pg_extension e where e.extnamespace = n.oid)
                or exists (select 1 from pg_depend d
                    cross join lateral pg_identify_object(d.classid, d.objid, d.objsubid) o
                    where d.deptype = 'e' and o.schema = n.nspname)
            )
        ))
    """)
    if unsupported:
        raise BackupError("Project schemas containing foreign tables or extension objects require a DBA-managed backup/restore.")


def _maintenance_service(service: ServiceDatabaseConnection, env_values: dict[str, str], *, required: bool = False) -> ServiceDatabaseConnection:
    try:
        maintenance = admin_connection_from_env(env_values)
    except PostgresConfigError:
        if required:
            raise
        return service
    if maintenance is None:
        if required:
            raise BackupError("Engine backup/restore with project schemas requires PostgreSQL maintenance credentials. "
                              "Configure maintenance access or ask the DBA to perform the operation.")
        return service
    if (maintenance.host, maintenance.port) != (service.connection.host, service.connection.port):
        raise BackupError(f"PostgreSQL maintenance connection does not point to the {service.service} database server.")
    return replace(service, connection=replace(maintenance, database=service.connection.database))


def _database_roles(service: str, values: dict[str, str], *, projects: bool = False) -> dict[str, str]:
    if service == "engine":
        roles = {key: values[key] for key in ENGINE_ROLE_VARIABLES if values.get(key)}
        if not projects:
            roles.pop("ENGINE_PROJECT_MIGRATION_USERNAME", None)
        elif len(set(roles.values())) != len(ENGINE_ROLE_VARIABLES):
            raise BackupError("Engine project backup/restore requires distinct, configured Engine, runtime, Features and migration roles.")
        return roles
    login = f"{service.upper()}_DATABASE_USERNAME"
    roles = {login: values.get(login, "")}
    if service in RLS_DATABASE_SERVICES:
        owner = f"{service.upper()}_LIQUIBASE_USER"
        roles[owner] = values.get(owner) or roles[login]
    return roles


def _role_mapping(source: object, target: dict[str, str]) -> dict[str, str]:
    if not isinstance(source, dict) or not source or not source.keys() <= target.keys():
        raise BackupError("Missing or incompatible database role configuration. Check the backup and target .env.")
    for key, name in (*source.items(), *target.items()):
        if not isinstance(name, str) or not VALID_IDENTIFIER.fullmatch(name) or len(name) > 63:
            raise BackupError(f"Invalid database role name for {key}.")
    mapping = {}
    for key, old in source.items():
        new = target[key]
        if mapping.setdefault(old, new) != new or len(set(mapping.values())) != len(mapping):
            raise BackupError("Cannot merge or split PostgreSQL roles during restore.")
    return {old: new for old, new in mapping.items() if old != new}


def _database_size_estimate(service_name: str, runtime: dict[str, object]) -> int | None:
    estimates = runtime.get("database_size_estimates")
    if not isinstance(estimates, dict):
        return None
    value = estimates.get(service_name)
    return value if isinstance(value, int) else None


def _ordered_service_connections(connections: Sequence[ServiceDatabaseConnection]) -> list[ServiceDatabaseConnection]:
    order = {service: index for index, service in enumerate(DATABASE_SERVICES)}
    return sorted(connections, key=lambda item: order.get(item.service, len(order)))


def _filter_backup_databases(
    connections: Sequence[ServiceDatabaseConnection],
    selected_databases: Sequence[str],
) -> list[ServiceDatabaseConnection]:
    if not selected_databases:
        return list(connections)
    available = {connection.service for connection in connections}
    unknown = [service for service in selected_databases if service not in available]
    if unknown:
        supported = ", ".join(BACKUP_DATABASE_SERVICES)
        raise BackupError(f"unknown database service for backup: {', '.join(unknown)}. Supported services: {supported}")
    selected = set(selected_databases)
    return [connection for connection in connections if connection.service in selected]


def _check_database_foreign_key_integrity(
    repo_root: Path,
    service: ServiceDatabaseConnection,
    command_env: dict[str, str],
) -> None:
    report_step_message("Checking PostgreSQL foreign key integrity before dump.")
    violations = _database_foreign_key_integrity_violations(repo_root, service, command_env)
    if not violations:
        report_step_message("Foreign key integrity check passed.")
        return
    raise BackupError(_format_foreign_key_integrity_error(service.service, violations))


def _database_foreign_key_integrity_violations(
    repo_root: Path,
    service: ServiceDatabaseConnection,
    command_env: dict[str, str],
) -> list[_ForeignKeyIntegrityViolation]:
    connection = service.connection
    command = [*_pg_client("psql", connection), "-XqAt", "-v", "ON_ERROR_STOP=1", "-F", "\t",
               "-c", _foreign_key_integrity_check_sql()]
    completed = subprocess.run(
        command,
        cwd=repo_root,
        env=dict(command_env, PGPASSWORD=connection.password),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if completed.returncode != 0:
        raise BackupError(
            f"foreign key integrity check failed for {service.service}: "
            f"{_redact(completed.stderr.strip(), [connection.password]) or 'unknown error'}"
        )
    return _parse_foreign_key_integrity_violations(completed.stdout)


def _foreign_key_integrity_check_sql() -> str:
    return rf'''
create temp table aurea_fk_integrity_violations (
  violation_type text not null,
  child_schema text not null,
  child_table text not null,
  constraint_name text not null,
  parent_schema text not null,
  parent_table text not null,
  sample_key jsonb
) on commit drop;

do $$
declare
  fk record;
  child_all_not_null text;
  child_all_null text;
  parent_predicate text;
  sample_expr text;
  violation_predicate text;
  sample_key jsonb;
  not_valid_limit integer := {FK_INTEGRITY_MAX_NOT_VALID_VIOLATIONS};
  orphan_limit integer := {FK_INTEGRITY_MAX_ORPHAN_VIOLATIONS};
begin
  for fk in
    with fk_columns as (
      select
        con.oid as constraint_oid,
        array_agg(child_att.attname order by child_key.ordinality) as child_columns,
        array_agg(parent_att.attname order by child_key.ordinality) as parent_columns
      from pg_constraint con
      join unnest(con.conkey) with ordinality as child_key(attnum, ordinality) on true
      join unnest(con.confkey) with ordinality as parent_key(attnum, ordinality) on parent_key.ordinality = child_key.ordinality
      join pg_attribute child_att on child_att.attrelid = con.conrelid and child_att.attnum = child_key.attnum
      join pg_attribute parent_att on parent_att.attrelid = con.confrelid and parent_att.attnum = parent_key.attnum
      where con.contype = 'f'
      group by con.oid
    )
    select
      con.oid as constraint_oid,
      con.conname as constraint_name,
      con.convalidated,
      con.confmatchtype,
      child_ns.nspname as child_schema,
      child_rel.relname as child_table,
      parent_ns.nspname as parent_schema,
      parent_rel.relname as parent_table,
      fk_columns.child_columns,
      fk_columns.parent_columns
    from pg_constraint con
    join pg_class child_rel on child_rel.oid = con.conrelid
    join pg_namespace child_ns on child_ns.oid = child_rel.relnamespace
    join pg_class parent_rel on parent_rel.oid = con.confrelid
    join pg_namespace parent_ns on parent_ns.oid = parent_rel.relnamespace
    join fk_columns on fk_columns.constraint_oid = con.oid
    where con.contype = 'f'
      and child_ns.nspname <> 'information_schema'
      and parent_ns.nspname <> 'information_schema'
      and child_ns.nspname not like 'pg\_%'
      and parent_ns.nspname not like 'pg\_%'
      and child_rel.relkind in ('r', 'p')
      and parent_rel.relkind in ('r', 'p')
      and not exists (
        select 1
        from pg_depend d
        where d.classid = 'pg_constraint'::regclass
          and d.objid = con.oid
          and d.deptype = 'e'
      )
      and not exists (
        select 1
        from pg_depend d
        where d.classid = 'pg_class'::regclass
          and d.objid in (child_rel.oid, parent_rel.oid)
          and d.deptype = 'e'
      )
    order by child_ns.nspname, child_rel.relname, con.conname
  loop
    if not fk.convalidated and (
      select count(*)
      from aurea_fk_integrity_violations
      where violation_type = 'not_valid'
    ) < not_valid_limit then
      insert into aurea_fk_integrity_violations (
        violation_type,
        child_schema,
        child_table,
        constraint_name,
        parent_schema,
        parent_table,
        sample_key
      ) values (
        'not_valid',
        fk.child_schema,
        fk.child_table,
        fk.constraint_name,
        fk.parent_schema,
        fk.parent_table,
        null
      );
    end if;

    if (
      select count(*)
      from aurea_fk_integrity_violations
      where violation_type = 'orphan'
    ) < orphan_limit then
      select string_agg(format('c.%I is not null', col), ' and ')
        into child_all_not_null
      from unnest(fk.child_columns) as col;

      select string_agg(format('c.%I is null', col), ' and ')
        into child_all_null
      from unnest(fk.child_columns) as col;

      select string_agg(format('p.%I = c.%I', parent_col, child_col), ' and ')
        into parent_predicate
      from unnest(fk.parent_columns, fk.child_columns) as cols(parent_col, child_col);

      select 'jsonb_build_object(' || string_agg(format('%L, c.%I', col, col), ', ') || ')'
        into sample_expr
      from unnest(fk.child_columns) as col;

      if fk.confmatchtype = 'f' then
        violation_predicate := format(
          'not (%s) and (not (%s) or not exists (select 1 from %I.%I p where %s))',
          child_all_null,
          child_all_not_null,
          fk.parent_schema,
          fk.parent_table,
          parent_predicate
        );
      else
        violation_predicate := format(
          '(%s) and not exists (select 1 from %I.%I p where %s)',
          child_all_not_null,
          fk.parent_schema,
          fk.parent_table,
          parent_predicate
        );
      end if;

      execute format(
        'select %s from %I.%I c where %s limit 1',
        sample_expr,
        fk.child_schema,
        fk.child_table,
        violation_predicate
      ) into sample_key;

      if sample_key is not null then
        insert into aurea_fk_integrity_violations (
          violation_type,
          child_schema,
          child_table,
          constraint_name,
          parent_schema,
          parent_table,
          sample_key
        ) values (
          'orphan',
          fk.child_schema,
          fk.child_table,
          fk.constraint_name,
          fk.parent_schema,
          fk.parent_table,
          sample_key
        );
      end if;
    end if;

    exit when
      (select count(*) from aurea_fk_integrity_violations where violation_type = 'not_valid') >= not_valid_limit
      and
      (select count(*) from aurea_fk_integrity_violations where violation_type = 'orphan') >= orphan_limit;
  end loop;
end $$;

copy (
  select
    violation_type,
    child_schema,
    child_table,
    constraint_name,
    parent_schema,
    parent_table,
    coalesce(sample_key::text, '') as sample_key
  from aurea_fk_integrity_violations
  order by violation_type, child_schema, child_table, constraint_name
) to stdout with delimiter E'\t';
'''.strip()

def _parse_foreign_key_integrity_violations(output: str) -> list[_ForeignKeyIntegrityViolation]:
    violations: list[_ForeignKeyIntegrityViolation] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        parts = line.split("	", 6)
        if len(parts) != 7:
            continue
        violations.append(_ForeignKeyIntegrityViolation(*parts))
    return violations


def _format_foreign_key_integrity_error(service_name: str, violations: Sequence[_ForeignKeyIntegrityViolation]) -> str:
    not_valid = [violation for violation in violations if violation.violation_type == "not_valid"]
    orphans = [violation for violation in violations if violation.violation_type == "orphan"]
    lines = [
        f"database foreign key integrity check failed for {service_name}:",
        f"  detected at least {len(violations)} foreign key issue(s) before pg_dump.",
        "  Fix orphan rows and validate constraints before creating a relationally safe backup.",
    ]

    if not_valid:
        lines.extend(_format_foreign_key_integrity_group("NOT VALID constraints", not_valid))
    if orphans:
        lines.extend(_format_foreign_key_integrity_group("Orphan row samples", orphans))

    lines.extend(
        [
            "  Suggested next step:",
            "    run a FK orphan diagnostic query on the affected database, clean obsolete rows, then run ALTER TABLE ... VALIDATE CONSTRAINT.",
        ]
    )
    return "\n".join(lines)


def _format_foreign_key_integrity_group(title: str, violations: Sequence[_ForeignKeyIntegrityViolation]) -> list[str]:
    display_limit = FK_INTEGRITY_ERROR_DISPLAY_LIMIT_PER_GROUP
    lines = [f"  {title} ({min(len(violations), display_limit)} shown):"]
    for violation in violations[:display_limit]:
        lines.append(f"    - {_format_foreign_key_integrity_violation(violation)}")
    if len(violations) > display_limit:
        lines.append(f"    - ... and {len(violations) - display_limit} more shown by the preflight limit")
    return lines


def _format_foreign_key_integrity_violation(violation: _ForeignKeyIntegrityViolation) -> str:
    relation = (
        f"{violation.child_schema}.{violation.child_table}.{violation.constraint_name}"
        f" -> {violation.parent_schema}.{violation.parent_table}"
    )
    if violation.violation_type == "not_valid":
        return f"{relation} is not validated"
    sample = f" sample={violation.sample_key}" if violation.sample_key else ""
    return f"{relation} has orphan row(s){sample}"


def _run_pg_dump(
    repo_root: Path,
    service: ServiceDatabaseConnection,
    destination: Path,
    command_env: dict[str, str],
    *,
    exclude_large_objects: bool,
) -> None:
    connection = service.connection
    command = [*_pg_client("pg_dump", connection), "--format=custom"]
    if exclude_large_objects:
        command.append("--no-large-objects")
    for schema in DATABASE_INFRASTRUCTURE_SCHEMAS:
        command.append(f"--exclude-schema={schema}")
    with destination.open("wb") as output:
        completed = subprocess.run(command, cwd=repo_root, env=dict(command_env, PGPASSWORD=connection.password),
                                   stdout=output, stderr=subprocess.PIPE, text=True)
    if completed.returncode != 0:
        destination.unlink(missing_ok=True)
        raise BackupError(
            f"database dump failed for {service.service}: {_redact(completed.stderr.strip(), [connection.password]) or 'unknown error'}"
        )


def _is_large_object_permission_error(message: str) -> bool:
    normalized = message.lower()
    mentions_large_object = "large object" in normalized or "dużego obiektu" in normalized or "duzego obiektu" in normalized
    return mentions_large_object and (
        "permission denied" in normalized
        or "access was denied" in normalized
        or "odmowa dostępu" in normalized
        or "odmowa dostepu" in normalized
    )


def _is_database_permission_error(message: str) -> bool:
    normalized = message.lower()
    return _is_large_object_permission_error(message) or (
        ("permission denied" in normalized or "odmowa dostępu" in normalized or "odmowa dostepu" in normalized)
        and ("table" in normalized or "relation" in normalized or "object" in normalized)
    )


def _backup_volumes(repo_root: Path, staging_dir: Path, env_values: dict[str, str], command_env: dict[str, str], warnings: list[str]) -> None:
    config = _compose_config_json(repo_root, command_env)
    declared_volumes = _declared_volumes(config, repo_root, command_env)
    runtime: dict[str, object] = {"compose_config": config, "declared_volumes": declared_volumes}

    for logical_name, service_name, mount_path in SELECTED_VOLUME_SPECS:
        _backup_volume_spec(repo_root, staging_dir, logical_name, service_name, mount_path, env_values, command_env, warnings, runtime)


def _backup_volume_spec(
    repo_root: Path,
    staging_dir: Path,
    logical_name: str,
    service_name: str,
    mount_path: str,
    env_values: dict[str, str],
    command_env: dict[str, str],
    warnings: list[str],
    runtime: dict[str, object],
) -> None:
    config = runtime.get("compose_config")
    if not isinstance(config, dict):
        config = _compose_config_json(repo_root, command_env)
        runtime["compose_config"] = config
    declared_volumes = runtime.get("declared_volumes")
    if not isinstance(declared_volumes, dict):
        declared_volumes = _declared_volumes(config, repo_root, command_env)
        runtime["declared_volumes"] = declared_volumes

    if logical_name not in declared_volumes:
        warnings.append(f"volume-not-declared:{logical_name}")
        report_step_message("Skipping volume because it is not declared in Docker Compose config.")
        return
    actual_name = _actual_volume_name(logical_name, declared_volumes, config, env_values)
    if not _docker_volume_exists(actual_name, command_env):
        warnings.append(f"volume-not-found:{logical_name}")
        report_step_message(f"Skipping missing Docker volume: {actual_name}.")
        return

    volume_dir = staging_dir / "volumes"
    volume_dir.mkdir(parents=True, exist_ok=True)
    destination = volume_dir / f"{logical_name}.tar.gz"
    report_step_message(f"Writing volumes/{logical_name}.tar.gz from Docker volume {actual_name}.")
    _run_volume_backup(repo_root, service_name, mount_path, destination, command_env)
    report_step_message(f"Compressed volume archive size: {_format_bytes(destination.stat().st_size)}.")


def _compose_config_json(repo_root: Path, command_env: dict[str, str]) -> dict[str, object]:
    completed = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=repo_root,
        env=command_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if completed.returncode != 0:
        return {}
    try:
        loaded = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _declared_volumes(config: dict[str, object], repo_root: Path, command_env: dict[str, str]) -> dict[str, object]:
    raw_volumes = config.get("volumes")
    if isinstance(raw_volumes, dict):
        return raw_volumes

    completed = subprocess.run(
        ["docker", "compose", "config", "--volumes"],
        cwd=repo_root,
        env=command_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if completed.returncode != 0:
        return {name: {} for name, _service, _mount in SELECTED_VOLUME_SPECS}
    return {line.strip(): {} for line in completed.stdout.splitlines() if line.strip()}


def _actual_volume_name(logical_name: str, declared_volumes: dict[str, object], config: dict[str, object], env_values: dict[str, str]) -> str:
    raw_definition = declared_volumes.get(logical_name)
    if isinstance(raw_definition, dict):
        configured_name = raw_definition.get("name")
        if isinstance(configured_name, str) and configured_name.strip():
            return configured_name.strip()
    project_name = os.environ.get("COMPOSE_PROJECT_NAME") or env_values.get("COMPOSE_PROJECT_NAME")
    if not project_name:
        raw_name = config.get("name")
        project_name = raw_name if isinstance(raw_name, str) and raw_name else "aurea"
    return f"{project_name}_{logical_name}"


def _docker_volume_exists(volume_name: str, command_env: dict[str, str]) -> bool:
    completed = subprocess.run(
        ["docker", "volume", "inspect", volume_name],
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=command_env,
    )
    return completed.returncode == 0


def _run_volume_backup(repo_root: Path, service_name: str, mount_path: str, destination: Path, command_env: dict[str, str]) -> None:
    shell_script = (
        "command -v tar >/dev/null 2>&1 || { echo 'tar is not available in the service image.' >&2; exit 127; }; "
        f"test -d '{mount_path}' || {{ echo 'Volume mount path does not exist: {mount_path}' >&2; exit 1; }}; "
        f"tar -czf - -C '{mount_path}' ."
    )
    command = [
        "docker",
        "compose",
        "run",
        "--rm",
        "--no-deps",
        "--entrypoint",
        "sh",
        service_name,
        "-c",
        shell_script,
    ]
    with destination.open("wb") as output:
        completed = subprocess.run(command, cwd=repo_root, env=command_env, stdout=output, stderr=subprocess.PIPE, text=True)
    if completed.returncode != 0:
        destination.unlink(missing_ok=True)
        raise BackupError(f"volume backup failed for {service_name}: {completed.stderr.strip() or 'unknown error'}")


def _extract_verified_backup(archive_path: Path, temp_dir: Path, options: RestoreOptions) -> _VerifiedBackup:
    payload_dir = temp_dir / "payload"
    payload_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            _validate_tar_member(member)
            destination = _safe_extract_destination(payload_dir, member.name)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise BackupError(f"backup archive entry cannot be read: {member.name}")
            with source, destination.open("wb") as output:
                shutil.copyfileobj(source, output, length=CHECKSUM_READ_CHUNK_SIZE)

    manifest = _read_backup_manifest(payload_dir)
    _verify_backup_checksums(payload_dir)
    plan = _build_restore_plan(archive_path, payload_dir, manifest, options)
    return _VerifiedBackup(root=payload_dir, manifest=manifest, plan=plan)


def _validate_tar_member(member: tarfile.TarInfo) -> None:
    if not member.name or member.name.startswith("/"):
        raise BackupError(f"backup archive contains unsafe path: {member.name}")
    parts = Path(member.name).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise BackupError(f"backup archive contains unsafe path: {member.name}")
    if member.issym() or member.islnk():
        raise BackupError(f"backup archive contains unsupported link entry: {member.name}")
    if not member.isdir() and not member.isreg():
        raise BackupError(f"backup archive contains unsupported entry type: {member.name}")


def _safe_extract_destination(root: Path, member_name: str) -> Path:
    destination = root / member_name
    resolved_root = root.resolve()
    resolved_destination = destination.resolve(strict=False)
    if resolved_root != resolved_destination and resolved_root not in resolved_destination.parents:
        raise BackupError(f"backup archive contains unsafe path: {member_name}")
    return destination


def _read_backup_manifest(payload_dir: Path) -> dict[str, object]:
    manifest_path = payload_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError("backup archive is missing manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BackupError(f"backup manifest is invalid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise BackupError("backup manifest must be a JSON object")
    if manifest.get("backup_format") != 1:
        raise BackupError(f"unsupported backup format: {manifest.get('backup_format')!r}")
    inventory = manifest.get("inventory")
    if not isinstance(inventory, dict):
        raise BackupError("backup manifest is missing inventory")
    return manifest


def _verify_backup_checksums(payload_dir: Path) -> None:
    checksum_path = payload_dir / "checksums.sha256"
    if not checksum_path.is_file():
        raise BackupError("backup archive is missing checksums.sha256")
    expected_paths: set[str] = set()
    for line_number, raw_line in enumerate(checksum_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            expected_digest, relative_path = raw_line.split("  ", 1)
        except ValueError as exc:
            raise BackupError(f"invalid checksums.sha256 line {line_number}") from exc
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_digest):
            raise BackupError(f"invalid checksum digest at line {line_number}")
        path = _safe_payload_path(payload_dir, relative_path)
        if not path.is_file():
            raise BackupError(f"checksum references missing file: {relative_path}")
        actual_digest = _sha256_file(path)
        if actual_digest.lower() != expected_digest.lower():
            raise BackupError(f"checksum mismatch for {relative_path}")
        expected_paths.add(relative_path)

    actual_paths = {
        path.relative_to(payload_dir).as_posix()
        for path in _regular_files(payload_dir)
        if path.name != "checksums.sha256"
    }
    missing_from_checksums = sorted(actual_paths - expected_paths)
    if missing_from_checksums:
        raise BackupError(f"backup archive contains unchecked file: {missing_from_checksums[0]}")


def _safe_payload_path(payload_dir: Path, relative_path: str) -> Path:
    if not relative_path or relative_path.startswith("/"):
        raise BackupError(f"backup archive contains unsafe path: {relative_path}")
    parts = Path(relative_path).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise BackupError(f"backup archive contains unsafe path: {relative_path}")
    return _safe_extract_destination(payload_dir, relative_path)


def _build_restore_plan(archive_path: Path, payload_dir: Path, manifest: dict[str, object], options: RestoreOptions) -> RestorePlan:
    available_sections = _manifest_sections(manifest)
    sections = _resolve_restore_sections(options, available_sections)
    inventory = manifest.get("inventory")
    assert isinstance(inventory, dict)

    config_files: tuple[str, ...] = ()
    if "config" in sections:
        config_files = tuple(_inventory_config_files(payload_dir, inventory))

    databases: tuple[str, ...] = ()
    if "databases" in sections:
        if manifest.get("database_dump_format") != DATABASE_DUMP_FORMAT:
            raise BackupError(f"unsupported database dump format: {manifest.get('database_dump_format')!r}")
        databases = tuple(item[0] for item in _filter_inventory_databases(_inventory_databases(payload_dir, inventory), options))

    volumes: tuple[str, ...] = ()
    if "volumes" in sections:
        volumes = tuple(item[0] for item in _filter_inventory_volumes(_inventory_volumes(payload_dir, inventory), options))

    return RestorePlan(
        archive_path=archive_path,
        target_path=_manifest_target_path(manifest),
        sections=sections,
        config_files=config_files,
        databases=databases,
        volumes=volumes,
    )


def _manifest_sections(manifest: dict[str, object]) -> tuple[str, ...]:
    raw_sections = manifest.get("sections")
    if not isinstance(raw_sections, list) or not all(isinstance(item, str) for item in raw_sections):
        raise BackupError("backup manifest has invalid sections")
    valid_sections = set(DEFAULT_BACKUP_SECTIONS)
    sections = tuple(section for section in raw_sections if section in valid_sections)
    if len(sections) != len(raw_sections):
        raise BackupError("backup manifest contains unsupported section")
    if not sections:
        raise BackupError("backup manifest contains no restorable sections")
    return sections


def _resolve_restore_sections(options: RestoreOptions, available_sections: Sequence[str]) -> tuple[str, ...]:
    only_flags = [options.config_only, options.database_only, options.volumes_only]
    if sum(1 for flag in only_flags if flag) > 1:
        raise BackupError("use at most one of --config-only, --database-only or --volumes-only")
    if options.volumes_only and options.no_volumes:
        raise BackupError("--volumes-only cannot be combined with --no-volumes")
    if options.config_only and (options.databases or options.volumes):
        raise BackupError("--config-only cannot be combined with --database or --volume")
    if options.database_only and options.volumes:
        raise BackupError("--database-only cannot be combined with --volume")
    if options.volumes_only and options.databases:
        raise BackupError("--volumes-only cannot be combined with --database")
    if options.no_volumes and options.volumes:
        raise BackupError("--no-volumes cannot be combined with --volume")

    available = tuple(section for section in DEFAULT_BACKUP_SECTIONS if section in available_sections)
    if options.config_only:
        requested = ("config",)
    elif options.database_only:
        requested = ("databases",)
    elif options.volumes_only:
        requested = ("volumes",)
    elif options.databases or options.volumes:
        requested = tuple(section for section in ("databases", "volumes") if (section == "databases" and options.databases) or (section == "volumes" and options.volumes))
    elif options.no_volumes:
        requested = tuple(section for section in available if section != "volumes")
    else:
        requested = available
    missing = [section for section in requested if section not in available_sections]
    if missing:
        raise BackupError(f"backup archive does not contain requested section: {', '.join(missing)}")
    if not requested:
        raise BackupError("no restore sections selected")
    return requested


def _normalize_restore_names(kind: str, names: Sequence[str], supported: Sequence[str]) -> tuple[str, ...]:
    supported_set = set(supported)
    result: list[str] = []
    for raw_name in names:
        name = raw_name.strip()
        if not name:
            raise BackupError(f"empty {kind} selector is not allowed")
        if name not in supported_set:
            raise BackupError(f"unsupported {kind} selected for restore: {name}. Supported values: {', '.join(supported)}")
        if name not in result:
            result.append(name)
    return tuple(result)


def _filter_inventory_databases(databases: Sequence[tuple[str, str]], options: RestoreOptions) -> list[tuple[str, str]]:
    selected = _normalize_restore_names("database", options.databases, BACKUP_DATABASE_SERVICES)
    if not selected:
        current = [item for item in databases if item[0] in BACKUP_DATABASE_SERVICES]
        if databases and not current:
            raise BackupError("backup contains only retired database services; restore these dumps manually if needed")
        for service, _ in databases:
            if service not in BACKUP_DATABASE_SERVICES:
                print(f"Skipping retired {service} database dump; the backup archive is unchanged.")
        return current
    available = {service for service, _relative_path in databases}
    missing = [service for service in selected if service not in available]
    if missing:
        raise BackupError(f"backup archive does not contain selected database dump(s): {', '.join(missing)}")
    return [item for item in databases if item[0] in selected]


def _filter_inventory_volumes(volumes: Sequence[tuple[str, str]], options: RestoreOptions) -> list[tuple[str, str]]:
    supported = tuple(logical_name for logical_name, _service, _mount in SELECTED_VOLUME_SPECS)
    selected = _normalize_restore_names("volume", options.volumes, supported)
    if not selected:
        return list(volumes)
    available = {logical_name for logical_name, _relative_path in volumes}
    missing = [logical_name for logical_name in selected if logical_name not in available]
    if missing:
        raise BackupError(f"backup archive does not contain selected volume archive(s): {', '.join(missing)}")
    return [item for item in volumes if item[0] in selected]


def _inventory_config_files(payload_dir: Path, inventory: dict[str, object]) -> list[str]:
    raw_files = inventory.get("config_files")
    if not isinstance(raw_files, list) or not all(isinstance(item, str) for item in raw_files):
        raise BackupError("backup manifest has invalid config inventory")
    result: list[str] = []
    for relative_path in raw_files:
        if not relative_path.startswith("config/"):
            raise BackupError(f"invalid config inventory path: {relative_path}")
        target_relative = relative_path.removeprefix("config/")
        if target_relative not in CONFIG_BACKUP_FILES:
            raise BackupError(f"config file is not restorable: {target_relative}")
        _require_payload_file(payload_dir, relative_path)
        result.append(target_relative)
    return sorted(result)


def _inventory_databases(payload_dir: Path, inventory: dict[str, object]) -> list[tuple[str, str]]:
    raw_databases = inventory.get("databases")
    if not isinstance(raw_databases, list):
        raise BackupError("backup manifest has invalid database inventory")
    result: list[tuple[str, str]] = []
    for item in raw_databases:
        if not isinstance(item, dict) or not isinstance(item.get("service"), str) or not isinstance(item.get("path"), str):
            raise BackupError("backup manifest has invalid database inventory item")
        service = item["service"]
        relative_path = item["path"]
        if service not in ARCHIVE_DATABASE_SERVICES:
            raise BackupError(f"unsupported database service in backup: {service}")
        if relative_path != f"db/{service}.dump":
            raise BackupError(f"invalid database dump path for {service}: {relative_path}")
        _require_payload_file(payload_dir, relative_path)
        result.append((service, relative_path))
    return result


def _inventory_volumes(payload_dir: Path, inventory: dict[str, object]) -> list[tuple[str, str]]:
    raw_volumes = inventory.get("volumes")
    if not isinstance(raw_volumes, list):
        raise BackupError("backup manifest has invalid volume inventory")
    supported = {logical_name for logical_name, _service, _mount in SELECTED_VOLUME_SPECS}
    result: list[tuple[str, str]] = []
    for item in raw_volumes:
        if not isinstance(item, dict) or not isinstance(item.get("logical_name"), str) or not isinstance(item.get("path"), str):
            raise BackupError("backup manifest has invalid volume inventory item")
        logical_name = item["logical_name"]
        relative_path = item["path"]
        if logical_name not in supported:
            raise BackupError(f"unsupported volume in backup: {logical_name}")
        if relative_path != f"volumes/{logical_name}.tar.gz":
            raise BackupError(f"invalid volume archive path for {logical_name}: {relative_path}")
        _require_payload_file(payload_dir, relative_path)
        result.append((logical_name, relative_path))
    return result


def _require_payload_file(payload_dir: Path, relative_path: str) -> Path:
    path = _safe_payload_path(payload_dir, relative_path)
    if not path.is_file():
        raise BackupError(f"backup archive is missing file: {relative_path}")
    return path


def _manifest_target_path(manifest: dict[str, object]) -> str:
    raw_target = manifest.get("target")
    if not isinstance(raw_target, dict):
        raise BackupError("backup manifest has invalid target")
    kind = raw_target.get("kind")
    name = raw_target.get("name")
    if not isinstance(kind, str) or not isinstance(name, str) or not kind or not name:
        raise BackupError("backup manifest has invalid target")
    return target_display_path(TargetMetadata(kind=kind, name=name, bundle=str(raw_target.get("bundle") or "unknown")))


def _numbered_release(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]+", value):
        return value
    return None


def _target_release(target: TargetMetadata) -> str | None:
    return _numbered_release(target.name) if target.kind == "release" else None


def _print_restore_plan(
    plan: RestorePlan,
    options: RestoreOptions,
    manifest: dict[str, object],
    active_target: TargetMetadata | None,
) -> None:
    backup_release = _numbered_release(manifest.get("aurea_release"))
    backup_target = plan.target_path
    if not backup_release or backup_target != f"releases/{backup_release}":
        backup_target += f" (recorded release: {backup_release or 'unknown'})"
    mode = "dry run" if options.dry_run else "restore"
    console = _restore_console(options)
    header_lines = [
        f"mode: {mode}",
        f"archive: {plan.archive_path}",
        f"backup target: {backup_target}",
        f"active target: {target_display_path(active_target) if active_target else 'unknown'}",
        f"sections: {', '.join(plan.sections)}",
        "Restore does not stop or start the environment automatically.",
    ]
    if not options.dry_run:
        header_lines.append("Selected sections will be overwritten in-place.")
    console.header("Aurea Backup Restore", header_lines)
    console.section("Restore plan")
    _print_restore_plan_item(console, "Configuration", plan.config_files, "No local configuration files selected.")
    _print_restore_plan_item(console, "Databases", plan.databases, "No database dumps selected.")
    _print_restore_plan_item(console, "Volumes", plan.volumes, "No Docker volumes selected.")
    console.print()
    console.section("Pre-flight checks")


def _restore_console(options: RestoreOptions) -> CliConsole:
    return CliConsole(color="never" if options.plain_output else "auto")


def _print_restore_plan_item(console: CliConsole, title: str, items: Sequence[str], empty_message: str) -> None:
    if items:
        console.print(f"  {title:<15} {', '.join(items)}")
    elif console.interactive:
        console.print(f"  {title:<15} {empty_message}", style=DIM_STYLE)
    else:
        console.print(f"  {title:<15} {empty_message}")


def _format_service_list(services: Sequence[str], limit: int = 8) -> str:
    preview = ", ".join(services[:limit])
    suffix = f" and {len(services) - limit} more" if len(services) > limit else ""
    return f"{preview}{suffix}"


def _check_restore_target(active_target: TargetMetadata | None, backup_path: str, options: RestoreOptions) -> None:
    console = _restore_console(options)
    active_path = target_display_path(active_target) if active_target else None
    if options.allow_target_mismatch:
        details = ["--allow-target-mismatch was used; compatibility is not verified."]
        if active_path is not None and active_path != backup_path:
            details.append("Backup and active targets differ.")
        console.print_warning("Target mismatch check skipped", details)
        return
    if active_path is None:
        raise BackupError("active installation target is required. Run aurea target use <target> before restore.")
    if active_path != backup_path:
        raise BackupError(
            f"active target is {active_path}, but backup was created for {backup_path}. "
            f"Run aurea target use {backup_path} first, or use --allow-target-mismatch."
        )
    console.print_success_block("Active target matches backup", [active_path])


def _check_restore_running_services(repo_root: Path, options: RestoreOptions, plan: RestorePlan) -> None:
    env_values = parse_env_file(repo_root / ".env") if (repo_root / ".env").is_file() else {}
    command_env = _command_env(env_values, options.plain_output)
    running_services = _running_services(repo_root, command_env)
    console = _restore_console(options)
    if running_services is None:
        if options.force_running:
            console.print_warning("Docker Compose running state could not be verified", ["Continuing because --force-running was used."])
            return
        if options.dry_run:
            console.print_warning("Docker Compose running state could not be verified", ["Dry run continues because no changes will be made."])
            return
        raise BackupError("could not verify Docker Compose running state. Use --force-running to continue anyway.")

    allowed_running = _allowed_running_services_for_restore(plan, env_values)
    blocking_services = [service for service in running_services if service not in allowed_running]
    allowed = [service for service in running_services if service in allowed_running]
    if blocking_services and not options.force_running:
        service_text = _format_service_list(blocking_services)
        details = [f"Restore requires stopping: {service_text}."]
        if allowed:
            details.append(f"Allowed infrastructure service(s): {', '.join(allowed)}.")
        if options.dry_run:
            console.print_warning("Application services are running", details)
            return
        raise BackupError(
            f"Aurea application services are running: {service_text}. Stop the environment first, "
            f"leaving only required infrastructure services running, or use --force-running."
            + (f" Allowed infrastructure service(s): {', '.join(allowed)}." if allowed else "")
        )
    if running_services and options.force_running:
        console.print_warning(
            "Restore will continue while Docker Compose services are running",
            [f"--force-running was used; detected {len(running_services)} running service(s)."],
        )
    elif running_services:
        console.print_success_block("Required infrastructure is running", [f"Allowed service(s): {', '.join(running_services)}."])
    else:
        console.print_success_block("No running Docker Compose services detected")


def _allowed_running_services_for_restore(plan: RestorePlan, env_values: dict[str, str]) -> set[str]:
    if "databases" in plan.sections and has_compose_managed_postgres(env_values):
        return {MANAGED_POSTGRES_SERVICE}
    return set()


def _confirm_restore(options: RestoreOptions) -> None:
    if options.yes:
        return
    try:
        confirmation = input("Type RESTORE to continue: ")
    except EOFError as exc:
        raise BackupError("restore confirmation is required; re-run with --yes for non-interactive use") from exc
    if confirmation != "RESTORE":
        raise BackupError("restore was not confirmed")


def _apply_restore(verified: _VerifiedBackup, options: RestoreOptions, repo_root: Path) -> None:
    plan = verified.plan
    steps = _build_restore_steps(verified, options, repo_root)
    if not steps:
        return

    header_lines = [
        f"archive: {plan.archive_path}",
        f"target: {plan.target_path}",
        f"sections: {', '.join(plan.sections)}",
        "Restore does not stop or start the environment automatically.",
    ]
    console = CliConsole()
    warnings: list[str] = []
    with console.install_progress(
        "Aurea Backup Restore",
        header_lines,
        len(steps),
        live=not options.plain_output,
        activity_title="Restoring backup",
    ) as progress:
        for index, step in enumerate(steps, start=1):
            _run_backup_step(progress, index, len(steps), step, warnings)


def _build_restore_steps(verified: _VerifiedBackup, options: RestoreOptions, repo_root: Path) -> list[_BackupStep]:
    plan = verified.plan
    steps: list[_BackupStep] = []
    if "config" in plan.sections:
        steps.append(
            _BackupStep(
                "Restore local configuration",
                "Creating safety snapshot and copying local configuration files...",
                lambda: _restore_config_section(verified.root, verified.manifest, repo_root),
            )
        )
    if "databases" in plan.sections:
        for service_name in plan.databases:
            steps.append(
                _BackupStep(
                    f"Restore database: {service_name}",
                    "Restoring PostgreSQL custom dump with pg_restore...",
                    lambda service_name=service_name: _restore_database_service(
                        verified.root,
                        verified.manifest,
                        repo_root,
                        service_name,
                        options,
                    ),
                )
            )
    if "volumes" in plan.sections:
        for logical_name in plan.volumes:
            steps.append(
                _BackupStep(
                    f"Restore volume: {logical_name}",
                    "Clearing selected Docker volume and extracting archive...",
                    lambda logical_name=logical_name: _restore_volume(
                        verified.root,
                        verified.manifest,
                        repo_root,
                        logical_name,
                        options,
                    ),
                )
            )
    return steps


def _restore_config_section(payload_dir: Path, manifest: dict[str, object], repo_root: Path) -> None:
    _create_restore_safety_snapshot(repo_root)
    _restore_config_files(payload_dir, manifest, repo_root)


def _create_restore_safety_snapshot(repo_root: Path) -> None:
    snapshot_root = repo_root / ".aurea" / "restore-safety"
    snapshot_root.mkdir(parents=True, exist_ok=True)
    snapshot_dir = Path(tempfile.mkdtemp(prefix=f"restore-{datetime.now().strftime('%Y%m%d-%H%M%S')}-", dir=snapshot_root))
    _chmod_private(snapshot_dir, directory=True)
    copied = 0
    for relative_name in CONFIG_BACKUP_FILES:
        source = repo_root / relative_name
        if not source.is_file():
            continue
        destination = snapshot_dir / relative_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        _chmod_private(destination, directory=False)
        copied += 1
    current_manifest = repo_root / "current-release" / "manifest.yaml"
    if current_manifest.is_file():
        destination = snapshot_dir / "current-release-manifest.yaml"
        shutil.copy2(current_manifest, destination)
        _chmod_private(destination, directory=False)
        copied += 1
    if copied:
        report_step_message(f"Safety snapshot written to {snapshot_dir}.")
    else:
        snapshot_dir.rmdir()
        report_step_message("No existing local configuration files required a safety snapshot.")


def _restore_config_files(payload_dir: Path, manifest: dict[str, object], repo_root: Path) -> None:
    inventory = manifest.get("inventory")
    assert isinstance(inventory, dict)
    restored: list[str] = []
    for relative_name in _inventory_config_files(payload_dir, inventory):
        source = payload_dir / "config" / relative_name
        destination = repo_root / relative_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        _chmod_private(destination, directory=False)
        restored.append(relative_name)
    if restored:
        report_step_message(f"Restored {len(restored)} configuration file(s): {', '.join(restored)}.")
    else:
        report_step_message("Backup contains no restorable configuration files.")


def _restore_database_service(
    payload_dir: Path,
    manifest: dict[str, object],
    repo_root: Path,
    service_name: str,
    options: RestoreOptions,
) -> None:
    env_path = repo_root / ".env"
    if not env_path.is_file():
        raise BackupError(".env is required for database restore")
    env_values = parse_env_file(env_path)
    command_env = _command_env(env_values, options.plain_output)
    _ensure_database_restore_prerequisites(repo_root, env_values, command_env)
    inventory = manifest.get("inventory")
    assert isinstance(inventory, dict)
    dump_paths = dict(_inventory_databases(payload_dir, inventory))
    relative_path = dump_paths.get(service_name)
    if relative_path is None:
        raise BackupError(f"backup archive does not contain database dump for service: {service_name}")
    connections = {
        service.service: service
        for service in _ordered_service_connections(service_connections_from_env(env_values, BACKUP_DATABASE_SERVICES))
    }
    service = connections.get(service_name)
    if service is None:
        raise BackupError(f".env is missing database connection for service: {service_name}")
    service = liquibase_connection_for_service(env_values, service)
    dump_path = payload_dir / relative_path
    report_step_message(f"Source: {relative_path}.")
    _run_pg_restore(repo_root, service, dump_path, command_env, env_values, manifest)


def _ensure_database_restore_prerequisites(repo_root: Path, env_values: dict[str, str], command_env: dict[str, str]) -> None:
    if not has_compose_managed_postgres(env_values):
        return
    running_services = _running_services(repo_root, command_env)
    if running_services is None:
        report_step_message("Could not verify local PostgreSQL service state; continuing with connection attempt.")
        return
    if MANAGED_POSTGRES_SERVICE not in running_services:
        raise BackupError(
            "compose-managed PostgreSQL is not running. Run `aurea up aurea-postgresql` first, "
            "then re-run restore. Do not start the full environment before database restore."
        )


def _schemas_from_toc(toc_list: str) -> set[str]:
    return {name.strip('"') for name in re.findall(_TOC_PREFIX + r"SCHEMA - (\S+)", toc_list, re.M)}


def _project_schemas(schemas: Iterable[str]) -> set[str]:
    return {schema for schema in schemas if re.fullmatch(PROJECT_SCHEMA_PATTERN, schema)}


def _validate_project_restore(
    repo_root: Path, service: ServiceDatabaseConnection, roles: dict[str, str],
    projects: set[str], existing: dict[str, str],
) -> None:
    state = _database_json_query(repo_root, service, f"""
        select json_build_object(
            'superuser', (select rolsuper from pg_roles where rolname = current_user),
            'missing_roles', (select coalesce(json_agg(name), '[]'::json)
                from unnest({_sql_text_array(list(roles.values()))}) as required(name)
                where not exists (select 1 from pg_roles where rolname = required.name))
        )
    """)
    if not state["superuser"]:
        raise BackupError("Engine restore with project schemas requires a PostgreSQL superuser. Ask the DBA to restore the backup.")
    if state["missing_roles"]:
        raise BackupError("Required PostgreSQL roles are missing before Engine restore: " + ", ".join(sorted(state["missing_roles"])))
    if set(existing) - projects:
        raise BackupError("Target Engine database contains project schemas absent from the backup. "
                          "Ask the DBA to review/remove the extra schemas before restore.")
    if any(owner != roles["ENGINE_PROJECT_MIGRATION_USERNAME"] for owner in existing.values()):
        raise BackupError("Existing project schema ownership is incompatible with restore. Ask the DBA to review it.")
    _check_project_schema_infrastructure(repo_root, service)


def _run_pg_restore(
    repo_root: Path, service: ServiceDatabaseConnection, dump_path: Path, command_env: dict[str, str],
    env_values: dict[str, str], manifest: dict[str, object],
) -> None:
    name = service.service
    owner = service.connection.username
    toc_list = _pg_restore_toc_list(repo_root, service, dump_path, command_env)
    declared = _schemas_from_toc(toc_list)
    projects = _project_schemas(declared) if name == "engine" else set()
    project_backup = manifest.get(ENGINE_PROJECT_BACKUP_KEY) if name == "engine" else None
    if projects and (not isinstance(project_backup, dict) or set(project_backup) != set(ENGINE_ROLE_VARIABLES)):
        raise BackupError("Engine dump contains project schemas without ownership/ACL metadata. Use a role-preserving backup.")
    roles = _database_roles(name, env_values, projects=bool(projects))
    sources = manifest.get("database_roles", {})
    if not isinstance(sources, dict):
        raise BackupError("Invalid database role metadata.")
    source = project_backup if projects else sources.get(name)
    options = manifest.get("database_dump_options")
    legacy = not projects and isinstance(options, dict) and options.get("no_privileges") is True
    if legacy and source is None:
        config = dump_path.parent.parent / "config" / ".env"
        if config.is_file():
            source = _database_roles(name, parse_env_file(config))
    mapping = _role_mapping(source if source is not None else roles, roles)
    exclude_los = f"database-large-objects-excluded:{name}" in manifest.get("warnings", [])
    lo_roles = [] if exclude_los else sorted(set(roles.values()))
    if projects:
        service = _maintenance_service(service, env_values, required=True)
    state = _database_json_query(repo_root, service, f"""
        select json_build_object(
            'schemas', (select json_object_agg(nspname, pg_get_userbyid(nspowner)) from pg_namespace),
            'other_los', exists(select from pg_largeobject_metadata m join pg_roles r on r.oid = m.lomowner
                                where r.rolname <> current_user and r.rolname = any({_sql_text_array(lo_roles)})))
    """)
    existing = set(state["schemas"])
    if name == "engine":
        current = {s: state["schemas"][s] for s in _project_schemas(existing)}
        if projects:
            _validate_project_restore(repo_root, service, roles, projects, current)
        elif project_backup is not None:
            raise BackupError("Role-preserving Engine backup metadata has no matching project schemas in the dump.")
        elif current:
            raise BackupError("Target Engine database has project schemas but the backup does not. "
                              "Ask the DBA to review/remove those schemas before restoring the older backup.")
    selected = _application_schemas_from_toc_list(toc_list) | projects
    if "runtime" in declared or "runtime" in existing:
        selected.add("runtime")
    if name == "engine" and "aurea" in declared:
        selected.add("aurea")
    recreate = projects | (selected - existing)
    if recreate - declared:
        raise BackupError("Required base schemas are missing. Prepare the target database before restore.")
    filtered_list, skipped = _filter_pg_restore_toc_list(toc_list, selected, recreate_schemas=recreate)
    if skipped:
        report_step_message(f"Skipping {skipped} PostgreSQL infrastructure/external object(s) from archive TOC.")
    # A custom archive retains owners even when old pg_dump versions were passed --no-owner.
    owners = {line.rsplit(" ", 1)[-1] for line in filtered_list.splitlines()
              if _TOC_APPLICATION.match(line) or _TOC_OWNER.match(line)}
    owners.discard("")
    # On a shared cluster the source logins may still exist. Never give them
    # ownership of another installation's data by guessing their target roles.
    if legacy and source is None and owners - set(roles.values()):
        raise BackupError("Legacy backup has unrecognized owners and no source .env. "
                          "Use the original role names or ask the DBA to map ownership.")
    if not projects and (state["other_los"] or any(mapping.get(r, r) != owner for r in owners)):
        service = _maintenance_service(service, env_values)
    report_step_message(f"Restoring {', '.join(sorted(selected))} in one transaction as {service.connection.username}.")
    preclean = _preclean_sql(sorted(selected - recreate), sorted(projects), owner if not legacy else None, lo_roles)
    post = ""
    if projects:
        post = _project_restore_check_sql(roles["ENGINE_PROJECT_MIGRATION_USERNAME"])
    elif legacy:
        print("Warning: this backup omitted ACLs. Restoring standard Aurea grants only; review custom privileges.")
        post = _legacy_grants_sql(name, owner, env_values, selected, exclude_los)
    _run_pg_restore_with_list(repo_root, service, dump_path, filtered_list, command_env, preclean, post, mapping)


def _pg_restore_toc_list(
    repo_root: Path,
    service: ServiceDatabaseConnection,
    dump_path: Path,
    command_env: dict[str, str],
) -> str:
    command = [*_pg_client("pg_restore"), "--list"]
    with dump_path.open("rb") as input_file:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env=command_env,
            stdin=input_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
    stderr_text = completed.stderr.decode("utf-8", errors="replace")
    if completed.returncode != 0:
        raise BackupError(
            f"database restore failed for {service.service}: could not read custom dump TOC: "
            f"{_redact(stderr_text.strip(), [service.connection.password]) or 'unknown error'}"
        )
    return completed.stdout.decode("utf-8", errors="replace")


def _filter_pg_restore_toc_list(
    toc_list: str, application_schemas: Iterable[str] | None = None, *, recreate_schemas: set[str] | None = None,
) -> tuple[str, int]:
    selected_schemas = set(application_schemas or _application_schemas_from_toc_list(toc_list))
    recreate = recreate_schemas or set()
    # pg_dump labels a foreign table's grants as "ACL <schema> TABLE <name>".
    foreign = set(re.findall(_TOC_PREFIX + r"FOREIGN TABLE (\S+) (\S+)", toc_list, re.M))
    filtered: list[str] = []
    skipped = 0
    for raw_line in toc_list.splitlines():
        if _should_skip_pg_restore_toc_line(raw_line, selected_schemas, recreate, foreign):
            filtered.append(f"; skipped by aurea backup restore: {raw_line}")
            skipped += 1
        else:
            filtered.append(raw_line)
    return "\n".join(filtered) + ("\n" if filtered else ""), skipped


# pg_restore --list: dump_id; catalog_oid object_oid DESCRIPTION namespace tag owner.
# Anchor descriptions at the start; "server" and "keycloak" can also be table or role names.
_TOC_PREFIX = r"^\s*\d+;\s+\d+\s+\d+\s+"
_TOC_APPLICATION = re.compile(_TOC_PREFIX + (
    r"(?:TABLE DATA|MATERIALIZED VIEW(?: DATA)?|(?:FK )?CONSTRAINT|INDEX|TRIGGER|RULE|"
    r"SEQUENCE(?: OWNED BY| SET)?|TABLE|VIEW|FUNCTION|PROCEDURE|ROUTINE|TYPE|DOMAIN|POLICY|ROW SECURITY) (\S+)"
))
_TOC_METADATA = r"(?:ACL|COMMENT|SECURITY LABEL)"
_TOC_INFRASTRUCTURE = re.compile(
    _TOC_PREFIX + rf"(?:{_TOC_METADATA} \S+ )?"
    r"(?:DATABASE(?: PROPERTIES)?|EXTENSION|FOREIGN DATA WRAPPER|(?:FOREIGN )?SERVER|USER MAPPING|FOREIGN TABLE) "
)
_TOC_SCHEMA = re.compile(_TOC_PREFIX + rf"(?:SCHEMA - |{_TOC_METADATA} - SCHEMA )(\S+)")
_TOC_OWNER = re.compile(_TOC_PREFIX + r"(?:SCHEMA|BLOB(?: METADATA)?) - ")
_TOC_OBJECT_ACL = re.compile(_TOC_PREFIX + rf"(?:DEFAULT ACL|{_TOC_METADATA}) (\S+)")
_TOC_TABLE_METADATA = re.compile(_TOC_PREFIX + rf"{_TOC_METADATA} (\S+) TABLE (\S+)")


def _application_schemas_from_toc_list(toc_list: str) -> set[str]:
    return {"public"} | {entry[1].strip('"') for line in toc_list.splitlines()
                         if (entry := _TOC_APPLICATION.match(line))}


def _should_skip_pg_restore_toc_line(
    line: str, selected_schemas: set[str], recreate_schemas: set[str], foreign: set[tuple[str, str]],
) -> bool:
    if _TOC_INFRASTRUCTURE.match(line):
        return True
    if (table := _TOC_TABLE_METADATA.match(line)) and table.groups() in foreign:
        return True
    if schema := _TOC_SCHEMA.match(line):
        name = schema[1].strip('"')
        # Replay required grants on existing application schemas, but keep the
        # local public and FDW schema ACLs and never change an existing owner.
        if " ACL - SCHEMA " in line and name != "public" and all(ns != name for ns, _ in foreign):
            return name not in selected_schemas
        return name not in recreate_schemas
    entry = _TOC_APPLICATION.match(line) or _TOC_OBJECT_ACL.match(line)
    return bool(entry and entry[1] != "-" and entry[1].strip('"') not in selected_schemas)


def _sql_text_array(values: Sequence[str]) -> str:
    quoted = []
    for value in values:
        escaped = value.replace("'", "''")
        quoted.append(f"'{escaped}'")
    return "array[" + ", ".join(quoted) + "]::text[]"


def _preclean_sql(core_schemas: list[str], projects: list[str], owner: str | None, lo_roles: list[str]) -> str:
    # pg_dump emits object ACLs relative to PostgreSQL's built-in defaults. Applying
    # the target owner's schema defaults first would silently undo explicit revocations.
    return f'''do $$
declare
  item record;
  schema_name text;
  restore_schemas text[] := {_sql_text_array(core_schemas)};
begin
  foreach schema_name in array {_sql_text_array(projects)}
  loop
    execute format('drop schema if exists %I cascade', schema_name);
  end loop;
  for item in
    select distinct n.nspname, pg_get_userbyid(d.defaclrole) as creator,
      case d.defaclobjtype when 'r' then 'tables' when 'S' then 'sequences'
        when 'f' then 'functions' when 'T' then 'types' end as kind,
      case when a.grantee = 0 then 'PUBLIC' else quote_ident(pg_get_userbyid(a.grantee)) end as grantee
    from pg_default_acl d join pg_namespace n on n.oid = d.defaclnamespace
    cross join lateral aclexplode(d.defaclacl) a
    where n.nspname = any(restore_schemas) and pg_get_userbyid(d.defaclrole) = '{owner or ""}'
  loop
    execute format('alter default privileges for role %I in schema %I revoke all on %s from %s',
                   item.creator, item.nspname, item.kind, item.grantee);
  end loop;
  perform pg_catalog.lo_unlink(oid) from pg_largeobject_metadata
    where pg_get_userbyid(lomowner) = any({_sql_text_array(lo_roles)});

  for item in
    select
      c.relkind,
      format('%I.%I', n.nspname, c.relname) as qualified_name
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = any(restore_schemas)
      and c.relkind in ('r', 'p', 'v', 'm', 'S')
      and not exists (
        select 1
        from pg_depend d
        where d.classid = 'pg_class'::regclass
          and d.objid = c.oid
          and d.deptype = 'e'
      )
    order by case c.relkind when 'v' then 1 when 'm' then 1 when 'S' then 3 else 2 end
  loop
    execute case item.relkind
      when 'v' then 'drop view if exists '
      when 'm' then 'drop materialized view if exists '
      when 'S' then 'drop sequence if exists '
      else 'drop table if exists '
    end || item.qualified_name || ' cascade';
  end loop;

  for item in
    select format('%I.%I(%s)', n.nspname, p.proname, pg_get_function_identity_arguments(p.oid)) as qualified_name
    from pg_proc p
    join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = any(restore_schemas)
      and not exists (
        select 1
        from pg_depend d
        where d.classid = 'pg_proc'::regclass
          and d.objid = p.oid
          -- Internally generated routines (e.g. range/multirange constructors)
          -- must be removed with their owning type, never by DROP ROUTINE.
          and d.deptype in ('e', 'i')
      )
  loop
    execute 'drop routine if exists ' || item.qualified_name || ' cascade';
  end loop;

  for item in
    select format('%I.%I', n.nspname, t.typname) as qualified_name
    from pg_type t
    join pg_namespace n on n.oid = t.typnamespace
    where n.nspname = any(restore_schemas)
      and t.typtype in ('c', 'd', 'e', 'r')
      and not exists (
        select 1
        from pg_depend d
        where d.classid = 'pg_type'::regclass
          and d.objid = t.oid
          and d.deptype = 'e'
      )
      and not exists (
        select 1
        from pg_class c
        where c.reltype = t.oid
      )
  loop
    execute 'drop type if exists ' || item.qualified_name || ' cascade';
  end loop;
end $$;
'''


def _project_restore_check_sql(migration_role: str) -> str:
    return f"""DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname IN ('public', 'aurea', 'runtime', 'keycloak')
      AND has_schema_privilege(({_sql_text_array([migration_role])})[1], n.oid, 'CREATE')) THEN
    RAISE EXCEPTION 'Project migration role has CREATE on a protected schema; check target provisioning';
  END IF;
END $$;
"""


def _legacy_grants_sql(service: str, owner: str, values: dict[str, str], schemas: set[str], exclude_los: bool) -> str:
    runtime = values.get("ENGINE_RUNTIME_DATABASE_USERNAME" if service == "engine" else f"{service.upper()}_DATABASE_USERNAME")
    sql = ""
    if runtime and runtime != owner:
        sql += render_runtime_public_schema_grants_sql(owner, runtime, read_liquibase=False)
        if service == "engine" and "runtime" in schemas:
            sql += render_engine_runtime_schema_grants_sql(owner, runtime)
        # Only grant access to files referenced by the application. An arbitrary
        # oid column or an unrelated large object is not proof of such access.
        files = {
            "modeler": (("project_files", "file_data"), ("project_files_aud", "file_data")),
            "dashboards": (("wiki_pages_attachments", "file_data"), ("cached_image_contents", "file_data"),
                           ("report_branding", "image")),
        }
        for table, column in (() if exclude_los else files.get(service, ())):
            sql += f"""DO $$ DECLARE obj oid; BEGIN
  IF EXISTS (SELECT FROM pg_attribute WHERE attrelid = to_regclass('public.{table}')
             AND attname = '{column}' AND atttypid = 'oid'::regtype) THEN
    FOR obj IN SELECT DISTINCT m.oid FROM public.{table} t
        JOIN pg_largeobject_metadata m ON m.oid = t.{column} WHERE pg_get_userbyid(m.lomowner) = '{owner}'
    LOOP
      EXECUTE format('GRANT SELECT, UPDATE ON LARGE OBJECT %s TO %I', obj, '{runtime}');
    END LOOP;
  END IF;
END $$;
"""
    if service == "engine" and "aurea" in schemas:
        sql += "REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA aurea FROM PUBLIC;\n"
        if bpmn_enabled(values):
            role = values.get("FEATURES_DATABASE_USERNAME")
            if not role or role in (owner, runtime):
                raise BackupError("Restoring legacy Engine grants requires a distinct Features role.")
            sql += f'GRANT USAGE ON SCHEMA aurea TO "{role}";\n'
            for function in FEATURES_FUNCTIONS:
                sql += f"""DO $$ BEGIN IF to_regprocedure('{function}') IS NOT NULL THEN
  GRANT EXECUTE ON FUNCTION {function} TO "{role}";
END IF; END $$;
"""
            for table, grants in (("outbox_event", "SELECT, UPDATE, DELETE"), ("outbox_organization", "SELECT")):
                sql += f"""DO $$ BEGIN IF to_regclass('aurea.{table}') IS NOT NULL THEN
  GRANT {grants} ON aurea.{table} TO "{role}";
END IF; END $$;
"""
    return sql


def _remap_restore_roles(sql: BinaryIO, output: BinaryIO, mapping: dict[str, str]) -> None:
    # Only the role positions in pg_restore's generated statements are portable.
    # Never substitute names in COPY data, SQL literals, routine bodies or policy expressions.
    names = {old.encode(): new.encode() for old, new in mapping.items()}
    identifier = rb'"(?:[^"]|"")*"|[a-zA-Z_][\w$]*'
    ident = rb"(?:" + identifier + rb")"
    policy = re.compile(rb"^(CREATE POLICY " + ident + rb" ON " + ident + rb"\." + ident +
                        rb"(?: AS \w+)?(?: FOR \w+)? TO )(" + ident + rb"(?:, " + ident + rb")*)")

    def role(token: bytes) -> bytes:
        if token == b"PUBLIC":
            return token
        new = names.get(token.strip(b'"'))
        return b'"' + new + b'"' if new else token

    delimiter = re.compile(rb"""--|['"]|(?<![\w$])\$\w*\$""")
    quote = None
    copying = False
    for line in sql:
        if copying:
            copying = line != b"\\.\n"
        elif not quote and line.startswith(b"COPY ") and line.endswith(b" FROM stdin;\n"):
            copying = True
        else:
            if not quote:
                if line.startswith(b"ALTER DEFAULT PRIVILEGES FOR ROLE "):
                    line = re.sub(rb"^ALTER DEFAULT PRIVILEGES FOR ROLE (\S+)",
                                  lambda m: b"ALTER DEFAULT PRIVILEGES FOR ROLE " + role(m[1]), line)
                if line.startswith((b"GRANT ", b"REVOKE ", b"ALTER DEFAULT PRIVILEGES ")):
                    line = re.sub(rb" (TO|FROM) (\S+?)(?= WITH GRANT OPTION;|;$)",
                                  lambda m: b" " + m[1] + b" " + role(m[2]), line)
                elif line.startswith(b"ALTER "):
                    line = re.sub(rb" OWNER TO (\S+);$", lambda m: b" OWNER TO " + role(m[1]) + b";", line)
                elif line.startswith(b"CREATE POLICY "):
                    line = policy.sub(lambda m: m[1] + re.sub(identifier, lambda t: role(t[0]), m[2]), line)
                elif line.startswith(b"SET SESSION AUTHORIZATION "):
                    line = re.sub(rb"'([^']+)';$", lambda m: b"'" + names.get(m[1], m[1]) + b"';", line)
            pos = 0
            while pos < len(line):
                if quote:
                    end = line.find(quote, pos)
                    if end < 0:
                        break
                    pos, quote = end + len(quote), None
                else:
                    match = delimiter.search(line, pos)
                    if not match or match[0] == b"--":
                        break
                    pos, quote = match.end(), match[0]
        output.write(line)
    if quote or copying:
        raise BackupError("Unexpected end of PostgreSQL restore SQL while mapping roles.")


def _restore_transaction(sql: BinaryIO, output: BinaryIO, preclean: str, post: str, mapping: dict[str, str]) -> None:
    # Keep pg_restore -1's BEGIN, session settings and final COMMIT. Without -1,
    # pg_restore emits separate commits for BLOBS, even when psql runs with -1.
    size = sql.seek(0, os.SEEK_END)
    sql.seek(0)
    header, settings, _ = sql.read(4096).partition(b"\nSET row_security = off;\n")
    header += settings
    tail = sql.seek(max(0, size - 4096))
    last, commit, footer = sql.read().rpartition(b"\nCOMMIT;\n")
    end = tail + len(last) + 1
    if (b"\nBEGIN;\n" not in header or not settings or not commit or end < len(header)
            or not footer.lstrip().startswith(b"--")):
        raise BackupError("Unexpected pg_restore transaction boundaries; database was not changed.")
    sql.truncate(end)
    sql.seek(len(header))
    # v5's pg_restore 18 emits this setting even for PostgreSQL 16, which lacks it.
    header = header.replace(b"\nSET transaction_timeout = 0;\n",
                            b"\nSELECT pg_catalog.set_config('transaction_timeout', '0', true)"
                            b" WHERE pg_catalog.current_setting('transaction_timeout', true) IS NOT NULL;\n", 1)
    output.write(header + preclean.encode() + b"\n")
    if mapping:
        _remap_restore_roles(sql, output, mapping)
    else:
        shutil.copyfileobj(sql, output, CHECKSUM_READ_CHUNK_SIZE)
    # Send COMMIT only after the entire dump and final checks.
    output.write(post.encode() + commit + footer)


def _run_pg_restore_with_list(
    repo_root: Path, service: ServiceDatabaseConnection, dump_path: Path, restore_list: str,
    command_env: dict[str, str], preclean: str, post: str, mapping: dict[str, str],
) -> None:
    script = r'''
set -eu
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
tar -xf - -C "$tmp"
pg_restore --single-transaction --use-list "$tmp/restore.list" --file=- "$tmp/dump"
'''
    connection = service.connection
    with tempfile.TemporaryFile(dir=dump_path.parent) as sql:
        _stream_restore_command(repo_root, service, [*_pg_client("sh"), "-c", script], command_env,
                                lambda output: _write_pg_restore_stream(output, dump_path, restore_list), sql)
        _stream_restore_command(repo_root, service, [*_pg_client("psql", connection), "-Xq", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                                dict(command_env, PGPASSWORD=connection.password),
                                lambda output: _restore_transaction(sql, output, preclean, post, mapping))


def _stream_restore_command(
    repo_root: Path, service: ServiceDatabaseConnection, command: list[str], command_env: dict[str, str],
    write_input: Callable[[BinaryIO], None], stdout: BinaryIO | int = subprocess.DEVNULL,
) -> None:
    with tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            command,
            cwd=repo_root,
            env=command_env,
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=stderr_file,
        )
        assert process.stdin is not None
        try:
            with process.stdin:
                write_input(process.stdin)
        except BrokenPipeError:
            if process.wait() == 0:
                raise BackupError(f"database restore stream closed early for {service.service}") from None
        finally:
            return_code = process.wait()
        stderr_file.seek(0)
        stderr_text = stderr_file.read().decode("utf-8", errors="replace")
    if return_code != 0:
        raise BackupError(
            f"database restore failed for {service.service}: "
            f"{_redact(stderr_text.strip(), [service.connection.password]) or 'unknown error'}"
        )


def _write_pg_restore_stream(output: BinaryIO, dump_path: Path, restore_list: str) -> None:
    with tarfile.open(fileobj=output, mode="w|") as archive:
        list_payload = restore_list.encode("utf-8")
        list_info = tarfile.TarInfo("restore.list")
        list_info.size = len(list_payload)
        archive.addfile(list_info, io.BytesIO(list_payload))
        dump_info = tarfile.TarInfo("dump")
        dump_info.size = dump_path.stat().st_size
        with dump_path.open("rb") as dump_file:
            archive.addfile(dump_info, dump_file)


def _restore_volume(
    payload_dir: Path,
    manifest: dict[str, object],
    repo_root: Path,
    logical_name: str,
    options: RestoreOptions,
) -> None:
    env_values = parse_env_file(repo_root / ".env") if (repo_root / ".env").is_file() else {}
    command_env = _command_env(env_values, options.plain_output)
    inventory = manifest.get("inventory")
    assert isinstance(inventory, dict)
    volume_paths = dict(_inventory_volumes(payload_dir, inventory))
    relative_path = volume_paths.get(logical_name)
    if relative_path is None:
        raise BackupError(f"backup archive does not contain volume archive for: {logical_name}")
    config = _compose_config_json(repo_root, command_env)
    declared_volumes = _declared_volumes(config, repo_root, command_env)
    if logical_name not in declared_volumes:
        raise BackupError(f"Docker volume is not declared in current compose config: {logical_name}")
    specs = {name: (service_name, mount_path) for name, service_name, mount_path in SELECTED_VOLUME_SPECS}
    service_name, mount_path = specs[logical_name]
    archive_path = payload_dir / relative_path
    report_step_message(f"Using service image {service_name}; source {relative_path}.")
    _run_volume_restore(repo_root, service_name, mount_path, archive_path, command_env)


def _restore_volumes(
    payload_dir: Path,
    manifest: dict[str, object],
    repo_root: Path,
    env_values: dict[str, str],
    command_env: dict[str, str],
) -> None:
    inventory = manifest.get("inventory")
    assert isinstance(inventory, dict)
    config = _compose_config_json(repo_root, command_env)
    declared_volumes = _declared_volumes(config, repo_root, command_env)
    specs = {logical_name: (service_name, mount_path) for logical_name, service_name, mount_path in SELECTED_VOLUME_SPECS}
    for logical_name, relative_path in _inventory_volumes(payload_dir, inventory):
        if logical_name not in declared_volumes:
            raise BackupError(f"Docker volume is not declared in current compose config: {logical_name}")
        service_name, mount_path = specs[logical_name]
        archive_path = payload_dir / relative_path
        print(f"Restoring volume: {logical_name}")
        _run_volume_restore(repo_root, service_name, mount_path, archive_path, command_env)


def _run_volume_restore(repo_root: Path, service_name: str, mount_path: str, archive_path: Path, command_env: dict[str, str]) -> None:
    quoted_mount = shlex.quote(mount_path)
    shell_script = (
        "command -v tar >/dev/null 2>&1 || { echo 'tar is not available in the service image.' >&2; exit 127; }; "
        f"test -d {quoted_mount} || {{ echo 'Volume mount path does not exist: {mount_path}' >&2; exit 1; }}; "
        f"find {quoted_mount} -mindepth 1 -maxdepth 1 -exec rm -rf {{}} +; "
        f"tar -xzf - -C {quoted_mount}"
    )
    command = [
        "docker",
        "compose",
        "run",
        "--rm",
        "--no-deps",
        "--entrypoint",
        "sh",
        service_name,
        "-c",
        shell_script,
    ]
    with archive_path.open("rb") as input_file, tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            command,
            cwd=repo_root,
            env=command_env,
            stdin=input_file,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
        )
        return_code = process.wait()
        stderr_file.seek(0)
        stderr_text = stderr_file.read().decode("utf-8", errors="replace")
    if return_code != 0:
        raise BackupError(f"volume restore failed for {service_name}: {stderr_text.strip() or 'unknown error'}")

def _format_bytes(value: int | None) -> str:
    if value is None:
        return "unknown size"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(max(0, value))
    for unit in units:
        if size < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _write_manifest(
    staging_dir: Path,
    created_at: datetime,
    target: TargetMetadata,
    sections: Sequence[str],
    warnings: Sequence[str],
    roles: dict[str, dict[str, str]],
    project_backup: object = None,
) -> None:
    payload: dict[str, object] = {
        "backup_format": 1,
        "created_at": created_at.isoformat(timespec="seconds"),
        "aurea_release": _target_release(target),
        "target": {
            "kind": target.kind,
            "name": target.name,
            "bundle": target.bundle,
        },
        "sections": list(sections),
        "warnings": list(dict.fromkeys(warnings)),
        "inventory": _build_inventory(staging_dir, sections),
    }
    if "databases" in sections:
        payload["database_dump_format"] = DATABASE_DUMP_FORMAT
        payload["database_dump_options"] = dict(DATABASE_DUMP_OPTIONS)
        payload["database_roles"] = roles
        if project_backup is not None:
            payload[ENGINE_PROJECT_BACKUP_KEY] = project_backup
    manifest_path = staging_dir / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _build_inventory(staging_dir: Path, sections: Sequence[str]) -> dict[str, object]:
    inventory: dict[str, object] = {}
    if "config" in sections:
        inventory["config_files"] = _inventory_files(staging_dir / "config")
    if "databases" in sections:
        database_files = _inventory_files(staging_dir / "db")
        inventory["databases"] = [
            {"service": _database_service_from_backup_path(path), "path": path}
            for path in database_files
            if path.endswith(".dump")
        ]
    if "volumes" in sections:
        volume_files = _inventory_files(staging_dir / "volumes")
        inventory["volumes"] = [
            {"logical_name": _volume_name_from_backup_path(path), "path": path}
            for path in volume_files
            if path.endswith(".tar.gz")
        ]
    return inventory


def _inventory_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(path.relative_to(directory.parent).as_posix() for path in _regular_files(directory))


def _database_service_from_backup_path(path: str) -> str:
    filename = Path(path).name
    return filename[: -len(".dump")] if filename.endswith(".dump") else Path(path).stem


def _volume_name_from_backup_path(path: str) -> str:
    filename = Path(path).name
    return filename[: -len(".tar.gz")] if filename.endswith(".tar.gz") else Path(path).stem


def _write_checksums(staging_dir: Path) -> None:
    checksum_path = staging_dir / "checksums.sha256"
    rows: list[str] = []
    for path in sorted(_regular_files(staging_dir), key=lambda item: item.relative_to(staging_dir).as_posix()):
        if path == checksum_path:
            continue
        digest = _sha256_file(path)
        rows.append(f"{digest}  {path.relative_to(staging_dir).as_posix()}")
    checksum_path.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as input_file:
        for chunk in iter(lambda: input_file.read(CHECKSUM_READ_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _regular_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*"):
        if path.is_file():
            yield path


def _create_archive(staging_dir: Path, archive_path: Path) -> None:
    _ensure_archive_path_available(archive_path)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{archive_path.name}.", suffix=".tmp", dir=archive_path.parent)
    os.close(fd)
    temporary_archive = Path(temporary_name)
    try:
        with tarfile.open(temporary_archive, "w:gz") as archive:
            for path in sorted(staging_dir.iterdir(), key=lambda item: item.name):
                archive.add(path, arcname=path.name, recursive=True)
        _publish_archive_without_overwrite(temporary_archive, archive_path)
    finally:
        temporary_archive.unlink(missing_ok=True)
    report_step_message(f"Final archive size: {_format_bytes(archive_path.stat().st_size)}.")


def _publish_archive_without_overwrite(source_path: Path, archive_path: Path) -> None:
    try:
        os.link(source_path, archive_path)
        return
    except FileExistsError as exc:
        raise BackupError(f"backup archive already exists: {archive_path}") from exc
    except OSError:
        pass

    try:
        with source_path.open("rb") as source, archive_path.open("xb") as destination:
            shutil.copyfileobj(source, destination, length=CHECKSUM_READ_CHUNK_SIZE)
    except FileExistsError as exc:
        raise BackupError(f"backup archive already exists: {archive_path}") from exc
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise


def _running_services(repo_root: Path, command_env: dict[str, str]) -> list[str] | None:
    completed = subprocess.run(
        ["docker", "compose", "ps", "--status", "running", "--services"],
        cwd=repo_root,
        env=command_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        return None
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def _command_env(env_values: dict[str, str], plain_output: bool) -> dict[str, str]:
    command_env = os.environ.copy()
    profiles = env_values.get("COMPOSE_PROFILES", "")
    if profiles:
        command_env["COMPOSE_PROFILES"] = profiles
    else:
        command_env.pop("COMPOSE_PROFILES", None)
    if plain_output:
        command_env["COMPOSE_ANSI"] = "never"
        command_env["COMPOSE_PROGRESS"] = "plain"
        command_env["COMPOSE_STATUS_STDOUT"] = "1"
    return command_env


def _chmod_private(path: Path, *, directory: bool) -> None:
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        pass


def _redact(text: str, secrets: Sequence[str]) -> str:
    return redact(text, secrets)
