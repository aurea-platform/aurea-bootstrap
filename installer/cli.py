from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .backup import BackupOptions, RestoreOptions, run_backup_create, run_backup_restore
from .checks import check_docker_compose, check_docker_daemon, check_executable
from .cli_ui import (
    CliConsole,
    InstallProgress,
    StepExecution,
    StepPhase,
    extract_warning_lines,
    redact_sensitive_output,
    step_reporting,
    timed,
)
from .compose_commands import run_down, run_logs, run_pull, run_status, run_up, run_install_services
from .doctor import _check_obsolete_env_variables, _check_ports, run_doctor
from .docker_gid import append_env_value, ensure_docker_gid_in_env, remove_env_value, update_env_value
from .env_file import parse_env_file
from .env_override import shell_env_override_warning_lines, shell_env_overrides
from .env_validate import validate_env_files, normalize_public_url
from .init_env import keycloak_server_path_from_public_url, run_init
from .keycloak_bootstrap import KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR, KeycloakBootstrapError, SeedResult, keycloak_bootstrap_http_client, keycloak_bootstrap_uses_local_transport, run_keycloak_bootstrap, run_keycloak_seed, run_keycloak_seed_result, run_keycloak_theme_set, run_mcp_client_create
from .postgres_bootstrap import (
    BootstrapError,
    run_dashboards_features_application_bootstrap,
    run_dashboards_tasks_application_bootstrap,
    run_db_bootstrap,
    run_db_configure_fdw,
    run_features_access_bootstrap,
    run_engine_function_access_bootstrap,
    run_engine_message_queue_config_bootstrap,
    run_engine_rls_provisioning,
    run_engine_verify_rls,
    ensure_engine_runtime_env_values,
    ensure_project_migration_env_values,
    run_installation_migrations_barrier,
    run_render_database_provisioning_sql,
    run_render_rls_provisioning_sql,
    run_release_engine_liquibase_lock,
    run_verify_rls_roles,
    validate_keycloak_fdw,
    validate_existing_postgres_connections,
)
from .postgres_config import DATABASE_SERVICES, PostgresConfigError, PostgresPlan, build_postgres_plan, parse_compose_profiles, parse_jdbc_postgres_url
from .process import REPO_ROOT
from .redaction import REDACTED, is_secret_key, redact, secret_values
from .release_manager_credentials import configure_release_manager_credentials
from .release_manager_filesystem import configure_release_manager_filesystem_access
from .secrets import ENCRYPTION_KEYS, encryption_key_init_hint, generate_secret
from .self_install import install_cli, uninstall_cli
from .target_commands import show_target, use_latest_release, use_target
from .target_apply import apply_target, print_fingerprint
from .targets import has_active_target, print_no_active_installation_target, read_active_target, refresh_active_target, target_display_path, shared_features_target


ENV_VAR_NAME_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")
INSTALL_POSTGRES_SERVICES = DATABASE_SERVICES
INSTALL_READY_TIMEOUT_SECONDS = 900
REPAIRABLE_DATABASE_SERVICES = ("admin", "dashboards", "engine", "features", "keycloak", "modeler")
SERVICE_CLIENT_SECRET_VARS = {
    "admin": "ADMIN_CLIENT_SECRET",
    "dashboards": "DASHBOARDS_CLIENT_SECRET",
    "engine": "ENGINE_CLIENT_SECRET",
    "features": "FEATURES_CLIENT_SECRET",
    "modeler": "MODELER_CLIENT_SECRET",
}
SERVICE_LIQUIBASE_VARS = {
    "admin": ("ADMIN_LIQUIBASE_USER", "ADMIN_LIQUIBASE_PASSWORD"),
    "dashboards": ("DASHBOARDS_LIQUIBASE_USER", "DASHBOARDS_LIQUIBASE_PASSWORD"),
    "modeler": ("MODELER_LIQUIBASE_USER", "MODELER_LIQUIBASE_PASSWORD"),
}


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser()
        args = parser.parse_args(argv)

        if not hasattr(args, "handler"):
            parser.print_help()
            return 1

        return args.handler(args)
    except KeyboardInterrupt:
        print("Operation cancelled.")
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aurea",
        description="Local Aurea bootstrap CLI. Transitional entrypoint for the future installer.",
    )
    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser("init", help="Initialize local Aurea .env configuration")
    init_parser.add_argument("--force", action="store_true", help="Backup and replace existing .env without prompting")
    init_parser.set_defaults(handler=lambda args: run_init(force=args.force))

    install_parser = subparsers.add_parser("install", help="Install Aurea using the configured PostgreSQL setup")
    install_parser.add_argument("--verbose", action="store_true", help="Show detailed install output")
    install_parser.add_argument("--keycloak-transport", choices=["auto", "local", "public"], default="auto",
                                help="Bootstrap transport: auto selects loopback for the standard public /auth mapping")
    install_parser.add_argument(
        "--write-initial-admin-credentials",
        metavar="PATH",
        type=Path,
        help="Write initial Aurea admin credentials to a JSON file for automation",
    )
    install_parser.add_argument(
        "--initial-admin-password",
        metavar="PASSWORD",
        help="Set the initial Aurea application admin password without printing it",
    )
    install_parser.set_defaults(
        handler=lambda args: run_install(
            verbose=args.verbose,
            initial_admin_credentials_path=args.write_initial_admin_credentials,
            initial_admin_password=args.initial_admin_password,
            **({"keycloak_transport": args.keycloak_transport} if args.keycloak_transport != "auto" else {}),
        )
    )

    doctor_parser = subparsers.add_parser("doctor", help="Run environment diagnostics")
    doctor_parser.add_argument("--verbose", action="store_true", help="Show all diagnostic checks and their details")
    doctor_parser.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="Control ANSI colors")
    doctor_parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    doctor_parser.set_defaults(handler=lambda args: run_doctor(verbose=args.verbose, color="never" if args.no_color else args.color))

    self_parser = subparsers.add_parser("self", help="Manage aurea CLI installation")
    self_parser.set_defaults(handler=lambda _args, p=self_parser: print_help(p))
    self_subparsers = self_parser.add_subparsers(dest="self_command")
    self_install = self_subparsers.add_parser("install", help="Install aurea symlink into /usr/local/bin")
    self_install.set_defaults(handler=lambda _args: install_cli())
    self_uninstall = self_subparsers.add_parser("uninstall", help="Remove aurea symlink from /usr/local/bin")
    self_uninstall.set_defaults(handler=lambda _args: uninstall_cli())

    env_parser = subparsers.add_parser("env", help="Environment file commands")
    env_parser.set_defaults(handler=lambda _args, p=env_parser: print_help(p))
    env_subparsers = env_parser.add_subparsers(dest="env_command")
    validate_parser = env_subparsers.add_parser("validate", help="Validate .env against compose.yaml")
    validate_parser.set_defaults(handler=handle_env_validate)
    set_parser = env_subparsers.add_parser("set", help="Set or add a value in .env")
    set_parser.add_argument("name", help="Environment variable name, e.g. AUREA_BOOTSTRAP_ROOT")
    set_parser.add_argument("value", help="Environment variable value")
    set_parser.set_defaults(handler=handle_env_set)
    unset_parser = env_subparsers.add_parser("unset", help="Remove a value from .env")
    unset_parser.add_argument("name", help="Environment variable name, e.g. AUREA_BOOTSTRAP_ROOT")
    unset_parser.set_defaults(handler=handle_env_unset)
    repair_parser = env_subparsers.add_parser("repair", help="Repair selected .env values")
    repair_parser.set_defaults(handler=lambda _args, p=repair_parser: print_help(p))
    repair_subparsers = repair_parser.add_subparsers(dest="env_repair_command")
    for service_name in REPAIRABLE_DATABASE_SERVICES:
        repair_service = repair_subparsers.add_parser(service_name, help=f"Add missing {service_name} variables without replacing .env")
        repair_service.set_defaults(handler=handle_env_repair_service, service=service_name)
    repair_whitespace = repair_subparsers.add_parser("quote-whitespace", help="Quote .env values containing whitespace without replacing .env")
    repair_whitespace.set_defaults(handler=handle_env_repair_quote_whitespace)

    config_parser = subparsers.add_parser("config", help="Configuration commands")
    config_parser.set_defaults(handler=lambda _args, p=config_parser: print_help(p))
    config_subparsers = config_parser.add_subparsers(dest="config_command")
    public_url_parser = config_subparsers.add_parser("public-url", help="Manage public URL")
    public_url_parser.set_defaults(handler=lambda _args, p=public_url_parser: print_help(p))
    public_url_subparsers = public_url_parser.add_subparsers(dest="public_url_command")
    public_url_set = public_url_subparsers.add_parser("set", help="Set Aurea public URL")
    public_url_set.add_argument("url", help="New public URL, e.g. https://aurea.example.com")
    public_url_set.set_defaults(handler=handle_config_public_url_set)

    backup_parser = subparsers.add_parser("backup", help="Backup local Aurea configuration, databases and selected volumes")
    backup_parser.set_defaults(handler=lambda _args, p=backup_parser: print_help(p))
    backup_subparsers = backup_parser.add_subparsers(dest="backup_command")
    backup_create = backup_subparsers.add_parser("create", help="Create an Aurea backup archive")
    backup_create.add_argument("--config-only", action="store_true", help="Backup only local configuration files")
    backup_create.add_argument("--database-only", action="store_true", help="Backup only PostgreSQL databases")
    backup_create.add_argument("--volumes-only", action="store_true", help="Backup only selected Docker named volumes")
    backup_create.add_argument("--no-volumes", action="store_true", help="Skip selected Docker named volumes")
    backup_create.add_argument(
        "--database",
        dest="databases",
        action="append",
        default=[],
        metavar="SERVICE",
        help="Backup only the selected database service; may be used multiple times",
    )
    backup_create.add_argument("--output-dir", type=Path, help="Directory for backup archives; defaults to .aurea/backups")
    backup_create.add_argument("--name", help="Optional readable suffix for the backup archive name")
    backup_create.add_argument("--plain-output", action="store_true", help="Use plain Docker Compose output")
    backup_create.add_argument(
        "--exclude-large-objects",
        action="store_true",
        help="Exclude PostgreSQL large objects from database dumps instead of failing when they cannot be read",
    )
    backup_create.set_defaults(handler=handle_backup_create)

    backup_restore = backup_subparsers.add_parser("restore", help="Restore an Aurea backup archive")
    backup_restore.add_argument("archive", type=Path, help="Backup archive created by aurea backup create")
    backup_restore.add_argument("--config-only", action="store_true", help="Restore only local configuration files")
    backup_restore.add_argument("--database-only", action="store_true", help="Restore only PostgreSQL databases")
    backup_restore.add_argument("--volumes-only", action="store_true", help="Restore only selected Docker named volumes")
    backup_restore.add_argument("--no-volumes", action="store_true", help="Skip selected Docker named volumes")
    backup_restore.add_argument("--database", dest="databases", action="append", default=[], metavar="SERVICE", help="Restore only the selected database service; may be used multiple times")
    backup_restore.add_argument("--volume", dest="volumes", action="append", default=[], metavar="NAME", help="Restore only the selected Docker named volume; may be used multiple times")
    backup_restore.add_argument("--dry-run", action="store_true", help="Verify the archive and print the restore plan without changing files, databases or volumes")
    backup_restore.add_argument("--yes", action="store_true", help="Skip interactive confirmation")
    backup_restore.add_argument("--force-running", action="store_true", help="Allow restore while Docker Compose services are running")
    backup_restore.add_argument("--allow-target-mismatch", action="store_true", help="Allow restoring a backup created for a different active target")
    backup_restore.add_argument("--plain-output", action="store_true", help="Use plain Docker Compose output")
    backup_restore.set_defaults(handler=handle_backup_restore)

    db_parser = subparsers.add_parser("db", help="Database commands")
    db_parser.set_defaults(handler=lambda _args, p=db_parser: print_help(p))
    db_subparsers = db_parser.add_subparsers(dest="db_command")
    db_bootstrap = db_subparsers.add_parser("bootstrap", help="Create PostgreSQL databases and users")
    db_bootstrap.set_defaults(handler=lambda _args: run_db_bootstrap())
    db_render_rls_sql = db_subparsers.add_parser(
        "render-rls-provisioning-sql",
        help="Render DBA SQL for migrating existing RLS database roles",
    )
    db_render_rls_sql.set_defaults(handler=lambda _args: run_render_rls_provisioning_sql())
    db_render_provisioning_sql = db_subparsers.add_parser(
        "render-provisioning-sql",
        help="Render DBA SQL for creating one service database and role",
    )
    db_render_provisioning_sql.add_argument(
        "--service",
        choices=[*INSTALL_POSTGRES_SERVICES, "project-migrations"],
        default="features",
        help="Database service to provision (default: features)",
    )
    db_render_provisioning_sql.set_defaults(handler=lambda args: run_render_database_provisioning_sql(args.service))
    db_create = db_subparsers.add_parser(
        "create",
        help="Render DBA SQL for creating one service database and role",
    )
    db_create.add_argument(
        "service",
        choices=[*INSTALL_POSTGRES_SERVICES, "project-migrations"],
        help="Database service or project migration login to provision",
    )
    db_create.add_argument("--sql", action="store_true", help="Render SQL instead of applying it through maintenance access")
    db_create.set_defaults(
        handler=lambda args: (
            run_render_database_provisioning_sql(args.service)
            if args.sql
            else run_db_bootstrap(REPO_ROOT, services=[args.service])
        )
    )
    db_verify_rls = db_subparsers.add_parser("verify-rls-roles", help="Verify RLS runtime and Liquibase database roles")
    db_verify_rls.set_defaults(handler=lambda _args: run_verify_rls_roles())
    db_engine_rls_provision = db_subparsers.add_parser("provision-engine-rls", help="Provision Engine RLS roles, ownership and grants")
    db_engine_rls_provision.set_defaults(handler=lambda _args: run_engine_rls_provisioning())
    db_configure_fdw = db_subparsers.add_parser("configure-fdw", help="Configure Keycloak FDW foreign schemas")
    db_configure_fdw.set_defaults(handler=lambda _args: run_db_configure_fdw())
    db_configure_message_queue = db_subparsers.add_parser("configure-message-queue", help="Update Engine RabbitMQ connection configuration")
    db_configure_message_queue.set_defaults(handler=lambda _args: run_engine_message_queue_config_bootstrap())
    db_engine_access = db_subparsers.add_parser("bootstrap-engine-access", help="Initialize Engine function access grants")
    db_engine_access.set_defaults(handler=lambda _args: run_engine_function_access_bootstrap())
    db_features_access = db_subparsers.add_parser("grant-features", help="Grant and verify Features access to Engine DB (v5, BPMN)")
    db_features_access.set_defaults(handler=handle_db_grant_features)
    db_release_lock = db_subparsers.add_parser("release-liquibase-lock", help="Release a Liquibase changelog lock")
    db_release_lock_subparsers = db_release_lock.add_subparsers(dest="liquibase_service")
    db_release_engine_lock = db_release_lock_subparsers.add_parser("engine", help="Release Engine Liquibase changelog lock")
    db_release_engine_lock.add_argument("--force", action="store_true", help="Release without interactive confirmation")
    db_release_engine_lock.set_defaults(handler=lambda args: run_release_engine_liquibase_lock(force=args.force))

    engine_verify_rls = subparsers.add_parser("verify-rls-engine", help="Verify Engine organization RLS")
    engine_verify_rls.set_defaults(handler=lambda _args: run_engine_verify_rls())

    keycloak_parser = subparsers.add_parser("keycloak", help="Keycloak commands")
    keycloak_parser.set_defaults(handler=lambda _args, p=keycloak_parser: print_help(p))
    keycloak_subparsers = keycloak_parser.add_subparsers(dest="keycloak_command")
    keycloak_bootstrap = keycloak_subparsers.add_parser("bootstrap", help="Bootstrap Aurea Keycloak realm configuration")
    keycloak_bootstrap.add_argument("--transport", choices=["auto", "local", "public"], default="auto")
    keycloak_bootstrap.set_defaults(handler=lambda args: run_keycloak_bootstrap(**({"transport": args.transport} if args.transport != "auto" else {})))
    keycloak_seed = keycloak_subparsers.add_parser("seed", help="Create initial Aurea tenant and application admin")
    keycloak_seed.add_argument("--transport", choices=["auto", "local", "public"], default="auto")
    keycloak_seed.set_defaults(handler=lambda args: run_keycloak_seed(**({"transport": args.transport} if args.transport != "auto" else {})))
    keycloak_theme = keycloak_subparsers.add_parser("theme", help="Manage Keycloak realm theme")
    keycloak_theme.set_defaults(handler=lambda _args, p=keycloak_theme: print_help(p))
    keycloak_theme_subparsers = keycloak_theme.add_subparsers(dest="keycloak_theme_command")
    keycloak_theme_set = keycloak_theme_subparsers.add_parser("set", help="Set Keycloak realm login theme")
    keycloak_theme_set.add_argument("theme", help="Login theme name, e.g. aurea-cosmic")
    keycloak_theme_set.set_defaults(handler=lambda args: run_keycloak_theme_set(args.theme))

    mcp = subparsers.add_parser("mcp", help="Aurea MCP configuration")
    mcp.set_defaults(handler=lambda _args, p=mcp: print_help(p))
    mcp_commands = mcp.add_subparsers(dest="mcp_command")
    mcp_client = mcp_commands.add_parser("client", help="Explicitly register an external MCP consumer")
    mcp_client.set_defaults(handler=lambda _args, p=mcp_client: print_help(p))
    mcp_client_commands = mcp_client.add_subparsers(dest="mcp_client_command")
    mcp_client_create = mcp_client_commands.add_parser("create", help="Create/update the shared OpenCode OAuth client for Application and/or Process MCP")
    mcp_client_create.add_argument("--preset", required=True, choices=["opencode"])
    mcp_client_create.add_argument("--redirect-uri", help="Exact HTTPS or HTTP loopback callback URI (default: OpenCode v2 loopback callback)")
    mcp_client_create.add_argument("--scope", help="Optional for --preset opencode; space-separated MCP capabilities replacing the default read configure admin act deploy")
    mcp_client_create.set_defaults(handler=lambda args: run_mcp_client_create(args.preset, redirect_uri=args.redirect_uri, scope=args.scope))

    target_parser = subparsers.add_parser("target", help="Target selection commands")
    target_parser.set_defaults(handler=lambda _args, p=target_parser: print_help(p))
    target_subparsers = target_parser.add_subparsers(dest="target_command")
    target_show = target_subparsers.add_parser("show", help="Show active or selected target")
    target_show.add_argument("target", nargs="?", help="Optional target name or path")
    target_show.set_defaults(handler=handle_target_show)
    target_use = target_subparsers.add_parser("use", help="Use release or channel target")
    target_use.add_argument("target", help="Available release version or channel name (or its relative path)")
    target_use.set_defaults(handler=handle_target_use)
    target_refresh = target_subparsers.add_parser("refresh", help="Refresh generated compose.yaml for the active target")
    target_refresh.set_defaults(handler=handle_target_refresh)
    target_latest = target_subparsers.add_parser("use-latest", help="Use latest deployable release")
    target_latest.set_defaults(handler=lambda _args: use_latest_release())
    target_digest = target_subparsers.add_parser("fingerprint", help="Print the prepared target/image selection SHA-256")
    target_digest.set_defaults(handler=lambda _args: print_fingerprint())
    target_apply = target_subparsers.add_parser("apply", help="Apply local images and wait for service readiness")
    target_apply.add_argument("--exclude-release-manager", action="store_true")
    target_apply.add_argument("--exclude-proxy", action="store_true")
    target_apply.add_argument("--wait-timeout", type=int, default=INSTALL_READY_TIMEOUT_SECONDS, metavar="SECONDS")
    target_apply.set_defaults(handler=lambda args: apply_target(exclude_release_manager=args.exclude_release_manager,
                               exclude_proxy=args.exclude_proxy, wait_timeout=args.wait_timeout))

    pull_parser = subparsers.add_parser("pull", help="Pull Aurea images without starting containers")
    pull_parser.add_argument("--plain-output", action="store_true", help="Use plain Docker Compose output")
    pull_parser.add_argument("--safe-progress", action="store_true", help="Stream plain progress without raw registry or helper output")
    pull_parser.add_argument("services", nargs="*", help="Optional service names to pull")
    pull_parser.set_defaults(handler=handle_pull)

    up_parser = subparsers.add_parser("up", help="Start Aurea using the active target without an explicit pull")
    up_parser.add_argument("--pull", action="store_true", help="Pull selected images before starting services")
    up_parser.add_argument("--plain-output", action="store_true", help="Use plain Docker Compose output")
    up_parser.add_argument("--exclude-release-manager", action="store_true", help="Do not start aurea-release-manager")
    up_parser.add_argument("--exclude-proxy", action="store_true", help="Do not start aurea-proxy")
    up_parser.add_argument("services", nargs="*", help="Optional service names to start")
    up_parser.set_defaults(handler=handle_up)

    down_parser = subparsers.add_parser("down", help="Stop Aurea using the active target")
    down_parser.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to docker compose down")
    down_parser.set_defaults(handler=lambda args: run_down(args.args))

    status_parser = subparsers.add_parser("status", help="Show current Aurea environment status")
    status_parser.add_argument("args", nargs=argparse.REMAINDER, help="Arguments passed to docker compose ps")
    status_parser.set_defaults(handler=lambda args: run_status(args.args))

    logs_parser = subparsers.add_parser("logs", help="Show or follow logs for an Aurea service")
    logs_parser.add_argument("service", help="Aurea service key, e.g. engine")
    logs_parser.add_argument("lines", nargs="?", type=int, metavar="LINES", help="Show the last LINES entries")
    logs_parser.add_argument("--follow", action="store_true", help="Continue following new log entries")
    logs_parser.set_defaults(handler=handle_logs)

    return parser


def print_help(parser: argparse.ArgumentParser) -> int:
    parser.print_help()
    return 1



def handle_backup_create(args: argparse.Namespace) -> int:
    return run_backup_create(
        BackupOptions(
            config_only=args.config_only,
            database_only=args.database_only,
            volumes_only=args.volumes_only,
            no_volumes=args.no_volumes,
            databases=tuple(args.databases),
            output_dir=args.output_dir,
            name=args.name,
            plain_output=args.plain_output,
            exclude_large_objects=args.exclude_large_objects,
        )
    )

def handle_backup_restore(args: argparse.Namespace) -> int:
    return run_backup_restore(
        RestoreOptions(
            archive_path=args.archive,
            config_only=args.config_only,
            database_only=args.database_only,
            volumes_only=args.volumes_only,
            no_volumes=args.no_volumes,
            databases=tuple(args.databases),
            volumes=tuple(args.volumes),
            dry_run=args.dry_run,
            yes=args.yes,
            force_running=args.force_running,
            allow_target_mismatch=args.allow_target_mismatch,
            plain_output=args.plain_output,
        )
    )


def handle_db_grant_features(_args: argparse.Namespace) -> int:
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        print("Error: .env was not found. Run aurea init first.")
        return 1
    if not shared_features_target(REPO_ROOT):
        print("Error: aurea db grant-features requires an active target with compose_bundle: v5.")
        return 1
    values = parse_env_file(env_path)
    if "bpmn" not in parse_compose_profiles(values.get("COMPOSE_PROFILES", "")):
        print("Error: aurea db grant-features requires the BPMN profile (COMPOSE_PROFILES=bpmn).")
        return 1
    return run_features_access_bootstrap(REPO_ROOT)


def handle_target_show(args: argparse.Namespace) -> int:
    return show_target(args.target)


def handle_target_use(args: argparse.Namespace) -> int:
    return use_target(args.target)


def handle_target_refresh(_args: argparse.Namespace) -> int:
    if not has_active_target(REPO_ROOT):
        print_no_active_installation_target()
        return 1
    print("Refreshing active target...")
    exit_code = refresh_active_target()
    if exit_code != 0:
        print("Could not refresh active installation target.")
        print("Check current-release and target files, then try again.")
    return exit_code


def handle_env_validate(_args: argparse.Namespace) -> int:
    env_path = REPO_ROOT / ".env"
    compose_path = REPO_ROOT / "compose.yaml"

    if not compose_path.exists():
        print("Error: compose.yaml was not found.")
        print("Run aurea target use <target> to generate compose.yaml first.")
        return 1
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Create local .env before validating the environment.")
        return 1

    return validate_env_against_compose(env_path, compose_path)


def handle_env_set(args: argparse.Namespace) -> int:
    return set_env_value(args.name, args.value)


def handle_env_unset(args: argparse.Namespace) -> int:
    return unset_env_value(args.name)


def set_env_value(name: str, value: str) -> int:
    if not ENV_VAR_NAME_PATTERN.fullmatch(name):
        print("Invalid environment variable name.")
        print("Expected format: uppercase letters, digits and underscores, starting with a letter or underscore.")
        return 1

    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    old_value = env_values.get(name)
    if old_value is None:
        append_env_value(env_path, "Manual environment overrides", name, value)
        print(f"{name} added to .env")
    else:
        update_env_value(env_path, name, value)
        print(f"{name} updated in .env")
        print(f"Old: {REDACTED if is_secret_key(name) else old_value}")
    print(f"New: {REDACTED if is_secret_key(name) else value}")
    return 0


def unset_env_value(name: str) -> int:
    if not ENV_VAR_NAME_PATTERN.fullmatch(name):
        print("Invalid environment variable name.")
        print("Expected format: uppercase letters, digits and underscores, starting with a letter or underscore.")
        return 1

    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        print("Run aurea init first.")
        return 1

    removed = remove_env_value(env_path, name)
    if removed:
        print(f"{name} removed from .env")
    else:
        print(f"{name} was not set in .env")
    return 0


def handle_env_repair_service(args: argparse.Namespace) -> int:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        print("Error: .env was not found. Run aurea init first.")
        return 1

    values = parse_env_file(env_path)
    service = args.service
    if service == "keycloak":
        names = [
            "KEYCLOAK_DATABASE_HOST",
            "KEYCLOAK_DATABASE_PORT",
            "KEYCLOAK_DATABASE_NAME",
            "KEYCLOAK_DATABASE_USERNAME",
            "KEYCLOAK_DATABASE_PASSWORD",
        ]
    else:
        names = [
            f"{service.upper()}_DATABASE_URL",
            f"{service.upper()}_DATABASE_USERNAME",
            f"{service.upper()}_DATABASE_PASSWORD",
            SERVICE_CLIENT_SECRET_VARS[service],
            *SERVICE_LIQUIBASE_VARS.get(service, ()),
        ]
    missing = [name for name in names if not values.get(name)]
    if service == "features":
        missing = [name for name in missing if name != "FEATURES_DATABASE_URL"]
    if not missing:
        print(f"{service} environment variables are already configured.")
        return 0

    generated: dict[str, str] = {}
    source_url = next((values.get(name, "") for name in ["ADMIN_DATABASE_URL", "DASHBOARDS_DATABASE_URL", "ENGINE_DATABASE_URL", "MODELER_DATABASE_URL"] if values.get(name)), "")
    if service == "keycloak" and not source_url and values.get("KEYCLOAK_DATABASE_HOST"):
        source_url = f"jdbc:postgresql://{values['KEYCLOAK_DATABASE_HOST']}:{values.get('KEYCLOAK_DATABASE_PORT', '5432')}/keycloak"
    if not source_url:
        print(f"Error: cannot derive {service.upper()} database connection from the existing .env.")
        print("Set the database host/URL manually with aurea env set, then rerun this command.")
        return 1
    if service != "keycloak" and f"{service.upper()}_DATABASE_URL" in missing:
        try:
            parsed = parse_jdbc_postgres_url(source_url)
        except PostgresConfigError:
            print(f"Error: cannot derive {service.upper()}_DATABASE_URL from an existing service database URL.")
            print("Set it manually with:")
            print(f"  aurea env set {service.upper()}_DATABASE_URL jdbc:postgresql://<host>:<port>/{service}")
            return 1
        database = parsed.database
        for suffix in ("admin", "dashboards", "engine", "features", "modeler"):
            if database.endswith(suffix):
                database = database[: -len(suffix)] + service
                break
        else:
            database = service
        generated[f"{service.upper()}_DATABASE_URL"] = f"jdbc:postgresql://{parsed.host}:{parsed.port}/{database}"
    if service == "keycloak":
        if "KEYCLOAK_DATABASE_HOST" in missing:
            parsed = parse_jdbc_postgres_url(source_url)
            generated["KEYCLOAK_DATABASE_HOST"] = parsed.host
        if "KEYCLOAK_DATABASE_PORT" in missing:
            parsed = parse_jdbc_postgres_url(source_url)
            generated["KEYCLOAK_DATABASE_PORT"] = parsed.port
        if "KEYCLOAK_DATABASE_NAME" in missing:
            generated["KEYCLOAK_DATABASE_NAME"] = "keycloak"
        if "KEYCLOAK_DATABASE_USERNAME" in missing:
            generated["KEYCLOAK_DATABASE_USERNAME"] = "keycloak"
        if "KEYCLOAK_DATABASE_PASSWORD" in missing:
            generated["KEYCLOAK_DATABASE_PASSWORD"] = generate_secret()
    else:
        if f"{service.upper()}_DATABASE_USERNAME" in missing:
            generated[f"{service.upper()}_DATABASE_USERNAME"] = service
        if f"{service.upper()}_DATABASE_PASSWORD" in missing:
            generated[f"{service.upper()}_DATABASE_PASSWORD"] = generate_secret()
        secret_name = SERVICE_CLIENT_SECRET_VARS[service]
        if secret_name in missing:
            generated[secret_name] = generate_secret()
        if service in SERVICE_LIQUIBASE_VARS:
            liquibase_user, liquibase_password = SERVICE_LIQUIBASE_VARS[service]
            if liquibase_user in missing:
                generated[liquibase_user] = f"{service}_liquibase"
            if liquibase_password in missing:
                generated[liquibase_password] = generate_secret()

    for name, value in generated.items():
        if name in values:
            update_env_value(env_path, name, value)
        else:
            append_env_value(env_path, f"{service.title()} service", name, value)
    print(f"Added missing {service} environment variables without replacing .env:")
    for name in generated:
        print(f"  {name}")
    print("Run:")
    print("  aurea env validate")
    print("  aurea install")
    return 0


def handle_env_repair_quote_whitespace(_args: argparse.Namespace) -> int:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        print("Error: .env was not found. Run aurea init first.")
        return 1

    original = env_path.read_text(encoding="utf-8-sig")
    lines = original.splitlines(keepends=True)
    changed_lines: list[int] = []
    repaired: list[str] = []
    for line_number, raw_line in enumerate(lines, start=1):
        newline = "\n" if raw_line.endswith("\n") else ""
        content = raw_line[:-1] if newline else raw_line
        stripped = content.strip()
        if not stripped or stripped.startswith("#"):
            repaired.append(raw_line)
            continue
        prefix = content[: len(content) - len(content.lstrip())]
        candidate = stripped[len("export ") :].lstrip() if stripped.startswith("export ") else stripped
        if "=" not in candidate:
            repaired.append(raw_line)
            continue
        name, value = candidate.split("=", 1)
        value = value.strip()
        if not value or value[0] in {"'", '"'} or not any(char.isspace() for char in value):
            repaired.append(raw_line)
            continue
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        export_prefix = "export " if stripped.startswith("export ") else ""
        repaired.append(f"{prefix}{export_prefix}{name}=\"{escaped}\"{newline}")
        changed_lines.append(line_number)

    if not changed_lines:
        print("No unquoted whitespace values found in .env.")
        return 0
    backup_path = env_path.with_name(f".env.{datetime.now().strftime('%Y%m%d-%H%M%S')}.bak")
    shutil.copy2(env_path, backup_path)
    env_path.write_text("".join(repaired), encoding="utf-8")
    print("Quoted .env values containing whitespace without changing other entries.")
    print("Lines: " + ", ".join(str(line) for line in changed_lines))
    print(f"Backup: {backup_path.name}")
    print("Run:")
    print("  aurea doctor")
    return 0


def handle_config_public_url_set(args: argparse.Namespace) -> int:
    return set_public_url(args.url)


def print_invalid_public_url() -> None:
    print("Invalid public URL. Expected absolute URL, for example:")
    print("  https://aurea.example.com")


def set_public_url(public_url: str) -> int:
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        print("Run aurea init first.")
        return 1

    normalized_url = normalize_public_url(public_url)
    if normalized_url is None:
        print_invalid_public_url()
        return 1

    lines = env_path.read_text(encoding="utf-8").splitlines()
    replacements = {
        "AUREA_PUBLIC_URL": normalized_url,
        "KEYCLOAK_SERVER_PATH": keycloak_server_path_from_public_url(normalized_url),
    }
    seen: set[str] = set()
    updated_lines: list[str] = []
    for line in lines:
        name = line.split("=", 1)[0] if "=" in line else ""
        if name in replacements:
            updated_lines.append(f"{name}={replacements[name]}")
            seen.add(name)
        else:
            updated_lines.append(line)
    for name, value in replacements.items():
        if name not in seen:
            updated_lines.append(f"{name}={value}")
    env_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
    print("Public URL updated.")
    print(f"  AUREA_PUBLIC_URL={normalized_url}")
    print(f"  KEYCLOAK_SERVER_PATH={replacements['KEYCLOAK_SERVER_PATH']}")
    print("Run aurea up to apply the change.")
    return 0


def handle_pull(args: argparse.Namespace) -> int:
    if args.safe_progress:
        from .update_progress import update_progress
        try:
            with update_progress(REPO_ROOT):
                return run_pull(plain_output=True, safe_progress=True, services=args.services)
        except (OSError, ValueError):
            print("Error: Cannot read the target or start the image pull. Check the checkout and Docker CLI.")
            return 1
    return run_pull(plain_output=args.plain_output, services=args.services)


def handle_up(args: argparse.Namespace) -> int:
    names = shell_env_overrides(REPO_ROOT / ".env")
    if names:
        print("[! WARN] Shell environment overrides .env values")
        for line in shell_env_override_warning_lines(names):
            print(f"    {line}")

    return run_up(
        pull=args.pull,
        plain_output=args.plain_output,
        exclude_release_manager=args.exclude_release_manager,
        exclude_proxy=args.exclude_proxy,
        services=args.services,
    )


def handle_logs(args: argparse.Namespace) -> int:
    return run_logs(args.service, lines=args.lines, follow=args.follow)


@dataclass(frozen=True)
class InstallStep:
    label: str
    running_label: str
    action: Callable[[], int]
    show_output_on_success: bool = False
    phases: tuple[StepPhase, ...] = ()


@dataclass(frozen=True)
class InstallStepResult:
    index: int
    total: int
    label: str
    execution: StepExecution
    started_at: datetime
    finished_at: datetime


class InstallLog:
    def __init__(self, path: Path, secrets: list[str] | None = None) -> None:
        self.path = path
        self._secrets = [secret for secret in (secrets or []) if secret]

    def add_secret(self, secret: str | None) -> None:
        if secret and secret not in self._secrets:
            self._secrets.append(secret)

    def write_header(self, active_target: object, public_url: str) -> None:
        now = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            "Aurea installation log\n"
            f"Started at: {_format_datetime(now)}\n"
            f"Repository: {REPO_ROOT}\n"
            f"Target: {target_display_path(active_target)}\n"
            f"Bundle: {active_target.bundle}\n"
            f"Base URL: {public_url}\n"
            "Command: aurea install\n"
            "\n",
            encoding="utf-8",
        )

    def append_step(self, result: InstallStepResult) -> None:
        execution = result.execution
        stdout = self._redact(execution.stdout)
        stderr = self._redact(execution.stderr)
        error = self._redact(execution.error_message)
        stdout_section = _format_log_stream(stdout)
        stderr_section = _format_log_stream(stderr)
        entry = (
            f"[{result.index}/{result.total}] {result.label}\n"
            f"Started: {_format_datetime(result.started_at)}\n"
            f"Finished: {_format_datetime(result.finished_at)}\n"
            f"Status: {execution.status}\n"
            f"Exit code: {execution.exit_code}\n"
            f"Duration: {execution.duration_seconds:.2f}s\n"
            "\n"
            "stdout:\n"
            f"{stdout_section}"
            "\n"
            "stderr:\n"
            f"{stderr_section}"
        )
        if error:
            entry += "\nerror:\n" + error + ("" if error.endswith("\n") else "\n")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(entry + "\n")

    def _redact(self, text: str) -> str:
        return redact(text, self._secrets)


def run_install(
    verbose: bool = False,
    initial_admin_credentials_path: Path | None = None,
    initial_admin_password: str | None = None,
    keycloak_transport: str = "auto",
) -> int:
    console = CliConsole()
    active_target = read_active_target(REPO_ROOT)
    if active_target is None:
        print_no_active_installation_target()
        return 1

    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        console.print_error("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    keycloak_http_client = None
    if os.environ.get(KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR) == "1":
        try:
            if not keycloak_bootstrap_uses_local_transport(env_values, keycloak_transport):
                keycloak_http_client = keycloak_bootstrap_http_client(env_values)
        except KeycloakBootstrapError as exc:
            console.print_error(str(exc))
            return 1
    if "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
        try:
            if ensure_engine_runtime_env_values(env_path, env_values):
                env_values = parse_env_file(env_path)
            if shared_features_target(REPO_ROOT):
                ensure_project_migration_env_values(env_path, env_values)
        except (PostgresConfigError, BootstrapError) as exc:
            console.print_error(str(exc))
            return 1
    public_url = env_values.get("AUREA_PUBLIC_URL") or "http://localhost:8780"
    header_lines = [
        f"Target: {target_display_path(active_target)}",
        f"Bundle: {active_target.bundle}",
        f"Base URL: {public_url}",
    ]
    install_log = _create_install_log(active_target, public_url, env_values)

    try:
        if "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
            ensure_engine_runtime_env_values(env_path, env_values)
        env_values = parse_env_file(env_path)
        install_log.add_secret(env_values.get("ENGINE_RUNTIME_DATABASE_PASSWORD"))
    except (BootstrapError, PostgresConfigError) as exc:
        _print_install_setup_failure(console, str(exc), install_log.path)
        return 1

    ensure_docker_gid_in_env(env_path)
    env_values = parse_env_file(env_path)
    if not env_values.get("DOCKER_GID"):
        console.print_warning(
            "DOCKER_GID is not configured",
            ["aurea-release-manager will start, but Docker-based update operations may not work."],
        )
        print()

    if verbose:
        print("Installing Aurea using target:")
        print(f"  kind: {active_target.kind}")
        print(f"  name: {active_target.name}")
        print(f"  bundle: {active_target.bundle}")
        print()

    provided_initial_admin_password = resolve_initial_admin_password(initial_admin_password)
    if provided_initial_admin_password is not None and provided_initial_admin_password == "":
        console.print_error("Initial Aurea admin password cannot be empty.")
        return 1

    seed_result: SeedResult | None = None
    try:
        postgres_plan = build_postgres_plan(env_values, services=INSTALL_POSTGRES_SERVICES, repo_root=REPO_ROOT)
    except PostgresConfigError as exc:
        _print_install_setup_failure(console, str(exc), install_log.path)
        return 1

    def seed_keycloak() -> int:
        nonlocal seed_result
        options = {"http_client": keycloak_http_client} if keycloak_http_client is not None else {}
        if keycloak_transport != "auto":
            options["transport"] = keycloak_transport
        if provided_initial_admin_password is None:
            exit_code, result = run_keycloak_seed_result(**options)
        else:
            exit_code, result = run_keycloak_seed_result(initial_admin_password=provided_initial_admin_password, **options)
        seed_result = result
        return exit_code

    def start_managed_postgres() -> int:
        return run_up(pull=True, services=["aurea-postgresql"], verbose=verbose)

    def prepare_or_validate_postgres() -> int:
        exit_code = run_pull(services=["postgresql_client"], verbose=verbose)
        if exit_code != 0:
            return exit_code
        marker = REPO_ROOT / ".aurea" / "installation-started"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        if postgres_plan.admin_connection is not None:
            return run_db_bootstrap()

        print("PostgreSQL service connections are configured; no maintenance connection is available, so administrative preparation is skipped.")
        return validate_existing_postgres_connections(REPO_ROOT, postgres_plan)

    def configure_fdw_for_install() -> int:
        if postgres_plan.admin_connection is not None:
            return run_db_configure_fdw()

        print("PostgreSQL maintenance credentials are not configured; validating manually prepared Keycloak FDW.")
        return validate_keycloak_fdw(REPO_ROOT, postgres_plan)

    preflight_failed = False

    def prepare_installation() -> int:
        nonlocal preflight_failed
        exit_code = refresh_active_target(verbose=verbose)
        if exit_code != 0:
            return exit_code
        exit_code = run_install_preflight(REPO_ROOT)
        preflight_failed = exit_code != 0
        return exit_code

    steps = _build_install_steps(
        verbose,
        seed_keycloak,
        start_managed_postgres,
        prepare_or_validate_postgres,
        configure_fdw_for_install,
        prepare_installation,
        include_managed_postgres=postgres_plan.compose_managed,
        keycloak_http_client=keycloak_http_client,
        **({"keycloak_transport": keycloak_transport} if keycloak_transport != "auto" else {}),
    )
    total = len(steps)

    failed_result: InstallStepResult | None = None
    with console.install_progress("Aurea Install", header_lines, total, live=not verbose) as progress:
        for index, step in enumerate(steps, start=1):
            result = _run_install_step(index, total, step, verbose, progress)
            if seed_result is not None:
                install_log.add_secret(seed_result.password)
            install_log.add_secret(provided_initial_admin_password)
            install_log.append_step(result)
            if result.execution.exit_code != 0:
                failed_result = result
                break

    if failed_result is not None:
        print()
        _print_install_failure(console, failed_result, install_log.path, preflight_failed)
        return failed_result.execution.exit_code

    print()
    console.print_success_block("Aurea has been installed successfully.")
    print()
    print("Application URL:")
    print(f"  {public_url}")
    print()
    print("Initial Aurea login:")
    if initial_admin_credentials_path is not None:
        write_initial_admin_credentials(initial_admin_credentials_path, seed_result, public_url)

    if seed_result is not None:
        print(f"  username: {seed_result.username}")
        if seed_result.password_changed and seed_result.password_source == "provided":
            print("  password: provided via option/env")
        elif seed_result.password_changed and seed_result.password:
            print(f"  password: {seed_result.password}")
            print("  Change this password after first login.")
        else:
            print("  password: existing user password was not changed")
    else:
        print("  username: admin")
        print("  password: existing user password was not changed")
    return 0


def resolve_initial_admin_password(cli_password: str | None) -> str | None:
    if cli_password is not None:
        return cli_password
    return os.environ.get("AUREA_INITIAL_ADMIN_PASSWORD")


def write_initial_admin_credentials(path: Path, seed_result: SeedResult | None, public_url: str) -> None:
    username = seed_result.username if seed_result is not None else "admin"
    password_source = seed_result.password_source if seed_result is not None else "existing"
    password_changed = bool(seed_result and seed_result.password_changed)
    should_write_password = bool(seed_result and seed_result.password_changed and seed_result.password and password_source != "provided")
    payload = {
        "username": username,
        "password": seed_result.password if should_write_password and seed_result is not None else None,
        "password_changed": password_changed,
        "password_source": password_source,
        "public_url": public_url,
        "generated_at": datetime.now().astimezone().isoformat(),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.chmod(path, 0o600)

def _build_install_steps(
    verbose: bool,
    seed_keycloak: Callable[[], int],
    start_managed_postgres: Callable[[], int],
    prepare_or_validate_postgres: Callable[[], int],
    configure_fdw_for_install: Callable[[], int],
    prepare_installation: Callable[[], int],
    include_managed_postgres: bool,
    keycloak_http_client=None,
    keycloak_transport: str = "auto",
) -> list[InstallStep]:
    return [
        InstallStep(
            "Prepare installation",
            "Checking target, environment and local requirements...",
            prepare_installation,
        ),
        InstallStep(
            "Prepare PostgreSQL",
            "Preparing or validating database foundations...",
            lambda: prepare_postgresql(start_managed_postgres, prepare_or_validate_postgres, include_managed_postgres),
            phases=(
                StepPhase(4, "PostgreSQL is stretching its indexes..."),
                StepPhase(12, "Still warming up the database kettle..."),
            ) if include_managed_postgres else (),
        ),
        InstallStep(
            "Configure Keycloak",
            "Starting identity services and creating initial Aurea access...",
            lambda: configure_keycloak(verbose, seed_keycloak, keycloak_http_client,
                                       **({"transport": keycloak_transport} if keycloak_transport != "auto" else {})),
            phases=(
                StepPhase(5, "Keycloak is putting on its crown..."),
                StepPhase(15, "Proxy and identity services are still finding their seats..."),
            ),
        ),
        InstallStep("Connect Keycloak data", "Configuring or validating the identity data bridge...", configure_fdw_for_install),
        InstallStep(
            "Start Aurea services",
            "Starting Aurea application services...",
            lambda: run_install_services(verbose=verbose),
            phases=(
                StepPhase(10, "Containers are taking their places on stage..."),
                StepPhase(30, "Docker is still doing Docker things..."),
                StepPhase(60, "First startup can take a while. Coffee remains a valid strategy."),
                StepPhase(120, "Waiting for application services to start..."),
            ),
        ),
        InstallStep(
            "Initialize application databases",
            "Waiting for migrations and initializing application database access...",
            initialize_application_databases,
        ),
        InstallStep(
            "Finalize installation",
            "Starting remaining services, applying final configuration and checking readiness...",
            lambda: complete_installation(verbose),
        ),
    ]


def run_install_subtasks(actions: list[Callable[[], int]]) -> int:
    for action in actions:
        exit_code = action()
        if exit_code != 0:
            return exit_code
    return 0


def initialize_application_databases() -> int:
    actions = [lambda: run_installation_migrations_barrier(REPO_ROOT)]
    if shared_features_target(REPO_ROOT):
        actions.append(lambda: run_features_access_bootstrap(REPO_ROOT))
    return run_install_subtasks(actions)


def complete_installation(verbose: bool) -> int:
    actions = []
    if shared_features_target(REPO_ROOT):
        actions.append(lambda: run_install_services(verbose=verbose, features_only=True))
    actions.extend([
        finalize_installation,
        lambda: run_up(wait=True, wait_timeout=INSTALL_READY_TIMEOUT_SECONDS, verbose=verbose),
    ])
    return run_install_subtasks(actions)


def prepare_postgresql(
    start_managed_postgres: Callable[[], int],
    prepare_or_validate_postgres: Callable[[], int],
    include_managed_postgres: bool,
) -> int:
    actions = []
    if include_managed_postgres:
        actions.append(start_managed_postgres)
    actions.append(prepare_or_validate_postgres)
    return run_install_subtasks(actions)


def configure_keycloak(verbose: bool, seed_keycloak: Callable[[], int], http_client=None, transport: str = "auto") -> int:
    options = {"http_client": http_client} if http_client is not None else {}
    if transport != "auto":
        options["transport"] = transport
    return run_install_subtasks([
        lambda: run_up(
            pull=True,
            services=["aurea-keycloak", "aurea-proxy"],
            wait=True,
            verbose=verbose,
        ),
        run_keycloak_bootstrap if not options else lambda: run_keycloak_bootstrap(**options),
        seed_keycloak,
    ])


def finalize_installation() -> int:
    return run_install_subtasks([
        lambda: run_engine_message_queue_config_bootstrap(only_if_factory_default=True),
        run_engine_function_access_bootstrap,
        lambda: run_dashboards_features_application_bootstrap(REPO_ROOT),
        run_dashboards_tasks_application_bootstrap,
        lambda: configure_release_manager_filesystem_access(REPO_ROOT),
        lambda: configure_release_manager_credentials(REPO_ROOT),
    ])

def _run_install_step(index: int, total: int, step: InstallStep, verbose: bool, progress: InstallProgress) -> InstallStepResult:
    started_at = _now()
    execution = _execute_install_step(index, total, step, verbose, progress)
    finished_at = _now()

    if execution.exit_code == 0:
        if step.show_output_on_success:
            _print_raw_output(execution.stdout, execution.stderr, excluded_lines=execution.warnings)
    return InstallStepResult(index=index, total=total, label=step.label, execution=execution, started_at=started_at, finished_at=finished_at)


def _execute_install_step(index: int, total: int, step: InstallStep, verbose: bool, progress: InstallProgress) -> StepExecution:
    reporter = progress.step_started(index, total, step.label, step.running_label, phases=step.phases)
    started = time.monotonic()
    if verbose:
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            with step_reporting(reporter):
                with contextlib.redirect_stdout(_Tee(sys.stdout, stdout)), contextlib.redirect_stderr(_Tee(sys.stderr, stderr)):
                    exit_code, duration = timed(step.action)
            captured_stdout = redact_sensitive_output(stdout.getvalue())
            captured_stderr = redact_sensitive_output(stderr.getvalue())
            execution = StepExecution(
                exit_code=exit_code,
                stdout=captured_stdout,
                stderr=captured_stderr,
                duration_seconds=duration,
                warnings=extract_warning_lines(captured_stdout, captured_stderr),
            )
        except Exception as exc:
            captured_stdout = redact_sensitive_output(stdout.getvalue())
            captured_stderr = redact_sensitive_output(stderr.getvalue())
            execution = StepExecution(
                exit_code=1,
                stdout=captured_stdout,
                stderr=captured_stderr,
                duration_seconds=time.monotonic() - started,
                warnings=extract_warning_lines(captured_stdout, captured_stderr),
                error_message=str(exc),
            )
        progress.step_finished(execution)
        return execution

    stdout = io.StringIO()
    stderr = io.StringIO()

    def action() -> int:
        with step_reporting(reporter):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                return step.action()

    error_message = ""
    try:
        if progress.is_live:
            exit_code, duration = _run_action_with_live_progress(action, progress)
        else:
            exit_code, duration = timed(action)
    except Exception as exc:
        exit_code = 1
        duration = time.monotonic() - started
        error_message = str(exc)
    captured_stdout = redact_sensitive_output(stdout.getvalue())
    captured_stderr = redact_sensitive_output(stderr.getvalue())
    execution = StepExecution(
        exit_code=exit_code,
        stdout=captured_stdout,
        stderr=captured_stderr,
        duration_seconds=duration,
        warnings=extract_warning_lines(captured_stdout, captured_stderr),
        error_message=error_message,
    )
    progress.step_finished(execution)
    return execution


def _run_action_with_live_progress(action: Callable[[], int], progress: InstallProgress) -> tuple[int, float]:
    result: dict[str, object] = {}
    started = time.monotonic()

    def target() -> None:
        try:
            result["exit_code"] = action()
        except BaseException as exc:  # pragma: no cover - defensive path
            result["exception"] = exc

    worker = threading.Thread(target=target, name="aurea-install-step", daemon=True)
    worker.start()
    while worker.is_alive():
        # InstallProgress owns a lightweight ticker for live spinners. Avoid a
        # second concurrent refresh loop here; double-rendering Rich Live boards
        # makes some terminals flicker noticeably.
        worker.join(0.5)
    progress.refresh(force=True)

    if "exception" in result:
        raise result["exception"]  # type: ignore[misc]
    return int(result.get("exit_code", 1)), time.monotonic() - started


class _Tee:
    def __init__(self, *streams: object) -> None:
        self._streams = streams

    def write(self, text: str) -> int:
        for stream in self._streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self._streams:
            stream.flush()


def _print_install_failure(console: CliConsole, result: InstallStepResult, log_path: Path, preflight_failed: bool) -> None:
    print(f"{console.status_text('FAIL')} Aurea installation failed.")
    print()
    print("Failed step:")
    print(f"  [{result.index}/{result.total}] {result.label}")
    output = result.execution.error_message or result.execution.stderr or result.execution.stdout
    details = [line.strip() for line in output.splitlines() if line.strip()]
    console.print_error("Cause:", details[-12:] if result.execution.error_message or "Docker failure:" in output else details[-1:] or [f"Command exited with code {result.execution.exit_code}."])
    print("The failed step did not complete; later installation steps were not executed.")
    print("Recommended action: correct the cause above, run aurea doctor, then retry aurea install.")
    print()
    print("Details were saved to:")
    print(f"  {log_path}")
    print()
    print("Useful commands:")
    print(f"  tail -n 120 {log_path}")
    if preflight_failed:
        print()
        print("Preflight checks failed.")
        print("Run:")
        print("  aurea doctor")


def _print_install_setup_failure(console: CliConsole, message: str, log_path: Path | None = None) -> None:
    console.print_error("Aurea installation failed.", [message])
    if log_path is None:
        return
    print()
    print("Details were saved to:")
    print(f"  {log_path}")


def _create_install_log(active_target: object, public_url: str, env_values: dict[str, str]) -> InstallLog:
    logs_dir = REPO_ROOT / ".aurea" / "logs"
    log_path = logs_dir / f"install-{_now().strftime('%Y%m%d-%H%M%S-%f')}.log"
    install_log = InstallLog(log_path, secrets=_secret_values(env_values))
    install_log.write_header(active_target, public_url)
    return install_log


def _secret_values(env_values: dict[str, str]) -> list[str]:
    return secret_values(env_values)


def _now() -> datetime:
    return datetime.now().astimezone()


def _format_log_stream(text: str) -> str:
    if not text:
        return "(empty)\n"
    return text if text.endswith("\n") else text + "\n"


def _format_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _print_raw_output(stdout: str, stderr: str, excluded_lines: list[str] | None = None) -> None:
    excluded = set(excluded_lines or [])
    stdout = _remove_excluded_lines(stdout, excluded)
    stderr = _remove_excluded_lines(stderr, excluded)
    if stdout:
        print(stdout, end="" if stdout.endswith("\n") else "\n")
    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n", file=sys.stderr)


def _remove_excluded_lines(text: str, excluded: set[str]) -> str:
    if not text or not excluded:
        return text
    kept = [line for line in text.splitlines(keepends=True) if line.strip() not in excluded]
    return "".join(kept)


def run_install_preflight(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    compose_path = repo_root / "compose.yaml"
    if not env_path.exists():
        return 1
    if read_active_target(repo_root) is None:
        return 1
    validation = validate_env_files(env_path, compose_path)
    if not validation.ok:
        if validation.missing:
            print("Required environment variables are missing: " + ", ".join(validation.missing))
            missing_keys = [name for name in validation.missing if name in ENCRYPTION_KEYS]
            for name in missing_keys:
                print(encryption_key_init_hint(name))
            other_missing = [name for name in validation.missing if name not in ENCRYPTION_KEYS]
            repairable_services = ("admin", "dashboards", "engine", "features", "keycloak", "modeler")
            missing_services = [service for service in repairable_services if any(name.startswith(f"{service.upper()}_") for name in other_missing)]
            if missing_services:
                print("Add only missing service values without replacing .env:")
                for service in missing_services:
                    print(f"  aurea env repair {service}")
            elif other_missing:
                print("Add the missing values with aurea env set <NAME> <VALUE>.")
            print("Then verify and retry:")
            print("  aurea env validate")
            print("  aurea install")
        else:
            print("Environment validation failed. Run:")
            print("  aurea doctor")
        return 1
    for result in [
        check_executable("docker", "Docker CLI"),
        check_docker_compose(),
        check_docker_daemon(),
    ]:
        if result.failed:
            print(result.title)
            for detail in result.details:
                print(detail)
            return 1
    port_issues = [result for result in _check_ports(compose_path, env_path) if result.status == "WARN"]
    if port_issues:
        print("Host port pre-flight failed:")
        for result in port_issues:
            print(f"  - {result.title}")
            for detail in result.details:
                print(f"    {detail}")
        print("Free the conflicting port or change the active Compose configuration.")
        return 1
    from .docker_images import DockerImageError, check_required_images
    try:
        check_required_images(repo_root, refresh=True)
    except DockerImageError as exc:
        print(str(exc))
        return 1
    return 0

def validate_env_against_compose(env_path: Path, compose_path: Path) -> int:
    result = validate_env_files(env_path, compose_path)
    missing = set(result.missing)

    print("Required variables:")
    if result.required:
        for name in result.required:
            if name in missing:
                print(f"  [FAIL] {name} is missing or empty")
            else:
                print(f"  [OK] {name}")
    else:
        print("  none")

    print()
    print("Optional variables with defaults:")
    if result.optional:
        for name in result.optional:
            print(f"  [OK] {name} is set or uses default")
    else:
        print("  none")

    obsolete_results = _check_obsolete_env_variables(env_path, compose_path, REPO_ROOT)
    if obsolete_results:
        print()
        print("Obsolete .env variables:")
        for check in obsolete_results:
            status = "WARN" if check.status == "WARN" else "OK"
            print(f"  [{status}] {check.title}")
            for detail in check.details:
                print(f"    {detail}")

    if missing:
        print()
        print(f"Missing required variables: {', '.join(sorted(missing))}")

    if result.validation_errors:
        print()
        print("Invalid variables:")
        for issue in result.validation_errors:
            print(f"  [FAIL] {issue.message}")
            if issue.hint:
                for line in issue.hint.splitlines():
                    print(f"    {line}")

    if result.validation_errors:
        return 1

    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
