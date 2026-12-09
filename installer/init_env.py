from __future__ import annotations

import os
import re
import unicodedata
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .bool_env import parse_env_bool, render_env_bool
from .env_file import parse_env_file, write_private_env_file
from .engine_credentials import ENGINE_GRANTS_OPTIONAL_ENV
from .env_validate import validate_env_files
from .docker_gid import DOCKER_GID, detect_docker_gid
from .process import REPO_ROOT
from .postgres_config import DATABASE_SERVICES, PostgresConfigError, RLS_DATABASE_SERVICES, parse_jdbc_postgres_url
from .secrets import ENCRYPTION_KEYS, ENCRYPTION_KEY_RECOVERY_HINT, EncryptionKeyError, encryption_key_value, generate_aes256_key_base64, generate_secret
from .targets import activate_dev_target, activate_latest_target, has_active_target, read_active_target, refresh_active_target, target_display_path


CLIENT_SECRET_VARS = [
    "ADMIN_CLIENT_SECRET",
    "DASHBOARDS_CLIENT_SECRET",
    "ENGINE_CLIENT_SECRET",
    "FEATURES_CLIENT_SECRET",
    "MODELER_CLIENT_SECRET",
    "TASKS_CLIENT_SECRET",
]
DATABASE_PASSWORD_VARS = [f"{service.upper()}_DATABASE_PASSWORD" for service in DATABASE_SERVICES]
LIQUIBASE_PASSWORD_VARS = [f"{service.upper()}_LIQUIBASE_PASSWORD" for service in RLS_DATABASE_SERVICES]
GENERATED_SECRET_VARS = [
    "AUREA_POSTGRESQL_ADMIN_PASSWORD",
    "AUREA_POSTGRES_MAINTENANCE_PASSWORD",
    "KEYCLOAK_ADMIN_USERNAME",
    "KEYCLOAK_ADMIN_PASSWORD",
    *DATABASE_PASSWORD_VARS,
    "ENGINE_RUNTIME_DATABASE_PASSWORD",
    "ENGINE_PROJECT_MIGRATION_PASSWORD",
    *LIQUIBASE_PASSWORD_VARS,
    *CLIENT_SECRET_VARS,
    "DASHBOARDS_PRESIGNED_SECRET",
    "AUREA_RABBITMQ_PASSWORD",
]

POSTGRES_MODE_MANAGED = "managed"
POSTGRES_MODE_EXTERNAL = "external"
POSTGRES_MODE_PREPARED = "prepared"
NAMING_STANDARD = "standard"
NAMING_SCOPED = "scoped"
NAMING_CUSTOM = "custom"
MANAGED_POSTGRES_HOST_DEFAULT = "aurea-postgresql"
EXTERNAL_POSTGRES_HOST_DEFAULT = "host.docker.internal"
AUREA_PROXY_HTTP_PORT_DEFAULT = "8780"
STANDARD_INIT_ACTION_INSTALL = "install"
STANDARD_INIT_ACTION_ADVANCED = "advanced"
STANDARD_INIT_ACTION_CANCEL = "cancel"
PORT_ACTION_USE_SUGGESTED = "use_suggested"
PORT_ACTION_MANUAL = "manual"
PORT_ACTION_CANCEL = "cancel"
PROJECT_IDENTIFIER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ENVIRONMENT_CHOICES = [("dev", "dev"), ("test", "test"), ("prod", "prod")]

POSTGRES_MODE_CHOICES = [
    ("Compose-managed PostgreSQL", POSTGRES_MODE_MANAGED),
    ("External PostgreSQL managed by Aurea", POSTGRES_MODE_EXTERNAL),
    ("Prepared PostgreSQL / databases and roles already exist", POSTGRES_MODE_PREPARED),
]

POSTGRES_NAMING_CHOICES = [
    ("Standard: database = username = service name", NAMING_STANDARD),
    ("Scoped: database = username = prefix + service name + suffix", NAMING_SCOPED),
    ("Custom", NAMING_CUSTOM),
]


@dataclass(frozen=True)
class InitConfig:
    project_name: str = "aurea"
    pwa_name: str = "Aurea"
    environment: str = "prod"
    aurea_proxy_http_port: str = AUREA_PROXY_HTTP_PORT_DEFAULT
    aurea_public_url: str | None = "http://aurea:8780"
    keycloak_server_path: str | None = "http://aurea:8780/auth"
    keycloak_realm: str = "aurea"
    postgres_mode: str = POSTGRES_MODE_MANAGED
    enable_bpmn: bool = True
    postgres_host: str = "aurea-postgresql"
    postgres_port: str = "5432"
    database_prefix: str = ""
    database_suffix: str = ""
    naming_strategy: str = NAMING_STANDARD
    database_names: dict[str, str] | None = None
    database_usernames: dict[str, str] | None = None
    database_urls: dict[str, str] | None = None
    database_passwords: dict[str, str] | None = None
    postgres_maintenance_url: str = ""
    postgres_maintenance_username: str = ""
    postgres_maintenance_password: str = ""
    explicit_secret_vars: tuple[str, ...] = ()
    engine_runtime_username: str = ""
    engine_runtime_password: str = ""


@dataclass(frozen=True)
class InitResult:
    ok: bool
    changed: bool
    env_path: Path
    backup_path: Path | None = None
    message: str = ""
    preserved_secrets: bool = False


class MissingQuestionaryError(Exception):
    pass


class QuestionaryPrompts:
    def __init__(self) -> None:
        try:
            import questionary
        except ImportError as exc:
            raise MissingQuestionaryError from exc
        self._questionary = questionary

    def text(self, label: str, default: str = "", instruction: str | None = None) -> str:
        kwargs = {"default": default}
        if instruction:
            kwargs["instruction"] = instruction
        try:
            prompt = self._questionary.text(label, **kwargs)
        except TypeError:
            prompt = self._questionary.text(label, default=default)
        return _require_prompt_answer(prompt.ask())

    def password(self, label: str) -> str:
        if hasattr(self._questionary, "password"):
            return _require_prompt_answer(self._questionary.password(label).ask())
        return self.text(label, default="")

    def confirm(self, label: str, default: bool = False) -> bool:
        return bool(_require_prompt_answer(self._questionary.confirm(label, default=default).ask()))

    def select(self, label: str, choices: list[tuple[str, str]], default: str) -> str:
        questionary_choices = [self._questionary.Choice(title=title, value=value) for title, value in choices]
        return _require_prompt_answer(self._questionary.select(label, choices=questionary_choices, default=default).ask())


def run_init(force: bool = False, prompts=None, repo_root: Path = REPO_ROOT) -> int:
    if prompts is None:
        try:
            prompts = QuestionaryPrompts()
        except MissingQuestionaryError:
            _print_missing_questionary_error()
            return 1

    compose_path = repo_root / "compose.yaml"
    env_path = repo_root / ".env"
    existing_values = parse_env_file(env_path) if env_path.exists() else {}

    replace_existing = force
    if env_path.exists() and not force:
        replace_existing = prompts.confirm(".env already exists. Create backup and replace it?", default=False)
        if not replace_existing:
            print(".env already exists; no changes made.")
            _print_init_next_steps(include_env_validate=True)
            return 0
    preserve_existing_secrets = True
    if env_path.exists() and replace_existing:
        preserve_existing_secrets = prompts.confirm("Preserve existing generated secrets and passwords?", default=True)

    config = prepare_init_config(prompts, existing_values=existing_values, repo_root=repo_root)
    if config is None:
        return 1
    try:
        result = write_env_file(env_path, config, force=replace_existing, preserve_existing_secrets=preserve_existing_secrets)
    except PermissionError:
        _print_bootstrap_write_error(repo_root)
        return 1
    except OSError as exc:
        if exc.errno in {13, 1}:
            _print_bootstrap_write_error(repo_root)
            return 1
        raise
    if not result.ok:
        print(result.message)
        _print_init_next_steps(include_env_validate=True)
        return 1

    if result.backup_path is not None:
        print(f"Existing .env backed up to {result.backup_path.name}.")
    if result.preserved_secrets:
        print("Existing secrets preserved from previous .env.")
        print("Missing ordinary secrets were generated if needed.")
    if result.backup_path is not None:
        print("Existing encryption keys preserved independently of other secret regeneration.")
        if any(not existing_values.get(name) for name in ENCRYPTION_KEYS):
            print("Missing encryption keys were not generated. Run aurea doctor for first-use or recovery guidance.")

    validation = validate_env_files(env_path, compose_path)
    if not validation.ok:
        print("Environment initialization completed, but validation failed.")
        print(f"Missing required variables: {', '.join(validation.missing)}")
        for issue in validation.validation_errors:
            print(issue.message)
        return 1

    print("Aurea environment initialized successfully.")
    print("Generated .env with local configuration and secrets.")
    _print_init_next_steps()
    return 0


def prepare_init_config(prompts, existing_values: dict[str, str], repo_root: Path) -> InitConfig | None:
    active_target = read_active_target(repo_root)
    standard_config = build_standard_init_config(prompts, existing_values=existing_values)
    target_label = target_display_path(active_target) if active_target is not None else "latest deployable"
    print_standard_config_summary(standard_config, target_label=target_label)
    action = ask_standard_init_action(prompts)
    if action == STANDARD_INIT_ACTION_CANCEL:
        print("Initialization cancelled.")
        return None
    if action == STANDARD_INIT_ACTION_INSTALL:
        if active_target is not None:
            if not _refresh_active_target(repo_root):
                return None
        elif not _activate_latest_target(repo_root):
            return None
        return standard_config
    if not _select_and_activate_target(prompts, repo_root):
        return None
    config = ask_init_config(prompts, existing_values=existing_values)
    target = read_active_target(repo_root)
    print_standard_config_summary(config, target_display_path(target) if target else target_label, final=True)
    if not prompts.confirm("Save this configuration to .env?", default=True):
        print("Initialization cancelled; .env was not changed.")
        return None
    return config


def _activate_latest_target(repo_root: Path) -> bool:
    exit_code = activate_latest_target()
    if exit_code != 0:
        print("Could not activate latest deployable release.")
        print("Check available releases and try again.")
        return False
    if not has_active_target(repo_root) or not (repo_root / "compose.yaml").exists():
        print("Could not activate latest deployable release.")
        print("Check available releases and try again.")
        return False
    return True


def _refresh_active_target(repo_root: Path) -> bool:
    exit_code = refresh_active_target()
    if exit_code != 0:
        print("Could not refresh current installation target.")
        print("Check available channels/releases and try again.")
        return False
    if not has_active_target(repo_root) or not (repo_root / "compose.yaml").exists():
        print("Could not refresh current installation target.")
        print("Check available channels/releases and try again.")
        return False
    return True


def _print_init_next_steps(include_env_validate: bool = False) -> None:
    print()
    print("Next steps:")
    if include_env_validate:
        print("  1. Validate or diagnose the environment:")
        print("     aurea env validate")
        print("     aurea doctor")
        print()
        print("  2. Continue with installation:")
    else:
        print("  1. Check the environment:")
        print("     aurea doctor")
        print()
        print("  2. Install Aurea:")
    print("     aurea install")


def ask_init_config(prompts=None, existing_values: dict[str, str] | None = None) -> InitConfig:
    if prompts is None:
        prompts = QuestionaryPrompts()
    existing_values = existing_values or {}
    defaults = init_config_defaults(existing_values)
    pwa_name = _ask(prompts, "Application name", defaults.pwa_name)
    project_name = application_name_to_project_slug(pwa_name)
    environment = prompts.select("Environment", ENVIRONMENT_CHOICES, default=defaults.environment)
    existing_proxy_port = existing_values.get("AUREA_PROXY_HTTP_PORT", "")
    aurea_proxy_http_port = ask_proxy_port(
        prompts,
        defaults.aurea_proxy_http_port or AUREA_PROXY_HTTP_PORT_DEFAULT,
        allow_occupied_default=_parse_port(existing_proxy_port) is not None,
    )
    public_url_default = defaults.aurea_public_url if "AUREA_PUBLIC_URL" in existing_values else default_aurea_public_url(aurea_proxy_http_port) or f"http://localhost:{aurea_proxy_http_port}"
    aurea_public_url = _ask_aurea_public_url(prompts, public_url_default)
    keycloak_server_path = keycloak_server_path_from_public_url(aurea_public_url)
    print(f"Keycloak server path will be: {keycloak_server_path}")
    postgres_mode = _ask_postgres_mode(prompts, defaults.postgres_mode)
    postgres_host = MANAGED_POSTGRES_HOST_DEFAULT
    postgres_port = "5432"
    database_prefix = ""
    database_suffix = ""
    naming_strategy = defaults.naming_strategy
    database_names = dict(defaults.database_names or {})
    database_usernames = dict(defaults.database_usernames or {})
    database_urls = dict(defaults.database_urls or {})
    database_passwords: dict[str, str] = {}
    postgres_maintenance_url = ""
    postgres_maintenance_username = ""
    postgres_maintenance_password = ""
    explicit_secret_vars: list[str] = []

    if postgres_mode in {POSTGRES_MODE_MANAGED, POSTGRES_MODE_EXTERNAL}:
        naming_strategy = prompts.select("PostgreSQL naming strategy", POSTGRES_NAMING_CHOICES, default=defaults.naming_strategy)
        if naming_strategy == NAMING_SCOPED:
            database_prefix = _ask(prompts, "Database and username prefix", defaults.database_prefix or f"{_slug(project_name)}_")
            database_suffix = _ask(prompts, "Database and username suffix", defaults.database_suffix or f"_{_slug(environment)}")
        elif naming_strategy == NAMING_CUSTOM:
            database_names, database_usernames = _ask_custom_database_names(prompts, defaults)

    if postgres_mode == POSTGRES_MODE_EXTERNAL:
        postgres_maintenance_url = _ask_jdbc_url(prompts, "PostgreSQL maintenance database URL", _default_maintenance_jdbc_url(defaults))
        parsed_maintenance = parse_jdbc_postgres_url(postgres_maintenance_url)
        postgres_host = parsed_maintenance.host
        postgres_port = parsed_maintenance.port
        postgres_maintenance_username = _ask(prompts, "PostgreSQL maintenance username", defaults.postgres_maintenance_username or "postgres")
        postgres_maintenance_password, explicit = _ask_secret(prompts, "PostgreSQL maintenance password", existing_value=defaults.postgres_maintenance_password)
        if explicit:
            explicit_secret_vars.append("AUREA_POSTGRES_MAINTENANCE_PASSWORD")

    if postgres_mode == POSTGRES_MODE_PREPARED:
        keep_existing = bool(database_urls) and prompts.confirm("Keep existing PostgreSQL service connections?", default=True)
        if keep_existing:
            database_passwords = dict(defaults.database_passwords or {})
            explicit_secret_vars.extend(f"{service.upper()}_DATABASE_PASSWORD" for service in database_passwords)
        if not keep_existing:
            database_urls, database_names, database_usernames, database_passwords = _ask_prepared_database_connections(prompts, defaults)
            explicit_secret_vars.extend(f"{service.upper()}_DATABASE_PASSWORD" for service in database_passwords)
        if prompts.confirm("Provide PostgreSQL maintenance credentials for validation and FDW management?", default=bool(defaults.postgres_maintenance_url)):
            postgres_maintenance_url = _ask_jdbc_url(prompts, "PostgreSQL maintenance database URL", _default_maintenance_jdbc_url(defaults))
            postgres_maintenance_username = _ask(prompts, "PostgreSQL maintenance username", defaults.postgres_maintenance_username or "postgres")
            postgres_maintenance_password, explicit = _ask_secret(prompts, "PostgreSQL maintenance password", existing_value=defaults.postgres_maintenance_password)
            if explicit:
                explicit_secret_vars.append("AUREA_POSTGRES_MAINTENANCE_PASSWORD")
    enable_bpmn = prompts.confirm("Enable BPMN services?", default=defaults.enable_bpmn)
    return InitConfig(
        project_name=project_name,
        pwa_name=pwa_name,
        environment=environment,
        aurea_proxy_http_port=aurea_proxy_http_port,
        aurea_public_url=aurea_public_url,
        keycloak_server_path=keycloak_server_path,
        keycloak_realm="aurea",
        postgres_mode=postgres_mode,
        enable_bpmn=enable_bpmn,
        postgres_host=postgres_host,
        postgres_port=postgres_port,
        database_prefix=database_prefix,
        database_suffix=database_suffix,
        naming_strategy=naming_strategy,
        database_names=database_names,
        database_usernames=database_usernames,
        database_urls=database_urls,
        database_passwords=database_passwords,
        postgres_maintenance_url=postgres_maintenance_url,
        postgres_maintenance_username=postgres_maintenance_username,
        postgres_maintenance_password=postgres_maintenance_password,
        engine_runtime_username=defaults.engine_runtime_username,
        engine_runtime_password=defaults.engine_runtime_password,
        explicit_secret_vars=tuple(explicit_secret_vars),
    )


def build_standard_init_config(prompts=None, existing_values: dict[str, str] | None = None, prompt_for_port: bool = True) -> InitConfig:
    defaults = init_config_defaults(existing_values or {})
    existing_values = existing_values or {}
    existing_port = existing_values.get("AUREA_PROXY_HTTP_PORT", "")
    if _parse_port(existing_port) is not None:
        port = existing_port
    else:
        port = choose_standard_proxy_port(prompts or QuestionaryPrompts(), AUREA_PROXY_HTTP_PORT_DEFAULT, prompt=prompt_for_port)
    public_url = existing_values.get("AUREA_PUBLIC_URL") or default_aurea_public_url(port) or f"http://localhost:{port}"
    return InitConfig(
        project_name=defaults.project_name,
        pwa_name=defaults.pwa_name,
        environment="prod",
        aurea_proxy_http_port=port,
        aurea_public_url=public_url,
        keycloak_server_path=keycloak_server_path_from_public_url(public_url),
        keycloak_realm="aurea",
        postgres_mode=POSTGRES_MODE_MANAGED,
        enable_bpmn=True,
        postgres_host=MANAGED_POSTGRES_HOST_DEFAULT,
        postgres_port="5432",
        database_prefix="",
        database_suffix="",
        naming_strategy=NAMING_STANDARD,
        database_names={service: service for service in DATABASE_SERVICES},
        database_usernames={service: service for service in DATABASE_SERVICES},
        database_urls={},
        database_passwords={},
        postgres_maintenance_url="",
        postgres_maintenance_username="",
        postgres_maintenance_password="",
        engine_runtime_username=defaults.engine_runtime_username,
        engine_runtime_password=defaults.engine_runtime_password,
    )


def choose_standard_proxy_port(prompts, default_port: str = AUREA_PROXY_HTTP_PORT_DEFAULT, prompt: bool = True) -> str:
    port = _parse_port(default_port) or int(AUREA_PROXY_HTTP_PORT_DEFAULT)
    if is_tcp_port_free(port):
        return str(port)

    suggested = find_next_free_port(port + 1)
    if not prompt:
        return str(suggested)
    action = prompts.select(
        f"Port {port} is already in use. What do you want to do?",
        [
            (f"Use suggested port {suggested}", PORT_ACTION_USE_SUGGESTED),
            ("Choose another port manually", PORT_ACTION_MANUAL),
            ("Cancel", PORT_ACTION_CANCEL),
        ],
        default=PORT_ACTION_USE_SUGGESTED,
    )
    if action == PORT_ACTION_USE_SUGGESTED:
        return str(suggested)
    if action == PORT_ACTION_CANCEL:
        raise KeyboardInterrupt
    return ask_proxy_port(prompts, str(suggested))


def find_next_free_port(start_port: int) -> int:
    for port in range(start_port, 65536):
        if is_tcp_port_free(port):
            return port
    raise RuntimeError("No free TCP port found in range 1-65535.")


def is_tcp_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", port))
        except OSError:
            return False
    return True


def _parse_port(value: str) -> int | None:
    try:
        port = int(str(value).strip())
    except ValueError:
        return None
    if 1 <= port <= 65535:
        return port
    return None


def print_standard_config_summary(config: InitConfig, target_label: str = "latest deployable", final: bool = False) -> None:
    profiles = "core, bpmn" if config.enable_bpmn else "core"
    print("Final configuration summary" if final else "Configuration summary — proposed standard settings")
    print()
    print(f"  Target:        {target_label}")
    print(f"  Environment:   {config.environment}")
    print(f"  Profiles:      {profiles}")
    print(f"  PostgreSQL:    {config.postgres_mode}")
    print(f"  Database host: {config.postgres_host}:{config.postgres_port}")
    if final:
        print(f"  Database naming: {config.naming_strategy}; prefix={config.database_prefix or '(none)'}; suffix={config.database_suffix or '(none)'}")
        for service, database in (config.database_names or {}).items():
            print(f"    {service}: database={database}; user={(config.database_usernames or {}).get(service, database)}")
    print(f"  Public URL:    {config.aurea_public_url}")
    print()


def ask_standard_init_action(prompts) -> str:
    return prompts.select(
        "What do you want to do?",
        [
            ("Use this configuration", STANDARD_INIT_ACTION_INSTALL),
            ("Open advanced configuration", STANDARD_INIT_ACTION_ADVANCED),
            ("Cancel", STANDARD_INIT_ACTION_CANCEL),
        ],
        default=STANDARD_INIT_ACTION_INSTALL,
    )


def init_config_defaults(existing_values: dict[str, str]) -> InitConfig:
    base = InitConfig()
    postgres_mode = _detect_postgres_mode(existing_values)
    postgres_host, postgres_port = _existing_postgres_host_port(existing_values)
    database_prefix, database_suffix = _detect_shared_database_affixes(existing_values)
    if postgres_mode == POSTGRES_MODE_MANAGED:
        postgres_host = MANAGED_POSTGRES_HOST_DEFAULT
        postgres_port = "5432"
    database_names = {service: _database_name_from_values(existing_values, service) or service for service in DATABASE_SERVICES}
    database_usernames = {service: _database_username_from_values(existing_values, service) or database_names[service] for service in DATABASE_SERVICES}
    database_passwords = {service: existing_values.get(f"{service.upper()}_DATABASE_PASSWORD", "") for service in DATABASE_SERVICES if existing_values.get(f"{service.upper()}_DATABASE_PASSWORD", "")}
    database_urls = _database_urls_from_values(existing_values)
    naming_strategy = _detect_database_naming_strategy(database_names, database_usernames)
    postgres_maintenance_url = existing_values.get("AUREA_POSTGRES_MAINTENANCE_URL", "")
    postgres_maintenance_username = existing_values.get("AUREA_POSTGRES_MAINTENANCE_USERNAME", "postgres") or "postgres"
    postgres_maintenance_password = existing_values.get("AUREA_POSTGRES_MAINTENANCE_PASSWORD", "")
    engine_runtime_username = existing_values.get("ENGINE_RUNTIME_DATABASE_USERNAME", "")
    engine_runtime_password = existing_values.get("ENGINE_RUNTIME_DATABASE_PASSWORD", "")

    public_url = existing_values.get("AUREA_PUBLIC_URL") or default_aurea_public_url()
    proxy_port = existing_values.get("AUREA_PROXY_HTTP_PORT") or AUREA_PROXY_HTTP_PORT_DEFAULT
    if _parse_port(proxy_port) is None:
        proxy_port = AUREA_PROXY_HTTP_PORT_DEFAULT
    keycloak_server_path = keycloak_server_path_from_public_url(public_url) if public_url else None

    return InitConfig(
        project_name=existing_values.get("PROJECT_NAME") or base.project_name,
        pwa_name=existing_values.get("PWA_NAME") or base.pwa_name,
        environment=existing_values.get("ENVIRONMENT") if existing_values.get("ENVIRONMENT") in {"dev", "test", "prod"} else base.environment,
        aurea_proxy_http_port=proxy_port,
        aurea_public_url=public_url,
        keycloak_server_path=keycloak_server_path,
        keycloak_realm="aurea",
        postgres_mode=postgres_mode,
        enable_bpmn=_compose_profiles_contain(existing_values, "bpmn") if "COMPOSE_PROFILES" in existing_values else base.enable_bpmn,
        postgres_host=postgres_host,
        postgres_port=postgres_port,
        database_prefix=database_prefix,
        database_suffix=database_suffix,
        naming_strategy=naming_strategy,
        database_names=database_names,
        database_usernames=database_usernames,
        database_urls=database_urls,
        database_passwords=database_passwords,
        postgres_maintenance_url=postgres_maintenance_url,
        postgres_maintenance_username=postgres_maintenance_username,
        postgres_maintenance_password=postgres_maintenance_password,
        engine_runtime_username=engine_runtime_username,
        engine_runtime_password=engine_runtime_password,
    )


def write_env_file(
    env_path: Path,
    config: InitConfig,
    force: bool = False,
    replace_existing: bool | None = None,
    preserve_existing_secrets: bool = True,
    now_func: Callable[[], datetime] = datetime.now,
) -> InitResult:
    backup_path: Path | None = None
    existing_values: dict[str, str] | None = None

    if not env_path.exists() and ((env_path.parent / ".aurea/installation-started").exists() or any(env_path.parent.glob(".env.*.bak"))):
        return InitResult(ok=False, changed=False, env_path=env_path, message="Installation state exists without .env. Restore configuration from backup.")
    if env_path.exists():
        replace = force or bool(replace_existing)
        if not replace:
            return InitResult(ok=False, changed=False, env_path=env_path, message=".env already exists; no changes made.")

        existing_values = parse_env_file(env_path)
    try:
        env_text, preserved_secrets = render_env_with_existing_secrets(
            config,
            existing_values,
            bootstrap_root=env_path.parent.resolve(),
            preserve_existing_secrets=preserve_existing_secrets,
        )
    except EncryptionKeyError as exc:
        return InitResult(ok=False, changed=False, env_path=env_path, message=str(exc) + "\n.env was not changed.\n" + ENCRYPTION_KEY_RECOVERY_HINT)
    if existing_values is not None:
        backup_path = env_path.with_name(f".env.{now_func().strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(env_path, backup_path)
        _chmod_private(backup_path)
    write_private_env_file(env_path, env_text)
    return InitResult(ok=True, changed=True, env_path=env_path, backup_path=backup_path, preserved_secrets=preserved_secrets)


def render_env(config: InitConfig, bootstrap_root: Path | None = None) -> str:
    env_text, _preserved_secrets = render_env_with_existing_secrets(config, bootstrap_root=bootstrap_root)
    return env_text


def render_env_with_existing_secrets(
    config: InitConfig,
    existing_values: dict[str, str] | None = None,
    bootstrap_root: Path | None = None,
    preserve_existing_secrets: bool = True,
) -> tuple[str, bool]:
    # An existing .env, even an empty one, may belong to a database with encrypted data.
    encryption_keys = {name: generate_aes256_key_base64() for name in ENCRYPTION_KEYS} if existing_values is None else {
        name: encryption_key_value(existing_values, name) for name in ENCRYPTION_KEYS if name in existing_values
    }
    databases = _database_values(config)
    usernames = _database_usernames(config, databases)
    urls = _database_urls(config, databases)
    keycloak_parsed = parse_jdbc_postgres_url(urls["keycloak"])
    compose_profiles = _compose_profiles(config)
    values: dict[str, str] = {
        "PROJECT_NAME": config.project_name,
        "PWA_NAME": config.pwa_name,
        "ENVIRONMENT": config.environment,
        "AUREA_BOOTSTRAP_ROOT": str((bootstrap_root or REPO_ROOT).resolve()),
        "AUREA_PROXY_HTTP_PORT": config.aurea_proxy_http_port,
        "AUREA_PUBLIC_URL": config.aurea_public_url,
        "AUREA_MCP_ENABLED": render_env_bool(parse_env_bool((existing_values or {}).get("AUREA_MCP_ENABLED"), default=True)),
        "KEYCLOAK_SERVER_PATH": config.keycloak_server_path,
        "KEYCLOAK_REALM": config.keycloak_realm,
        "KEYCLOAK_ADMIN_USERNAME": "admin",
        "KEYCLOAK_ADMIN_PASSWORD": generate_secret(),
        "KEYCLOAK_DATABASE_HOST": keycloak_parsed.host,
        "KEYCLOAK_DATABASE_PORT": keycloak_parsed.port,
        "KEYCLOAK_DATABASE_NAME": keycloak_parsed.database,
        "KEYCLOAK_DATABASE_USERNAME": usernames["keycloak"],
        "KEYCLOAK_DATABASE_PASSWORD": config.database_passwords.get("keycloak") if config.database_passwords else generate_secret(),
        "ADMIN_DATABASE_URL": urls["admin"],
        "ADMIN_DATABASE_USERNAME": usernames["admin"],
        "ADMIN_DATABASE_PASSWORD": generate_secret(),
        "ADMIN_LIQUIBASE_USER": f"{usernames['admin']}_liquibase",
        "ADMIN_LIQUIBASE_PASSWORD": generate_secret(),
        "DASHBOARDS_DATABASE_URL": urls["dashboards"],
        "DASHBOARDS_DATABASE_USERNAME": usernames["dashboards"],
        "DASHBOARDS_DATABASE_PASSWORD": generate_secret(),
        "DASHBOARDS_LIQUIBASE_USER": f"{usernames['dashboards']}_liquibase",
        "DASHBOARDS_LIQUIBASE_PASSWORD": generate_secret(),
        "ENGINE_DATABASE_URL": urls["engine"],
        "ENGINE_DATABASE_USERNAME": usernames["engine"],
        "ENGINE_DATABASE_PASSWORD": generate_secret(),
        "ENGINE_RUNTIME_DATABASE_USERNAME": config.engine_runtime_username or f"{usernames['engine']}_runtime",
        "ENGINE_RUNTIME_DATABASE_PASSWORD": config.engine_runtime_password or generate_secret(),
        "ENGINE_PROJECT_MIGRATION_USERNAME": (existing_values or {}).get("ENGINE_PROJECT_MIGRATION_USERNAME") or f"{usernames['engine']}_project_migrations",
        "ENGINE_PROJECT_MIGRATION_PASSWORD": generate_secret(),
        "FEATURES_DATABASE_USERNAME": usernames["features"],
        "FEATURES_DATABASE_PASSWORD": generate_secret(),
        "MODELER_DATABASE_URL": urls["modeler"],
        "MODELER_DATABASE_USERNAME": usernames["modeler"],
        "MODELER_DATABASE_PASSWORD": generate_secret(),
        "MODELER_LIQUIBASE_USER": f"{usernames['modeler']}_liquibase",
        "MODELER_LIQUIBASE_PASSWORD": generate_secret(),
        "ENGINE_CLIENT_ID": (existing_values or {}).get("ENGINE_CLIENT_ID", "aurea-engine"),
        "DASHBOARDS_PRESIGNED_SECRET": generate_secret(),
        **encryption_keys,
        "OTEL_SDK_DISABLED": "false",
        "AUREA_RABBITMQ_USERNAME": "aurea",
        "AUREA_RABBITMQ_PASSWORD": generate_secret(),
        "AUREA_RABBITMQ_VHOST": "aurea",
    }

    if compose_profiles:
        values["COMPOSE_PROFILES"] = compose_profiles
    if config.postgres_mode == POSTGRES_MODE_MANAGED:
        values["AUREA_POSTGRESQL_ADMIN_USERNAME"] = "postgres"
        values["AUREA_POSTGRESQL_ADMIN_PASSWORD"] = generate_secret()
    if config.postgres_maintenance_url:
        values["AUREA_POSTGRES_MAINTENANCE_URL"] = config.postgres_maintenance_url
        values["AUREA_POSTGRES_MAINTENANCE_USERNAME"] = config.postgres_maintenance_username or "postgres"
        values["AUREA_POSTGRES_MAINTENANCE_PASSWORD"] = config.postgres_maintenance_password or generate_secret()
    for service, password in (config.database_passwords or {}).items():
        values[f"{service.upper()}_DATABASE_PASSWORD"] = password
    docker_gid = detect_docker_gid()
    if docker_gid is not None:
        values[DOCKER_GID] = docker_gid
    elif existing_values and existing_values.get(DOCKER_GID):
        values[DOCKER_GID] = existing_values[DOCKER_GID]

    for name in CLIENT_SECRET_VARS:
        values[name] = generate_secret()

    preserved_secrets = False
    if preserve_existing_secrets:
        preserved_secrets = _preserve_existing_secrets(values, existing_values or {}, set(config.explicit_secret_vars))
        preserved_secrets = preserved_secrets or bool(existing_values and any(encryption_keys.values()))
    for name in ENGINE_GRANTS_OPTIONAL_ENV:
        if existing_values and name in existing_values:
            values[name] = existing_values[name]
    report_export_names = ("DASHBOARDS_REPORT_MAX_NUMBER_RECORDS", "DASHBOARDS_REPORT_PAGE_SIZE")
    for name in report_export_names:
        if existing_values and name in existing_values:
            values[name] = existing_values[name]
    # Retain obsolete entries from existing environments without consuming them.
    legacy_features = {name: value for name, value in (existing_values or {}).items()
                       if name in {"FEATURES_DATABASE_URL", "FEATURES_LIQUIBASE_USER", "FEATURES_LIQUIBASE_PASSWORD"}}

    sections = [
        ("Aurea environment", ["PROJECT_NAME", "PWA_NAME", "ENVIRONMENT", "AUREA_BOOTSTRAP_ROOT", "AUREA_PROXY_HTTP_PORT", "AUREA_PUBLIC_URL", "AUREA_MCP_ENABLED"]),
        ("Compose profiles", ["COMPOSE_PROFILES"] if compose_profiles else []),
        (
            "Managed PostgreSQL",
            ["AUREA_POSTGRESQL_ADMIN_USERNAME", "AUREA_POSTGRESQL_ADMIN_PASSWORD"] if config.postgres_mode == POSTGRES_MODE_MANAGED else [],
        ),
        (
            "PostgreSQL maintenance connection",
            ["AUREA_POSTGRES_MAINTENANCE_URL", "AUREA_POSTGRES_MAINTENANCE_USERNAME", "AUREA_POSTGRES_MAINTENANCE_PASSWORD"] if config.postgres_maintenance_url else [],
        ),
        ("Host Docker integration", [DOCKER_GID] if DOCKER_GID in values else []),
        (
            "Keycloak",
            [
                "KEYCLOAK_SERVER_PATH",
                "KEYCLOAK_REALM",
                "KEYCLOAK_ADMIN_USERNAME",
                "KEYCLOAK_ADMIN_PASSWORD",
                "KEYCLOAK_DATABASE_HOST",
                "KEYCLOAK_DATABASE_PORT",
                "KEYCLOAK_DATABASE_NAME",
                "KEYCLOAK_DATABASE_USERNAME",
                "KEYCLOAK_DATABASE_PASSWORD",
            ],
        ),
        (
            "RabbitMQ",
            [
                "AUREA_RABBITMQ_USERNAME",
                "AUREA_RABBITMQ_PASSWORD",
                "AUREA_RABBITMQ_VHOST",
            ],
        ),
        (
            "Databases",
            [
                "ADMIN_DATABASE_URL",
                "ADMIN_DATABASE_USERNAME",
                "ADMIN_DATABASE_PASSWORD",
                "ADMIN_LIQUIBASE_USER",
                "ADMIN_LIQUIBASE_PASSWORD",
                "DASHBOARDS_DATABASE_URL",
                "DASHBOARDS_DATABASE_USERNAME",
                "DASHBOARDS_DATABASE_PASSWORD",
                "DASHBOARDS_LIQUIBASE_USER",
                "DASHBOARDS_LIQUIBASE_PASSWORD",
                "ENGINE_DATABASE_URL",
                "ENGINE_DATABASE_USERNAME",
                "ENGINE_DATABASE_PASSWORD",
                "ENGINE_RUNTIME_DATABASE_USERNAME",
                "ENGINE_RUNTIME_DATABASE_PASSWORD",
                "ENGINE_PROJECT_MIGRATION_USERNAME",
                "ENGINE_PROJECT_MIGRATION_PASSWORD",
                "FEATURES_DATABASE_USERNAME",
                "FEATURES_DATABASE_PASSWORD",
                "MODELER_DATABASE_URL",
                "MODELER_DATABASE_USERNAME",
                "MODELER_DATABASE_PASSWORD",
                "MODELER_LIQUIBASE_USER",
                "MODELER_LIQUIBASE_PASSWORD",
            ],
        ),
        (
            "Client secrets",
            [
                "ADMIN_CLIENT_SECRET",
                "DASHBOARDS_CLIENT_SECRET",
                "DASHBOARDS_PRESIGNED_SECRET",
                "ENGINE_CLIENT_ID",
                "ENGINE_CLIENT_SECRET",
                "FEATURES_CLIENT_SECRET",
                "MODELER_CLIENT_SECRET",
                "TASKS_CLIENT_SECRET",
            ],
        ),
        ("Encryption keys (keep with database backups; never regenerate)", [name for name in ENCRYPTION_KEYS if name in values]),
        ("Engine Credentials grants settings", [name for name in ENGINE_GRANTS_OPTIONAL_ENV if name in values]),
        ("Optional List Feature export", [name for name in report_export_names if name in values]),
        ("Optional observability", ["OTEL_SDK_DISABLED"]),
    ]

    lines: list[str] = []
    if legacy_features:
        values.update(legacy_features)
        sections.append(("Legacy Features values (unused by Compose v5 and shared provisioning)", list(legacy_features)))
    for title, names in sections:
        if not names:
            continue
        if lines:
            lines.append("")
        lines.append(f"# {title}")
        for name in names:
            lines.append(f"{name}={_format_env_value(values[name])}")
    lines.append("")
    return "\n".join(lines), preserved_secrets


def _preserve_existing_secrets(values: dict[str, str], existing_values: dict[str, str], explicit_secret_vars: set[str] | None = None) -> bool:
    preserved = False
    explicit_secret_vars = explicit_secret_vars or set()
    for name in GENERATED_SECRET_VARS:
        if name in explicit_secret_vars:
            continue
        existing_value = existing_values.get(name, "")
        if name in values and existing_value:
            values[name] = existing_value
            preserved = True
    return preserved


def _select_and_activate_target(prompts, repo_root: Path) -> bool:
    active_target = read_active_target(repo_root)
    choices = [("Latest deployable release", "latest")]
    dev_target = repo_root / "channels" / "dev"
    if (dev_target / "manifest.yaml").is_file() and (dev_target / "images.env").is_file():
        choices.append(("Development channel: dev", "dev"))
    default = "latest"
    if active_target is not None:
        choices.append((f"Keep current active target: {target_display_path(active_target)}", "keep"))
        default = "keep"

    selected = prompts.select("Installation target", choices, default)
    if selected == "latest":
        exit_code = activate_latest_target()
    elif selected == "dev":
        exit_code = activate_dev_target()
    else:
        exit_code = refresh_active_target()

    if exit_code != 0:
        print("Could not activate selected installation target.")
        print("Check available channels/releases and try again.")
        return False

    if not has_active_target(repo_root) or not (repo_root / "compose.yaml").exists():
        print("Could not activate selected installation target.")
        print("Check available channels/releases and try again.")
        return False
    return True


def _database_values(config: InitConfig) -> dict[str, str]:
    if config.naming_strategy == NAMING_CUSTOM and config.database_names:
        return {service: config.database_names.get(service) or service for service in DATABASE_SERVICES}
    if config.postgres_mode == POSTGRES_MODE_PREPARED and config.database_names:
        return {service: config.database_names.get(service) or service for service in DATABASE_SERVICES}
    return {service: f"{config.database_prefix}{service}{config.database_suffix}" for service in DATABASE_SERVICES}


def _database_usernames(config: InitConfig, databases: dict[str, str]) -> dict[str, str]:
    if (config.naming_strategy == NAMING_CUSTOM or config.postgres_mode == POSTGRES_MODE_PREPARED) and config.database_usernames:
        return {service: config.database_usernames.get(service) or databases[service] for service in DATABASE_SERVICES}
    return databases.copy()


def _database_urls(config: InitConfig, databases: dict[str, str]) -> dict[str, str]:
    if config.postgres_mode == POSTGRES_MODE_PREPARED and config.database_urls:
        return {service: config.database_urls.get(service) or _jdbc_url(config, databases[service]) for service in DATABASE_SERVICES}
    return {service: _jdbc_url(config, databases[service]) for service in DATABASE_SERVICES}


def _jdbc_url(config: InitConfig, database: str) -> str:
    return f"jdbc:postgresql://{config.postgres_host}:{config.postgres_port}/{database}"


def _compose_profiles(config: InitConfig) -> str:
    profiles: list[str] = []
    if config.postgres_mode == POSTGRES_MODE_MANAGED:
        profiles.append("database")
    if config.enable_bpmn:
        profiles.append("bpmn")
    return ",".join(profiles)


def _compose_profiles_contain(values: dict[str, str], profile: str) -> bool:
    return profile in {item.strip() for item in values.get("COMPOSE_PROFILES", "").split(",") if item.strip()}


def _detect_postgres_mode(values: dict[str, str]) -> str:
    if not values:
        return POSTGRES_MODE_MANAGED

    if _compose_profiles_contain(values, "database"):
        return POSTGRES_MODE_MANAGED

    host, _port = _existing_postgres_host_port(values)
    if host == MANAGED_POSTGRES_HOST_DEFAULT:
        return POSTGRES_MODE_MANAGED

    if not _has_any_service_connection(values):
        return POSTGRES_MODE_MANAGED

    database_names = {service: _database_name_from_values(values, service) for service in DATABASE_SERVICES}
    database_usernames = {service: _database_username_from_values(values, service) for service in DATABASE_SERVICES}
    naming_strategy = _detect_database_naming_strategy(database_names, database_usernames)
    if _looks_like_external_managed(values, naming_strategy):
        return POSTGRES_MODE_EXTERNAL

    return POSTGRES_MODE_PREPARED


def _existing_postgres_host_port(values: dict[str, str]) -> tuple[str, str]:
    for name in ["ADMIN_DATABASE_URL", "ENGINE_DATABASE_URL", "DASHBOARDS_DATABASE_URL"]:
        host_port = _parse_jdbc_host_port(values.get(name, ""))
        if host_port is not None:
            return host_port

    host = values.get("KEYCLOAK_DATABASE_HOST") or EXTERNAL_POSTGRES_HOST_DEFAULT
    return host, "5432"


def _parse_jdbc_host_port(value: str) -> tuple[str, str] | None:
    try:
        parsed = parse_jdbc_postgres_url(value)
    except PostgresConfigError:
        return None
    return parsed.host, parsed.port


def _detect_shared_database_affixes(values: dict[str, str]) -> tuple[str, str]:
    names = {service: _database_name_from_values(values, service) for service in DATABASE_SERVICES}
    usernames = {service: _database_username_from_values(values, service) for service in DATABASE_SERVICES}
    if any(not name for name in names.values()):
        return "", ""
    if any(usernames[service] != names[service] for service in DATABASE_SERVICES):
        return "", ""

    affixes = [_split_database_affixes(names[service], service) for service in DATABASE_SERVICES]
    first = affixes[0]
    if first != ("", "") and all(affix == first for affix in affixes):
        return first
    return "", ""


def _detect_database_naming_strategy(names: dict[str, str], usernames: dict[str, str]) -> str:
    if all(names.get(service) == service and usernames.get(service) == service for service in DATABASE_SERVICES):
        return NAMING_STANDARD

    if all(names.get(service) == usernames.get(service) for service in DATABASE_SERVICES):
        affixes = [_split_database_affixes(names.get(service, ""), service) for service in DATABASE_SERVICES]
        first = affixes[0]
        if first != ("", "") and all(affix == first for affix in affixes):
            return NAMING_SCOPED

    return NAMING_CUSTOM


def _database_name_from_values(values: dict[str, str], service: str) -> str:
    if service == "keycloak":
        return values.get("KEYCLOAK_DATABASE_NAME", "")

    url = values.get(f"{service.upper()}_DATABASE_URL", "")
    try:
        return parse_jdbc_postgres_url(url).database if url else ""
    except PostgresConfigError:
        return ""


def _database_username_from_values(values: dict[str, str], service: str) -> str:
    return values.get(f"{service.upper()}_DATABASE_USERNAME", "")


def _database_urls_from_values(values: dict[str, str]) -> dict[str, str]:
    urls: dict[str, str] = {}
    if values.get("KEYCLOAK_DATABASE_HOST") and values.get("KEYCLOAK_DATABASE_NAME"):
        port = values.get("KEYCLOAK_DATABASE_PORT", "5432") or "5432"
        urls["keycloak"] = f"jdbc:postgresql://{values['KEYCLOAK_DATABASE_HOST']}:{port}/{values['KEYCLOAK_DATABASE_NAME']}"
    for service in DATABASE_SERVICES:
        if service == "keycloak":
            continue
        url = values.get(f"{service.upper()}_DATABASE_URL", "")
        if url:
            urls[service] = url
    return urls


def _has_complete_maintenance_connection(values: dict[str, str]) -> bool:
    return all(values.get(name) for name in ["AUREA_POSTGRES_MAINTENANCE_URL", "AUREA_POSTGRES_MAINTENANCE_USERNAME", "AUREA_POSTGRES_MAINTENANCE_PASSWORD"])


def _has_any_service_connection(values: dict[str, str]) -> bool:
    return bool(values.get("KEYCLOAK_DATABASE_HOST") or any(values.get(f"{service.upper()}_DATABASE_URL") for service in DATABASE_SERVICES if service != "keycloak"))


def _looks_like_external_managed(values: dict[str, str], naming_strategy: str) -> bool:
    if not _has_complete_maintenance_connection(values):
        return False
    if naming_strategy == NAMING_CUSTOM:
        return False
    try:
        maintenance = parse_jdbc_postgres_url(values["AUREA_POSTGRES_MAINTENANCE_URL"])
    except PostgresConfigError:
        return False
    for service, url in _database_urls_from_values(values).items():
        try:
            parsed = parse_jdbc_postgres_url(url)
        except PostgresConfigError:
            return False
        if parsed.host != maintenance.host or parsed.port != maintenance.port:
            return False
    return True


def _split_database_affixes(name: str, service: str) -> tuple[str, str]:
    marker = name.find(service)
    if marker < 0:
        return "", ""
    prefix = name[:marker]
    suffix = name[marker + len(service) :]
    return prefix, suffix


def _format_env_value(value: str) -> str:
    if not value or not any(char.isspace() for char in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _ask(prompts, label: str, default: str) -> str:
    answer = prompts.text(label, default=default).strip()
    return answer or default


def ask_proxy_port(prompts, default: str = AUREA_PROXY_HTTP_PORT_DEFAULT, allow_occupied_default: bool = False) -> str:
    while True:
        value = _ask(prompts, "Internal proxy HTTP port", default)
        parsed = _parse_port(value)
        if parsed is None:
            print("Proxy port must be a number between 1 and 65535.")
            continue
        if allow_occupied_default and str(parsed) == str(default):
            return str(parsed)
        if not is_tcp_port_free(parsed):
            print(f"Port {parsed} is already in use.")
            continue
        return str(parsed)


def _ask_secret(prompts, label: str, existing_value: str = "") -> tuple[str, bool]:
    if existing_value and prompts.confirm(f"Keep existing {label}?", default=True):
        return existing_value, False

    while True:
        if hasattr(prompts, "password"):
            answer = prompts.password(label).strip()
        else:
            answer = prompts.text(label, default="").strip()
        if answer:
            return answer, True
        if existing_value:
            return existing_value, False
        print(f"{label} is required.")


def _ask_jdbc_url(prompts, label: str, default: str) -> str:
    while True:
        value = _ask(prompts, label, default)
        try:
            parse_jdbc_postgres_url(value)
            return value
        except PostgresConfigError as exc:
            print(f"Error: {exc}")


def _default_maintenance_jdbc_url(defaults: InitConfig) -> str:
    if defaults.postgres_maintenance_url:
        return defaults.postgres_maintenance_url
    host = defaults.postgres_host if defaults.postgres_host != MANAGED_POSTGRES_HOST_DEFAULT else "db.example.org"
    port = defaults.postgres_port or "5432"
    return f"jdbc:postgresql://{host}:{port}/postgres"


def _ask_custom_database_names(prompts, defaults: InitConfig) -> tuple[dict[str, str], dict[str, str]]:
    names: dict[str, str] = {}
    usernames: dict[str, str] = {}
    defaults_names = defaults.database_names or {}
    defaults_usernames = defaults.database_usernames or {}
    for service in DATABASE_SERVICES:
        if service == "features":
            names[service] = names["engine"]
            usernames[service] = _ask(prompts, "features database username", defaults_usernames.get(service, service))
            continue
        database = _ask(prompts, f"{service} database name", defaults_names.get(service, service))
        username = _ask(prompts, f"{service} database username", defaults_usernames.get(service, database))
        names[service] = database
        usernames[service] = username
    return names, usernames


def _ask_prepared_database_connections(prompts, defaults: InitConfig) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    urls: dict[str, str] = {}
    names: dict[str, str] = {}
    usernames: dict[str, str] = {}
    passwords: dict[str, str] = {}
    default_urls = defaults.database_urls or {}
    default_usernames = defaults.database_usernames or {}
    for service in DATABASE_SERVICES:
        default_url = default_urls.get(service, f"jdbc:postgresql://db.example.org:5432/{service}")
        url = urls["engine"] if service == "features" else _ask_jdbc_url(prompts, f"{service} JDBC URL", default_url)
        parsed = parse_jdbc_postgres_url(url)
        username_default = default_usernames.get(service) if default_usernames.get(service) not in {None, service} else ("features" if service == "features" else parsed.database)
        username = _ask(prompts, f"{service} database username", username_default)
        password, _explicit = _ask_secret(prompts, f"{service} database password")
        urls[service] = url
        names[service] = parsed.database
        usernames[service] = username
        passwords[service] = password
    return urls, names, usernames, passwords


def normalize_project_identifier(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9_-]+", "-", value.strip().lower())
    normalized = re.sub(r"-+", "-", normalized)
    return normalized.strip("-_")


def is_project_identifier(value: str) -> bool:
    return bool(PROJECT_IDENTIFIER_RE.fullmatch(value))


def application_name_to_project_slug(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value.strip().lower())
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or "aurea"


def _ask_aurea_public_url(prompts, default: str | None = None) -> str:
    print("Application base URL should be reachable by users through the standard proxy.")
    print("For production this can be the external reverse proxy URL, e.g. https://aurea.example.com.")
    if default:
        return _ask(prompts, "Application base URL", default)

    while True:
        answer = prompts.text("Application base URL", default="").strip()
        if answer:
            return answer
        print("Application base URL is required because a non-local hostname could not be detected.")


def default_keycloak_server_path() -> str | None:
    public_url = default_aurea_public_url()
    if not public_url:
        return None
    return keycloak_server_path_from_public_url(public_url)


def keycloak_server_path_from_public_url(public_url: str) -> str:
    return f"{public_url.rstrip('/')}/auth"


def default_aurea_public_url(port: str = AUREA_PROXY_HTTP_PORT_DEFAULT) -> str | None:
    hostname = detect_install_hostname()
    if not hostname:
        return None
    return f"http://{hostname}:{port}"


def detect_install_hostname() -> str | None:
    for candidate in [
        _hostname_command(["hostname", "-f"]),
        _hostname_command(["hostname"]),
        socket.getfqdn(),
        socket.gethostname(),
    ]:
        normalized = _normalize_hostname(candidate)
        if normalized:
            return normalized
    return None


def _hostname_command(command: list[str]) -> str:
    try:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def _normalize_hostname(value: str | None) -> str | None:
    hostname = (value or "").strip().rstrip(".")
    if _is_forbidden_default_host(hostname):
        return None
    return hostname


def _ask_postgres_mode(prompts, default: str = POSTGRES_MODE_MANAGED) -> str:
    return prompts.select("PostgreSQL mode", POSTGRES_MODE_CHOICES, default=default)


def _print_postgres_host_hint() -> None:
    print("This hostname is used from inside Docker containers.")
    print("For an external database, use a real hostname/IP.")


def _ask_postgres_host(prompts, default: str = EXTERNAL_POSTGRES_HOST_DEFAULT) -> str:
    while True:
        host = _ask(prompts, "PostgreSQL host used by Docker containers", default)
        if not _is_loopback_host(host):
            return host
        print(
            f"`{host}` is not valid here because this value is used by Docker containers. "
            "Use `host.docker.internal`, `aurea-postgresql`, or a real database hostname/IP."
        )


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug or "aurea"


def _is_loopback_host(value: str) -> bool:
    return value.strip().lower() in {"localhost", "127.0.0.1", "::1"}


def _is_forbidden_default_host(value: str) -> bool:
    return value.strip().lower() in {"", "localhost", "localhost.localdomain", "127.0.0.1", "::1"}


def _print_bootstrap_write_error(repo_root: Path) -> None:
    print("Cannot write to Aurea bootstrap directory.")
    print("Check ownership/permissions. If this repository was cloned with sudo, run:")
    print(f"  sudo chown -R \"$USER:$USER\" {repo_root}")


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _require_prompt_answer(value):
    if value is None:
        raise KeyboardInterrupt
    return value


def _print_missing_questionary_error() -> None:
    print("Missing Python dependency: questionary")
    print()
    print("`aurea init` requires questionary for interactive prompts.")
    print("Install it for the same Python interpreter and run the command again:")
    print(f"  {sys.executable} -m pip install -r requirements.txt")
    print()
    print("or, for questionary only:")
    print(f"  {sys.executable} -m pip install questionary")
