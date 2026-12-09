from __future__ import annotations

import hmac
import re
import os
import json
import subprocess
import sys
import time
import urllib.parse
import xml.sax.saxutils
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .cli_ui import report_step_message
from .compose_readiness import ReadinessError, wait_service
from .env_file import parse_env_file
from .docker_gid import append_env_value, update_env_value
from .postgres_config import (
    DATABASE_SERVICES,
    MANAGED_POSTGRES_SERVICE,
    PostgresConfigError,
    PostgresConnection,
    PostgresPlan,
    RLS_DATABASE_SERVICES,
    admin_connection_from_env,
    build_postgres_plan,
    parse_compose_profiles,
    parse_jdbc_postgres_url,
)
from .process import REPO_ROOT
from .redaction import redact
from .secrets import generate_secret
from .targets import read_active_target, shared_features_target


ADMIN_PASSWORD_FALLBACK = "aurea_postgresql_password_not_set"
POSTGRES_CLIENT_SERVICE = "aurea-postgresql-client"
DASHBOARDS_TASKS_APPLICATION_URL = "http://aurea-process-engine:8080"
# Engine v10.0 Liquibase valueClobFile contains an XML declaration.
ENGINE_MESSAGE_QUEUE_FACTORY_XML = (
    "<MessageQueueConfig><BootstrapAddress>http://localhost:9092</BootstrapAddress>"
    "<MaxPoolRecords>100</MaxPoolRecords></MessageQueueConfig>"
)
_ENGINE_MESSAGE_QUEUE_FACTORY_VALUES = (
    ENGINE_MESSAGE_QUEUE_FACTORY_XML,
    '<?xmlversion="1.0"encoding="UTF-8"?>' + ENGINE_MESSAGE_QUEUE_FACTORY_XML,
)
ENGINE_MESSAGE_QUEUE_CONFIG_QUERY = (
    "select coalesce(json_agg(data::text), '[]'::json)::text "
    "from t_config_core where code = 'MESSAGE_QUEUE' and name is null and version = 0"
)
INSTALL_POSTGRES_SERVICES = DATABASE_SERVICES
VALID_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]+$")
MIN_POSTGRES_VERSION_NUM = 160000
KEYCLOAK_FDW_READY_SQL = """
with required(table_name) as (
  values
    ('user_entity'),
    ('keycloak_role'),
    ('user_role_mapping')
)
select count(*) = (select count(*) from required)
from required r
where exists (
  select 1
  from pg_foreign_table ft
  join pg_class c on c.oid = ft.ftrelid
  join pg_namespace n on n.oid = c.relnamespace
  where n.nspname = 'keycloak'
    and c.relname = r.table_name
)
""".strip()
KEYCLOAK_FDW_SERVICES = ("admin", "dashboards")
ENGINE_RLS_VERIFICATION_CHECKS = (
    "Engine database Liquibase metadata is missing",
    "Engine database core schema is incomplete",
    "Engine runtime role is missing required login or RLS restrictions",
    "Engine runtime role is missing required public schema grants",
    "Engine runtime role is missing required runtime schema grants",
    "unassigned organization IDs in t_workspaces",
    "unassigned organization IDs in t_projects",
    "invalid Engine runtime process workspaces",
    "invalid Engine task workspaces",
    "invalid Engine runtime data ownership",
    "invalid Engine runtime data audit ownership",
    "invalid Engine attachment document ownership",
    "invalid Engine bulk approve workspaces",
    "invalid Engine token ownership",
    "Engine runtime role is missing required RLS restrictions",
    "RLS is not enforced on t_workspaces",
    "RLS is not enforced on t_projects",
    "RLS policy is missing for t_workspaces",
    "RLS policy is missing for t_projects",
    "invalid Engine model organization ownership",
    "duplicate Engine model identities within an organization",
    "RLS is not enforced on t_models",
    "RLS policy is missing for t_models",
    "RLS is not enforced on t_models_data",
    "RLS policy is missing for t_models_data",
)
LIQUIBASE_METADATA_SQL = (
    "select "
    "to_regclass('public.databasechangelog') is not null as changelog_exists, "
    "to_regclass('public.databasechangeloglock') is not null as lock_exists;"
)
LIQUIBASE_STATE_SQL = """
select
  coalesce((select locked from public.databasechangeloglock where id = 1), false) as locked,
  (select count(*) from public.databasechangelog) as changeset_count,
  (select max(orderexecuted) from public.databasechangelog) as max_order_executed,
  (select max(dateexecuted) from public.databasechangelog) as last_changeset_at;
""".strip()
LIQUIBASE_RELEASE_LOCK_SQL = "update public.databasechangeloglock set locked = false, lockgranted = null, lockedby = null where id = 1"
LIQUIBASE_STALE_LOCK_SECONDS = 1200


@dataclass(frozen=True)
class DatabaseSpec:
    database: str
    username: str
    password: str
    service: str = ""
    liquibase_username: str | None = None
    liquibase_password: str | None = None
    runtime_username: str | None = None
    runtime_password: str | None = None

    @property
    def has_separate_liquibase_role(self) -> bool:
        return bool(self.liquibase_username and self.liquibase_password and self.liquibase_username != self.username)

    @property
    def has_runtime_role(self) -> bool:
        return bool(self.service == "engine" and self.runtime_username and self.runtime_password)


@dataclass(frozen=True)
class KeycloakFdwSpec:
    database: str
    username: str
    password: str
    host: str
    port: str = "5432"


@dataclass(frozen=True)
class LiquibaseState:
    metadata_ready: bool
    state_query_ready: bool = True
    locked: bool = False
    changeset_count: int | None = None
    max_order_executed: int | None = None
    last_changeset_at: str | None = None
    stderr: str = ""

    @property
    def progress_marker(self) -> tuple[int | None, int | None, str | None]:
        return (self.changeset_count, self.max_order_executed, self.last_changeset_at)


@dataclass(frozen=True)
class ApplicationFdwSpec:
    label: str
    template: str
    database: str
    username: str
    password: str
    runtime_username: str | None = None
    runtime_password: str | None = None

    @property
    def runtime_user(self) -> str:
        return self.runtime_username or self.username

    @property
    def runtime_secret(self) -> str:
        return self.runtime_password or self.password


class BootstrapError(Exception):
    pass


FEATURES_FUNCTIONS = (
    "aurea.user(uuid)", "aurea.user_by(text,text)",
    "aurea.current_app_organization_uuid()", "aurea.emit(text,jsonb)",
    "aurea.emit(text,jsonb,bigint)", "aurea.emit(text,jsonb,bigint,bigint)",
)
FEATURES_TABLES = ("aurea.outbox_event", "aurea.outbox_organization")


def features_enabled(values: dict[str, str]) -> bool:
    return "bpmn" in parse_compose_profiles(values.get("COMPOSE_PROFILES", ""))


def validate_project_migration_username(username: str, values: dict[str, str]) -> None:
    _validate_identifier(username, "project migration username")
    if len(username.encode("utf-8")) > 63 or username.startswith("pg_") or username in {
        value for key, value in values.items()
        if key != "ENGINE_PROJECT_MIGRATION_USERNAME" and
        (key.endswith("_DATABASE_USERNAME") or key.endswith("_LIQUIBASE_USER") or key in
         {"AUREA_POSTGRESQL_ADMIN_USERNAME", "AUREA_POSTGRES_MAINTENANCE_USERNAME"})
    }:
        raise BootstrapError("Project migration login must be a distinct PostgreSQL role (maximum 63 bytes).")


def ensure_project_migration_env_values(env_path: Path, values: dict[str, str]) -> bool:
    username = values.get("ENGINE_PROJECT_MIGRATION_USERNAME") or f"{_required(values, 'ENGINE_DATABASE_USERNAME')}_project_migrations"
    validate_project_migration_username(username, values)
    changed = False
    for key, value in (
        ("ENGINE_PROJECT_MIGRATION_USERNAME", username),
        ("ENGINE_PROJECT_MIGRATION_PASSWORD", values.get("ENGINE_PROJECT_MIGRATION_PASSWORD") or generate_secret()),
    ):
        if not values.get(key):
            _set_or_append_env_value(env_path, values, "Project migration database credentials", key, value)
            changed = True
    return changed


def render_project_migration_account_sql(values: dict[str, str]) -> str:
    username = _required(values, "ENGINE_PROJECT_MIGRATION_USERNAME")
    role = _sql_identifier(username)
    name = _sql_literal(username)
    database = _sql_identifier(database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL")))
    password = _sql_literal(_required(values, "ENGINE_PROJECT_MIGRATION_PASSWORD"))
    return f"""\\set ON_ERROR_STOP on
\\connect {database}
BEGIN;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {name}) THEN
    CREATE ROLE {role} LOGIN;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = {name} AND
      (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
       OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
       OR EXISTS (SELECT 1 FROM pg_database d WHERE d.datdba = r.oid))) THEN
    RAISE EXCEPTION 'Project migration role has excessive privileges or memberships';
  END IF;
END $$;
ALTER ROLE {role} WITH LOGIN PASSWORD {password};
GRANT CONNECT, CREATE ON DATABASE {database} TO {role};
COMMIT;
"""


def render_features_account_sql(values: dict[str, str], services: list[str] | None = None) -> str:
    if not features_enabled(values) or (services is not None and "features" not in services):
        return ""
    username = _required(values, "FEATURES_DATABASE_USERNAME")
    _validate_identifier(username, "Features database username")
    if username in {values.get("ENGINE_DATABASE_USERNAME"), values.get("ENGINE_RUNTIME_DATABASE_USERNAME")}:
        raise BootstrapError("Features, Engine owner and Engine runtime must use distinct accounts.")
    role = _sql_identifier(username)
    return f"""DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(username)}) THEN
    CREATE ROLE {role} LOGIN;
  END IF;
END $$;
ALTER ROLE {role} WITH LOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {_sql_literal(_required(values, 'FEATURES_DATABASE_PASSWORD'))};
{render_features_read_role_grant_sql(values)}
"""


def render_features_read_role_grant_sql(values: dict[str, str]) -> str:
    role = _sql_identifier(_required(values, "FEATURES_DATABASE_USERNAME"))
    return f"GRANT pg_read_all_data TO {role} WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;"


def render_features_read_role_check_sql(values: dict[str, str]) -> str:
    role = _sql_literal(_required(values, "FEATURES_DATABASE_USERNAME"))
    return f"SELECT pg_has_role({role}, 'pg_read_all_data', 'USAGE');"


def ensure_features_read_role(repo_root: Path, values: dict[str, str], connection: PostgresConnection) -> None:
    check = render_features_read_role_check_sql(values)
    result = run_psql(repo_root, connection, ["-tAc", check], input_text="")
    if result.returncode or result.stdout.strip() not in {"t", "f"}:
        raise BootstrapError("Could not verify Features pg_read_all_data membership.")
    if result.stdout.strip() == "t":
        return
    sql = render_features_read_role_grant_sql(values)
    instruction = f"Ask DBA to execute on the Engine PostgreSQL cluster:\n{sql}\nThen rerun aurea db grant-features and aurea doctor."
    try:
        maintenance = admin_connection_from_env(values)
        if maintenance is None:
            raise BootstrapError("PostgreSQL maintenance access is not configured.")
        if (maintenance.host, maintenance.port) != (connection.host, connection.port):
            raise BootstrapError("Maintenance connection does not point to the Engine PostgreSQL cluster.")
        if maintenance.username in {values.get("ENGINE_DATABASE_USERNAME"), values.get("ENGINE_RUNTIME_DATABASE_USERNAME"), values.get("FEATURES_DATABASE_USERNAME")}:
            raise BootstrapError("A separate authorized maintenance account is required; Engine owner is not used for role membership grants.")
        _run_psql(repo_root, maintenance, sql)
    except (BootstrapError, PostgresConfigError) as exc:
        raise BootstrapError(f"Features lacks effective pg_read_all_data membership. {exc}\n{instruction}") from exc
    result = run_psql(repo_root, connection, ["-tAc", check], input_text="")
    if result.returncode or result.stdout.strip() != "t":
        raise BootstrapError(f"Features pg_read_all_data inheritance is still missing. {instruction}")


def render_features_api_check_sql() -> str:
    checks = [f"to_regprocedure({_sql_literal(name)}) IS NOT NULL" for name in FEATURES_FUNCTIONS]
    checks += [f"to_regclass({_sql_literal(name)}) IS NOT NULL" for name in FEATURES_TABLES]
    return "SELECT " + " AND ".join(checks) + ";"


def render_features_grants_sql(values: dict[str, str]) -> str:
    role = _sql_identifier(_required(values, "FEATURES_DATABASE_USERNAME"))
    database = _sql_identifier(database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL")))
    return "\n".join([
        "\\set ON_ERROR_STOP on", f"\\connect {database}", "BEGIN;",
        f"GRANT CONNECT ON DATABASE {database} TO {role};",
        f"GRANT USAGE ON SCHEMA aurea TO {role};",
        *(f"GRANT EXECUTE ON FUNCTION {name} TO {role};" for name in FEATURES_FUNCTIONS),
        f"GRANT SELECT, UPDATE, DELETE ON aurea.outbox_event TO {role};",
        f"GRANT SELECT ON aurea.outbox_organization TO {role};", "COMMIT;", "",
    ])


def render_features_verify_sql(values: dict[str, str], *, installed: bool = True, diagnostic: bool = False) -> str:
    # Explicit application DML/sequence grants (dynamic features) are valid.
    # Reject the broad writer role and DDL, not every non-outbox write grant.
    role = _sql_literal(_required(values, "FEATURES_DATABASE_USERNAME"))
    database = _sql_literal(database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL")))
    checks = [
        ("wrong Engine database", f"current_database() = {database}"),
        ("missing effective pg_read_all_data membership", f"pg_has_role({role}, 'pg_read_all_data', 'USAGE')"),
        ("excessive pg_write_all_data membership", f"NOT pg_has_role({role}, 'pg_write_all_data', 'MEMBER')"),
        ("missing LOGIN role", f"EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role} AND rolcanlogin)"),
        ("missing CONNECT on Engine database", f"has_database_privilege({role}, current_database(), 'CONNECT')"),
        ("excessive CREATE on Engine database", f"NOT has_database_privilege({role}, current_database(), 'CREATE')"),
        ("excessive CREATE on a non-system schema", f"NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname !~ '^pg_' AND has_schema_privilege({role}, oid, 'CREATE'))"),
        ("effective ownership of application relations", f"NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND pg_has_role({role}, c.relowner, 'USAGE'))"),
        ("excessive TRUNCATE, REFERENCES or TRIGGER on application relations", f"NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND has_table_privilege({role}, c.oid, 'TRUNCATE,REFERENCES,TRIGGER'))"),
        ("effective ownership of application functions", f"NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND pg_has_role({role}, p.proowner, 'USAGE'))"),
    ]
    checks += [(f"excessive role attribute {attribute}", f"NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role} AND {column})")
               for attribute, column in (("BYPASSRLS", "rolbypassrls"), ("SUPERUSER", "rolsuper"), ("CREATEDB", "rolcreatedb"), ("CREATEROLE", "rolcreaterole"), ("REPLICATION", "rolreplication"))]
    if installed:
        checks += [("missing USAGE on schema aurea", f"has_schema_privilege({role}, 'aurea', 'USAGE')")]
        checks += [(f"missing EXECUTE on {name}", f"has_function_privilege({role}, {_sql_literal(name)}, 'EXECUTE')") for name in FEATURES_FUNCTIONS]
        checks += [(f"missing {privilege} on aurea.outbox_event", f"has_table_privilege({role}, 'aurea.outbox_event', '{privilege}')") for privilege in ("SELECT", "UPDATE", "DELETE")]
        checks += [("excessive INSERT on aurea.outbox_event", f"NOT has_table_privilege({role}, 'aurea.outbox_event', 'INSERT')"), ("missing SELECT on aurea.outbox_organization", f"has_table_privilege({role}, 'aurea.outbox_organization', 'SELECT')")]
        checks += [("excessive INSERT, UPDATE or DELETE on aurea.outbox_organization", f"NOT has_table_privilege({role}, 'aurea.outbox_organization', 'INSERT,UPDATE,DELETE')")]
    if diagnostic:
        rows = ",\n".join(f"({_sql_literal(label)}, ({predicate}))" for label, predicate in checks)
        return f"SELECT message FROM (VALUES {rows}) checks(message, valid) WHERE valid IS NOT TRUE;\n" + render_public_schema_diagnostic_sql(values)
    return "SELECT " + " AND ".join(predicate for _, predicate in checks) + ";"


def public_schema_dba_action(values: dict[str, str]) -> str:
    database = database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL"))
    return (f"Required DBA action for database {database} (connect to this database):\n"
            "  ALTER SCHEMA public OWNER TO pg_database_owner;\n"
            "  REVOKE CREATE ON SCHEMA public FROM PUBLIC;")


def render_public_schema_diagnostic_sql(values: dict[str, str]) -> str:
    role = _sql_literal(_required(values, "FEATURES_DATABASE_USERNAME"))
    return f"""SELECT 'CREATE on schema public granted via ' ||
CASE WHEN EXISTS (SELECT 1 FROM aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
                  WHERE a.grantee = 0 AND a.privilege_type = 'CREATE')
     THEN 'PUBLIC' ELSE 'role grants or ownership' END || '; schema owner: ' || pg_get_userbyid(nspowner)
FROM pg_namespace n WHERE nspname = 'public'
AND has_schema_privilege({role}, n.oid, 'CREATE');"""


def features_privilege_failure_details(repo_root: Path, connection: PostgresConnection, values: dict[str, str], *, installed: bool = True) -> str:
    result = run_psql(repo_root, connection, ["-tAc", render_features_verify_sql(values, installed=installed, diagnostic=True)], input_text="")
    details = result.stdout.strip() if not result.returncode else _redact(result.stderr.strip(), connection.password)
    message = "Features database privileges invalid:\n  - " + (details or "could not read privilege diagnostics").replace("\n", "\n  - ")
    if "schema public" in details:
        message += "\n" + public_schema_dba_action(values)
    return message


def render_engine_public_schema_sql(values: dict[str, str]) -> str:
    """Run as maintenance in Engine DB, never in the maintenance URL's DB."""
    features = _sql_literal(_required(values, "FEATURES_DATABASE_USERNAME"))
    owner = _sql_literal(_required(values, "ENGINE_DATABASE_USERNAME"))
    database = _sql_literal(database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL")))
    return f"""DO $$
BEGIN
  IF current_database() <> {database} THEN
    RAISE EXCEPTION 'Public schema normalization requires the Engine database';
  END IF;
  IF (SELECT nspowner <> 'pg_database_owner'::regrole FROM pg_namespace WHERE nspname = 'public') THEN
    ALTER SCHEMA public OWNER TO pg_database_owner;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_namespace n,
      aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
      WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE') THEN
    REVOKE CREATE ON SCHEMA public FROM PUBLIC;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'public' AND nspowner = 'pg_database_owner'::regrole)
      OR EXISTS (SELECT 1 FROM pg_namespace n,
          aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
          WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE') THEN
    RAISE EXCEPTION 'public schema ownership/ACL normalization ineffective (REVOKE may have been a no-op)';
  END IF;
  -- Engine-only provisioning can precede creation of the consumer login.
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {features}) THEN
    IF has_schema_privilege({features}, 'public', 'CREATE') THEN
      RAISE EXCEPTION 'Features still has CREATE on schema public (direct grant, role membership or ownership); DBA must remove excessive access';
    END IF;
  END IF;
  IF NOT has_schema_privilege({owner}, 'public', 'CREATE') THEN
    RAISE EXCEPTION 'Engine owner lacks CREATE on schema public';
  END IF;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE EXCEPTION 'maintenance account cannot modify schema ownership/ACL; schema owner: %; %',
    (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'), SQLERRM;
END $$;
"""


def normalize_engine_public_schema(repo_root: Path, maintenance: PostgresConnection, values: dict[str, str]) -> None:
    engine = engine_connection_from_env(values)
    if (maintenance.host, maintenance.port) != (engine.host, engine.port):
        raise BootstrapError("Maintenance connection does not point to the Engine PostgreSQL cluster.\n" + public_schema_dba_action(values))
    connection = PostgresConnection(maintenance.host, maintenance.port, engine.database, maintenance.username, maintenance.password)
    try:
        _run_psql(repo_root, connection, render_engine_public_schema_sql(values))
    except BootstrapError as exc:
        raise BootstrapError("Engine public schema normalization failed; maintenance account may lack schema ownership/ACL rights. "
                             + str(exc) + "\n" + public_schema_dba_action(values)) from exc


def run_features_access_bootstrap(repo_root: Path = REPO_ROOT) -> int:
    try:
        values = parse_env_file(repo_root / ".env")
        target = read_active_target(repo_root)
        if not features_enabled(values):
            return 0
        if target is None:
            raise BootstrapError("Select an active target before provisioning Features grants.")
        if not shared_features_target(repo_root):
            return 0
        connection = engine_connection_from_env(values)
        username = _required(values, "FEATURES_DATABASE_USERNAME")
        if username in {values.get("ENGINE_DATABASE_USERNAME"), values.get("ENGINE_RUNTIME_DATABASE_USERNAME")}:
            raise BootstrapError("Features, Engine owner and Engine runtime must use distinct accounts.")
        result = run_psql(repo_root, connection, ["-tAc", f"SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(username)});"], input_text="")
        if result.returncode or result.stdout.strip() not in {"t", "f"}:
            raise BootstrapError("Could not check the pre-created Features login; check the Engine database connection.")
        if result.stdout.strip() == "f":
            raise BootstrapError(f"Features database login {username} does not exist. Prepare the account first: ask DBA to apply the SQL from aurea db create features --sql, then retry.")
        ensure_features_read_role(repo_root, values, connection)
        result = run_psql(repo_root, connection, ["-tAc", render_features_api_check_sql()], input_text="")
        if result.returncode or result.stdout.strip() != "t":
            raise BootstrapError("Engine platform SQL API is incomplete: required aurea.user*, aurea.emit*, organization function and outbox tables are missing or inaccessible. Check coordinated Engine release and Liquibase logs; Features was not started.")
        # Engine's migration owner grants its own objects; CREATEROLE is not needed.
        _run_psql(repo_root, connection, render_features_grants_sql(values))
        result = run_psql(repo_root, connection, ["-tAc", render_features_verify_sql(values)], input_text="")
        if result.returncode or result.stdout.strip() != "t":
            raise BootstrapError(features_privilege_failure_details(repo_root, connection, values))
    except (BootstrapError, PostgresConfigError) as exc:
        print(f"Error: Features access bootstrap failed: {exc}. Engine object owner must have GRANT rights; no automatic privilege escalation is performed.")
        return 1
    return 0


def render_project_migration_provisioning_sql(values: dict[str, str]) -> str:
    database = _sql_identifier(database_name_from_jdbc_url(_required(values, "ENGINE_DATABASE_URL")))
    return (
        "\\set ON_ERROR_STOP on\n"
        + f"\\connect {database}\n"
        + render_engine_public_schema_sql(values)
        + render_project_migration_account_sql(values)
    )


def run_project_migration_provisioning(repo_root: Path, *, render_only: bool = False) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found. Run aurea init first.")
        return 1
    try:
        values = parse_env_file(env_path)
        if not shared_features_target(repo_root) or not features_enabled(values):
            raise BootstrapError("Project migration provisioning requires Compose v5 with the BPMN profile.")
        ensure_project_migration_env_values(env_path, values)
        if render_only:
            print(render_project_migration_provisioning_sql(values), end="")
            return 0
        maintenance = admin_connection_from_env(values)
        if maintenance is None:
            raise BootstrapError("No PostgreSQL maintenance connection. Run aurea db create project-migrations --sql and ask the DBA to execute the generated SQL.")
        normalize_engine_public_schema(repo_root, maintenance, values)
        _run_psql(repo_root, maintenance, render_project_migration_account_sql(values),
                  secrets=[values["ENGINE_PROJECT_MIGRATION_PASSWORD"]])
    except (BootstrapError, PostgresConfigError) as exc:
        print(f"Error: {exc}")
        return 1
    print("Project migration database login is provisioned.")
    return 0


def run_db_bootstrap(repo_root: Path = REPO_ROOT, services: list[str] | None = None) -> int:
    if services == ["project-migrations"]:
        return run_project_migration_provisioning(repo_root)
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    services = services or INSTALL_POSTGRES_SERVICES
    try:
        if "engine" in services and "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
            changed = ensure_engine_runtime_env_values(env_path, env_values)
            if changed:
                env_values = parse_env_file(env_path)
        changed = ensure_rls_liquibase_env_values(env_path, env_values)
        if changed:
            env_values = parse_env_file(env_path)
        project_migrations = "engine" in services and shared_features_target(repo_root) and features_enabled(env_values)
        if project_migrations:
            ensure_project_migration_env_values(env_path, env_values)
        plan = build_postgres_plan(env_values, services=services, repo_root=repo_root)
        admin_connection = plan.admin_connection
        if admin_connection is None:
            print("PostgreSQL maintenance connection is not configured; database bootstrap cannot run.")
            print("If you have PostgreSQL maintenance access, set AUREA_POSTGRES_MAINTENANCE_URL, AUREA_POSTGRES_MAINTENANCE_USERNAME and AUREA_POSTGRES_MAINTENANCE_PASSWORD, then run this command again.")
            print("If you do not have maintenance access, run aurea db render-rls-provisioning-sql and ask DBA to execute the generated SQL.")
            return 1

        if plan.compose_managed:
            if not _valid_admin_password(admin_connection.password):
                print("Error: AUREA_POSTGRESQL_ADMIN_PASSWORD is missing or invalid in .env.")
                print("Run aurea init in managed PostgreSQL mode or set a secure admin password.")
                return 1
            report_step_message("Checking whether PostgreSQL is actually awake...")
            postgres_status = _wait_for_managed_postgres_container_ready(repo_root)
            if postgres_status is None:
                print("Managed PostgreSQL is not running.")
                print("Start managed PostgreSQL first:")
                print("  aurea up aurea-postgresql")
                print("or:")
                print("  docker compose --profile database up -d aurea-postgresql")
                return 1
            if not _managed_postgres_ready(postgres_status):
                print("Managed PostgreSQL container exists but is not ready.")
                print(f"Current status: {postgres_status}")
                print("Check logs:")
                print("  docker compose logs aurea-postgresql")
                return 1

        report_step_message("Waiting for PostgreSQL to accept connections...")
        _wait_for_postgres(repo_root, admin_connection)
        report_step_message("Checking PostgreSQL server version...")
        _check_postgres_version(repo_root, admin_connection)
        report_step_message("Reading database map from .env...")
        specs = database_specs_from_env(env_values, services=services)
        report_step_message("Rendering PostgreSQL bootstrap SQL...")
        sql = render_bootstrap_sql(specs) + (render_features_account_sql(env_values, services) if shared_features_target(repo_root) else "")
        report_step_message("Creating databases and roles...")
        _run_psql(repo_root, admin_connection, sql)
        if project_migrations:
            normalize_engine_public_schema(repo_root, admin_connection, env_values)
            _run_psql(repo_root, admin_connection, render_project_migration_account_sql(env_values),
                      secrets=[env_values["ENGINE_PROJECT_MIGRATION_PASSWORD"]])
    except PostgresConfigError as exc:
        print(f"Error: {exc}")
        return 1
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("PostgreSQL databases and users are bootstrapped.")
    return 0


def render_engine_rls_provisioning_sql(env_values: dict[str, str]) -> str:
    spec = database_specs_from_env(env_values, services=["engine"], include_keycloak=False)[0]
    database_ident = _sql_identifier(spec.database)
    role_ident = _sql_identifier(spec.username)
    runtime_ident = _sql_identifier(spec.runtime_username or "")
    runtime_name = _sql_literal(spec.runtime_username or "")
    runtime_password = _sql_literal(spec.runtime_password or "")
    return (
        "\\set ON_ERROR_STOP on\n"
        + f"\\connect {database_ident}\n"
        + render_engine_rls_database_preflight_sql()
        + "\n"
        + "DO $$\nBEGIN\n"
        + f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {runtime_name}) THEN\n"
        + f"    CREATE ROLE {runtime_ident} LOGIN;\n"
        + "  END IF;\nEND\n$$;\n"
        + f"ALTER ROLE {role_ident} WITH LOGIN BYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {_sql_literal(spec.password)};\n"
        + f"ALTER ROLE {runtime_ident} WITH LOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {runtime_password};\n"
        + render_application_schema_owner_sql(spec.username, schemas=("public", "runtime"))
        + "\n"
        + render_application_object_owner_sql(spec.username, schemas=("public", "runtime"))
        + "\n"
        + render_engine_runtime_public_schema_grants_sql(spec.username, spec.runtime_username or "")
        + "\n"
        + render_engine_runtime_schema_grants_sql(spec.username, spec.runtime_username or "")
        + "\n"
    )


def run_engine_rls_provisioning(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        return 1
    try:
        env_values = parse_env_file(env_path)
        if ensure_engine_runtime_env_values(env_path, env_values):
            env_values = parse_env_file(env_path)
        sql = render_engine_rls_provisioning_sql(env_values)
        maintenance = admin_connection_from_env(env_values)
        if maintenance is None:
            print(sql, end="")
            return 0
        engine = engine_connection_from_env(env_values)
        connection = PostgresConnection(maintenance.host, maintenance.port, engine.database, maintenance.username, maintenance.password)
        _verify_engine_rls_database_preflight(repo_root, connection)
        _run_psql(repo_root, connection, sql, secrets=[env_values["ENGINE_RUNTIME_DATABASE_PASSWORD"]])
        _verify_engine_rls_preflight(repo_root, engine, env_values["ENGINE_RUNTIME_DATABASE_USERNAME"])
    except (BootstrapError, PostgresConfigError) as exc:
        print(f"Error: {exc}")
        return 1
    print("Engine RLS roles, ownership and grants are provisioned.")
    return 0


def run_render_rls_provisioning_sql(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    try:
        changed = ensure_rls_liquibase_env_values(env_path, env_values)
        if changed:
            env_values = parse_env_file(env_path)
        print(
            render_rls_provisioning_sql(
                database_specs_from_env(env_values),
                application_fdw_specs_from_env(env_values, repo_root),
                keycloak_fdw_spec_from_env(env_values),
            ),
            end="",
        )
        if shared_features_target(repo_root):
            print(render_features_account_sql(env_values), end="")
        if shared_features_target(repo_root) and features_enabled(env_values):
            print(f"\\connect {_sql_identifier(database_name_from_jdbc_url(_required(env_values, 'ENGINE_DATABASE_URL')))}")
            print(render_engine_public_schema_sql(env_values), end="")
            ensure_project_migration_env_values(env_path, env_values)
            print(render_project_migration_account_sql(env_values), end="")
            print("-- Execute after Engine Liquibase, as the Engine object owner.")
            print(render_features_grants_sql(env_values), end="")
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    return 0


def run_render_database_provisioning_sql(service: str = "features", repo_root: Path = REPO_ROOT) -> int:
    if service == "project-migrations":
        return run_project_migration_provisioning(repo_root, render_only=True)
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    try:
        specs = database_specs_from_env(env_values, services=[service], include_keycloak=service == "keycloak")
        sql = render_features_account_sql(env_values, [service]) if service == "features" and shared_features_target(repo_root) else render_bootstrap_sql(specs)
        if service == "engine" and shared_features_target(repo_root) and features_enabled(env_values):
            ensure_project_migration_env_values(env_path, env_values)
            sql += render_project_migration_provisioning_sql(env_values)
        print(sql, end="")
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    return 0


def run_verify_rls_roles(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    try:
        specs = [spec for spec in database_specs_from_env(env_values) if spec.service in RLS_DATABASE_SERVICES]
        missing = [spec.service or spec.database for spec in specs if not spec.has_separate_liquibase_role]
        if missing:
            print("RLS Liquibase credentials are missing for: " + ", ".join(missing))
            print("Run aurea db render-rls-provisioning-sql to generate missing .env values and DBA SQL.")
            return 1

        plan = build_postgres_plan(env_values, repo_root=repo_root)
        connections = {service.service: service.connection for service in plan.service_connections}
        all_ready = True
        for spec in specs:
            service = spec.service or spec.database
            connection = connections[service]
            report_step_message(f"Verifying RLS roles for {service} database...")
            result = run_psql(
                repo_root,
                connection,
                [
                    "-At",
                    "-F",
                    "|",
                    "-c",
                    render_verify_rls_role_sql(spec),
                ],
                input_text="",
            )
            if result.returncode != 0:
                details = (result.stderr or result.stdout).strip()
                print(f"Could not verify RLS roles for {service}.")
                if details:
                    print(_redact(details, connection.password))
                return 1
            runtime_ready, liquibase_ready, owner_ready = _parse_verify_rls_role_result(result.stdout)
            if runtime_ready and liquibase_ready and owner_ready:
                print(f"[OK] {service} RLS roles are configured")
                continue
            all_ready = False
            print(f"[FAIL] {service} RLS roles are not fully configured")
            if not runtime_ready:
                print(f"  runtime role {spec.username} is missing or has BYPASSRLS")
            if not liquibase_ready:
                print(f"  liquibase role {spec.liquibase_username} is missing or does not have BYPASSRLS")
            if not owner_ready:
                print(f"  database {spec.database} is not owned by {spec.liquibase_username}")
        if shared_features_target(repo_root) and features_enabled(env_values):
            membership = run_psql(repo_root, connections["features"], ["-tAc", render_features_read_role_check_sql(env_values)], input_text="")
            if membership.returncode or membership.stdout.strip() != "t":
                print("[FAIL] Features pg_read_all_data inheritance is missing or unverifiable; run aurea db grant-features (maintenance/DBA required).")
                all_ready = False
            result = run_psql(repo_root, connections["features"], ["-tAc", render_features_verify_sql(env_values)], input_text="")
            if result.returncode or result.stdout.strip() != "t":
                print("[FAIL] " + features_privilege_failure_details(repo_root, connections["features"], env_values))
                all_ready = False
            else:
                print("[OK] Features restricted role and Engine DB grants are configured")
    except (KeyError, PostgresConfigError, BootstrapError) as exc:
        print(f"Error: {exc}")
        return 1

    if not all_ready:
        print("Ask DBA to execute aurea-rls-provisioning.sql, then run this command again.")
        return 1

    print("PostgreSQL RLS roles are configured.")
    return 0


def ensure_rls_liquibase_env_values(env_path: Path, env_values: dict[str, str]) -> bool:
    changed = False
    if "bpmn" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", "")):
        changed = ensure_engine_runtime_env_values(env_path, env_values)
    for service in RLS_DATABASE_SERVICES:
        prefix = service.upper()
        runtime_user = _required(env_values, f"{prefix}_DATABASE_USERNAME")
        user_name = f"{prefix}_LIQUIBASE_USER"
        password_name = f"{prefix}_LIQUIBASE_PASSWORD"
        if not env_values.get(user_name):
            value = f"{runtime_user}_liquibase"
            _set_or_append_env_value(env_path, env_values, "RLS backup users", user_name, value)
            changed = True
        if not env_values.get(password_name):
            _set_or_append_env_value(env_path, env_values, "RLS backup users", password_name, generate_secret())
            changed = True
    return changed


def validate_existing_postgres_connections(repo_root: Path, plan: PostgresPlan) -> int:
    try:
        for service in plan.service_connections:
            connection = service.connection
            report_step_message(f"Checking {service.service} PostgreSQL connection...")
            result = run_psql(repo_root, connection, ["-c", "SELECT 1"], input_text="")
            if result.returncode != 0:
                details = (result.stderr or result.stdout).strip()
                print(f"PostgreSQL service connection failed for {service.service}.")
                if details:
                    print(_redact(details, connection.password))
                return 1
            _check_postgres_version(repo_root, connection)
            if service.service == "features" and shared_features_target(repo_root):
                values = parse_env_file(repo_root / ".env")
                result = run_psql(repo_root, connection, ["-tAc", render_features_read_role_check_sql(values)], input_text="")
                if result.returncode or result.stdout.strip() != "t":
                    raise BootstrapError(f"Features pg_read_all_data inheritance is missing or unverifiable. Ask DBA to execute {render_features_read_role_grant_sql(values)} Then rerun aurea doctor.")
                result = run_psql(repo_root, connection, ["-tAc", render_features_verify_sql(values, installed=False)], input_text="")
                if result.returncode or result.stdout.strip() != "t":
                    raise BootstrapError(features_privilege_failure_details(repo_root, connection, values, installed=False))
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("PostgreSQL service connections are valid.")
    return 0


def validate_keycloak_fdw(repo_root: Path, plan: PostgresPlan) -> int:
    try:
        by_service = {service.service: service.connection for service in plan.service_connections}
        for service in KEYCLOAK_FDW_SERVICES:
            connection = by_service[service]
            label = service.title()
            report_step_message(f"Checking Keycloak FDW in {label} database...")
            result = run_psql(repo_root, connection, ["-tAc", KEYCLOAK_FDW_READY_SQL], input_text="")
            if result.returncode != 0:
                details = (result.stderr or result.stdout).strip()
                print(f"Could not validate Keycloak FDW in the {label} database.")
                if details:
                    print(_redact(details, connection.password))
                return 1
            if result.stdout.strip().lower() not in {"t", "true"}:
                print(f"Keycloak FDW is not configured in the {label} database and PostgreSQL maintenance credentials are not configured.")
                print("If you have PostgreSQL maintenance access, set AUREA_POSTGRES_MAINTENANCE_* and run aurea db configure-fdw.")
                print("If you do not have maintenance access, ask DBA to configure Keycloak FDW manually.")
                return 1
    except KeyError as exc:
        print(f"Error: PostgreSQL service connection is missing for {exc.args[0]}.")
        return 1

    print("Keycloak FDW is configured in Admin and Dashboards databases.")
    return 0


def run_db_configure_fdw(repo_root: Path = REPO_ROOT, services: list[str] | None = None) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    services = services or INSTALL_POSTGRES_SERVICES
    print("Configuring Keycloak FDW...")

    try:
        plan = build_postgres_plan(env_values, services=services, repo_root=repo_root)
        admin_connection = plan.admin_connection
        if admin_connection is None:
            print("Keycloak FDW cannot be configured automatically because PostgreSQL maintenance credentials are not configured.")
            print("If you have PostgreSQL maintenance access, set AUREA_POSTGRES_MAINTENANCE_* and run this command again.")
            print("If you do not have maintenance access, ask DBA to configure Keycloak FDW manually.")
            return 1

        if plan.compose_managed:
            if not _valid_admin_password(admin_connection.password):
                print("Error: AUREA_POSTGRESQL_ADMIN_PASSWORD is missing or invalid in .env.")
                print("Run aurea init in managed PostgreSQL mode or set a secure admin password.")
                return 1
            print("[1/3] Checking managed PostgreSQL...")
            report_step_message("Checking the database side of the identity bridge...")
            postgres_status = _wait_for_managed_postgres_container_ready(repo_root)
            if postgres_status is None:
                print("Managed PostgreSQL is not running.")
                print("Start managed PostgreSQL first:")
                print("  aurea up aurea-postgresql")
                return 1
            if not _managed_postgres_ready(postgres_status):
                print("Managed PostgreSQL container exists but is not ready.")
                print(f"Current status: {postgres_status}")
                print("Check logs:")
                print("  docker compose logs aurea-postgresql")
                return 1
        else:
            print("[1/3] Checking PostgreSQL maintenance connection...")

        report_step_message("Preparing Keycloak FDW connection details...")
        keycloak_spec = keycloak_fdw_spec_from_plan(plan)
        report_step_message("Waiting for PostgreSQL before opening the bridge...")
        _wait_for_postgres(repo_root, admin_connection)
        report_step_message("Checking PostgreSQL server version...")
        _check_postgres_version(repo_root, admin_connection)

        print("[2/3] Checking Keycloak schema...")
        report_step_message("Checking whether Keycloak has created its schema...")
        if not keycloak_schema_ready(repo_root, admin_connection, keycloak_spec.database):
            _print_keycloak_schema_not_ready()
            return 1
        print("[OK] Keycloak schema is ready")

        print("[3/3] Configuring Admin/Dashboards FDW...")
        report_step_message("Preparing Admin and Dashboards foreign schemas...")
        app_specs = application_fdw_specs_from_env(env_values, repo_root)
        for spec in app_specs:
            report_step_message(f"Configuring {spec.label} database bridge...")
            sql = render_foreign_schema_sql(spec, keycloak_spec)
            connection = PostgresConnection(
                host=admin_connection.host,
                port=admin_connection.port,
                database=spec.database,
                username=admin_connection.username,
                password=admin_connection.password,
            )
            _run_psql(repo_root, connection, sql, secrets=[keycloak_spec.password, spec.password, spec.runtime_secret])
            print(f"[OK] {spec.label} database FDW configured")
    except PostgresConfigError as exc:
        print(f"Error: {exc}")
        return 1
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    return 0


def run_engine_function_access_bootstrap(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "bpmn" not in profiles:
        print("BPMN profile is not active; skipping Engine function access bootstrap.")
        return 0
    try:
        connection = engine_connection_from_env(env_values)
        report_step_message("Waiting for Engine Liquibase migrations...")
        liquibase_state = wait_for_liquibase_idle(repo_root, connection, "aurea-engine", "Engine")
        _wait_for_engine_function_access_schema(repo_root, connection, service_name="aurea-engine", service_label="Engine", liquibase_state=liquibase_state)
        runtime_username = env_values.get("ENGINE_RUNTIME_DATABASE_USERNAME")
        if runtime_username:
            maintenance_connection = admin_connection_from_env(env_values)
            grant_connection = connection
            if maintenance_connection is not None:
                grant_connection = PostgresConnection(
                    host=maintenance_connection.host,
                    port=maintenance_connection.port,
                    database=connection.database,
                    username=maintenance_connection.username,
                    password=maintenance_connection.password,
                )
            report_step_message("Granting Engine runtime schema access...")
            _run_psql(
                repo_root,
                grant_connection,
                render_engine_runtime_schema_grants_sql(connection.username, runtime_username),
            )
        report_step_message("Granting default BPMN function access...")
        _run_psql(repo_root, connection, render_engine_function_access_sql())
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("Engine function access is initialized.")
    return 0


def ensure_engine_runtime_env_values(env_path: Path, env_values: dict[str, str]) -> bool:
    changed = False
    runtime_username = env_values.get("ENGINE_RUNTIME_DATABASE_USERNAME")
    if not runtime_username:
        runtime_username = f"{_required(env_values, 'ENGINE_DATABASE_USERNAME')}_runtime"
        _validate_identifier(runtime_username, "database username")
        _set_or_append_env_value(env_path, env_values, "Engine runtime database credentials", "ENGINE_RUNTIME_DATABASE_USERNAME", runtime_username)
        changed = True
    else:
        _validate_identifier(runtime_username, "database username")
    if runtime_username == env_values.get("ENGINE_DATABASE_USERNAME"):
        raise BootstrapError("Engine runtime and owner database users must be different.")
    if not env_values.get("ENGINE_RUNTIME_DATABASE_PASSWORD"):
        _set_or_append_env_value(env_path, env_values, "Engine runtime database credentials", "ENGINE_RUNTIME_DATABASE_PASSWORD", generate_secret())
        changed = True
    return changed


def render_engine_runtime_schema_grants_sql(liquibase_username: str, runtime_username: str) -> str:
    liquibase_ident = _sql_identifier(liquibase_username)
    runtime_ident = _sql_identifier(runtime_username)
    return f"""GRANT USAGE ON SCHEMA runtime TO {runtime_ident};
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA runtime TO {runtime_ident};
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA runtime TO {runtime_ident};
ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA runtime GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {runtime_ident};
ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA runtime GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {runtime_ident};
"""


def render_engine_runtime_public_schema_grants_sql(liquibase_username: str, runtime_username: str) -> str:
    liquibase_ident = _sql_identifier(liquibase_username)
    runtime_ident = _sql_identifier(runtime_username)
    return f"""GRANT USAGE ON SCHEMA public TO {runtime_ident};
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {runtime_ident};
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {runtime_ident};
ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {runtime_ident};
ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {runtime_ident};
"""


def run_engine_verify_rls(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    try:
        env_values = parse_env_file(env_path)
        connection = engine_connection_from_env(env_values)
        _verify_engine_rls(repo_root, connection, _required(env_values, "ENGINE_RUNTIME_DATABASE_USERNAME"))
    except (PostgresConfigError, BootstrapError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("Engine organization RLS is configured correctly.")
    return 0


def render_engine_rls_verification_sql(runtime_username: str) -> str:
    runtime_literal = _sql_literal(runtime_username)
    return f"""SELECT
  {render_engine_rls_preflight_predicates_sql(runtime_username)},
  NOT EXISTS (SELECT 1 FROM t_workspaces WHERE organization_id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_projects WHERE organization_id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_rt_processes process LEFT JOIN t_workspaces workspace ON workspace.id = process.t_workspaces_id WHERE workspace.id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_tl_tasks task LEFT JOIN t_workspaces workspace ON workspace.id = task.t_workspaces_id WHERE workspace.id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_rt_data WHERE (ownership_scope = 'TENANT' AND (t_workspaces_id IS NULL OR organization_id IS NOT NULL)) OR (ownership_scope = 'PROJECT' AND (t_workspaces_id IS NOT NULL OR organization_id IS NULL)) OR (ownership_scope = 'SYSTEM' AND (t_workspaces_id IS NOT NULL OR organization_id IS NOT NULL))),
  NOT EXISTS (SELECT 1 FROM t_rt_data_aud audit LEFT JOIN t_rt_data data ON data.id = audit.id WHERE CASE WHEN data.id IS NOT NULL THEN audit.ownership_scope IS DISTINCT FROM data.ownership_scope OR audit.t_workspaces_id IS DISTINCT FROM data.t_workspaces_id OR audit.organization_id IS DISTINCT FROM data.organization_id ELSE (audit.ownership_scope = 'TENANT' AND (audit.t_workspaces_id IS NULL OR audit.organization_id IS NOT NULL)) OR (audit.ownership_scope = 'PROJECT' AND (audit.t_workspaces_id IS NOT NULL OR audit.organization_id IS NULL)) OR (audit.ownership_scope = 'SYSTEM' AND (audit.t_workspaces_id IS NOT NULL OR audit.organization_id IS NOT NULL)) END),
  NOT EXISTS (SELECT 1 FROM t_documents document JOIN t_folders_docs folder_document ON folder_document.t_documents_id = document.id LEFT JOIN t_rt_data data ON data.id = document.t_rt_data_id LEFT JOIN t_rt_processes process ON process.t_folders_id = folder_document.t_folders_id LEFT JOIN t_tl_tasks task ON task.t_folders_id = folder_document.t_folders_id WHERE document.code = 'FILES' AND (process.id IS NOT NULL OR task.id IS NOT NULL) AND (data.ownership_scope IS DISTINCT FROM 'TENANT' OR data.t_workspaces_id IS NULL OR data.organization_id IS NOT NULL OR (process.id IS NOT NULL AND data.t_workspaces_id IS DISTINCT FROM process.t_workspaces_id) OR (task.id IS NOT NULL AND data.t_workspaces_id IS DISTINCT FROM task.t_workspaces_id))),
  NOT EXISTS (SELECT 1 FROM t_tl_tasks_bulk_approve batch LEFT JOIN t_workspaces workspace ON workspace.id = batch.t_workspaces_id WHERE workspace.id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_tokens WHERE type IS NULL OR type NOT IN ('STD', 'OTHER', 'AUTH', 'PW_RESET', 'REG_CONFIRM') OR (type IN ('AUTH', 'PW_RESET', 'REG_CONFIRM') AND (t_rt_tasks_id IS NOT NULL OR parent_id IS NOT NULL OR t_rt_data_id IS NOT NULL OR fork_id IS NOT NULL)) OR (type IN ('STD', 'OTHER') AND (ownership_scope IS DISTINCT FROM 'TENANT' OR organization_id IS NULL))),
  (SELECT rolcanlogin AND NOT rolbypassrls AND NOT rolsuper FROM pg_roles WHERE rolname = {runtime_literal}),
  (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = 't_workspaces'::regclass),
  (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = 't_projects'::regclass),
  EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 't_workspaces'),
  EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 't_projects'),
  NOT EXISTS (SELECT 1 FROM t_models WHERE organization_id IS NULL),
  NOT EXISTS (SELECT 1 FROM t_models GROUP BY organization_id, code HAVING count(*) > 1),
  (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = 't_models'::regclass),
  EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 't_models'),
  (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = 't_models_data'::regclass),
  EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 't_models_data');"""


def _verify_engine_rls(repo_root: Path, connection: PostgresConnection, runtime_username: str) -> None:
    result = run_psql(repo_root, connection, ["-tAc", render_engine_rls_verification_sql(runtime_username)], input_text="")
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise BootstrapError("Engine RLS verification failed" + (f": {_redact(details, connection.password)}" if details else "."))
    values = result.stdout.strip().split("|")
    if len(values) != len(ENGINE_RLS_VERIFICATION_CHECKS):
        raise BootstrapError("Engine RLS verification failed: unexpected verification result.")
    failed_checks = [
        check
        for check, value in zip(ENGINE_RLS_VERIFICATION_CHECKS, values)
        if value.strip() != "t"
    ]
    if failed_checks:
        raise BootstrapError("Engine RLS verification failed: " + "; ".join(failed_checks) + ".")


def render_engine_rls_database_preflight_sql() -> str:
    return f"""DO $$
BEGIN
  IF NOT ({render_engine_rls_database_preflight_predicates_sql()}) THEN
    RAISE EXCEPTION 'Engine database is not an existing initialized Engine database (Liquibase metadata or required schema is missing).';
  END IF;
END $$;"""


def render_engine_rls_database_preflight_predicates_sql() -> str:
    return f"""{render_engine_rls_database_metadata_preflight_predicate_sql()}
    AND {render_engine_rls_database_schema_preflight_predicate_sql()}"""


def render_engine_rls_database_metadata_preflight_predicate_sql() -> str:
    return "to_regclass('public.databasechangelog') IS NOT NULL AND to_regclass('public.databasechangeloglock') IS NOT NULL"


def render_engine_rls_database_schema_preflight_predicate_sql() -> str:
    required_tables = "'databasechangelog', 'databasechangeloglock', 't_workspaces', 't_projects', 't_project_installations', 't_tokens', 't_models', 't_models_data', 't_processes', 't_documents', 't_rt_data'"
    return f"""(SELECT count(*) = 11 FROM pg_class relation JOIN pg_namespace schema ON schema.oid = relation.relnamespace WHERE schema.nspname = 'public' AND relation.relkind IN ('r', 'p') AND relation.relname IN ({required_tables}))
    AND EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'runtime')"""


def render_engine_rls_preflight_predicates_sql(runtime_username: str) -> str:
    runtime_literal = _sql_literal(runtime_username)
    return f"""({render_engine_rls_database_metadata_preflight_predicate_sql()}),
  ({render_engine_rls_database_schema_preflight_predicate_sql()}),
  EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {runtime_literal} AND rolcanlogin AND NOT rolbypassrls AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication),
  has_schema_privilege({runtime_literal}, 'public', 'USAGE')
    AND NOT EXISTS (SELECT 1 FROM pg_class relation JOIN pg_namespace schema ON schema.oid = relation.relnamespace WHERE schema.nspname = 'public' AND CASE WHEN relation.relkind IN ('r', 'p', 'v', 'm') THEN NOT has_table_privilege({runtime_literal}, relation.oid, 'SELECT, INSERT, UPDATE, DELETE') WHEN relation.relkind = 'S' THEN NOT has_sequence_privilege({runtime_literal}, relation.oid, 'USAGE, SELECT, UPDATE') ELSE false END),
  has_schema_privilege({runtime_literal}, 'runtime', 'USAGE')
    AND NOT EXISTS (SELECT 1 FROM pg_class relation JOIN pg_namespace schema ON schema.oid = relation.relnamespace WHERE schema.nspname = 'runtime' AND CASE WHEN relation.relkind IN ('r', 'p', 'v', 'm') THEN NOT has_table_privilege({runtime_literal}, relation.oid, 'SELECT, INSERT, UPDATE, DELETE') WHEN relation.relkind = 'S' THEN NOT has_sequence_privilege({runtime_literal}, relation.oid, 'USAGE, SELECT, UPDATE') ELSE false END)"""


def _verify_engine_rls_database_preflight(repo_root: Path, connection: PostgresConnection) -> None:
    result = run_psql(repo_root, connection, ["-tAc", f"SELECT {render_engine_rls_database_preflight_predicates_sql()}"], input_text="")
    if result.returncode != 0 or result.stdout.strip() != "t":
        details = (result.stderr or result.stdout).strip()
        raise BootstrapError("Engine database preflight failed: existing Liquibase metadata and required Engine tables are required" + (f": {_redact(details, connection.password)}" if details else "."))


def _verify_engine_rls_preflight(repo_root: Path, connection: PostgresConnection, runtime_username: str) -> None:
    role_result = run_psql(
        repo_root,
        connection,
        ["-tAc", f"SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(runtime_username)})"],
        input_text="",
    )
    if role_result.returncode != 0:
        details = (role_result.stderr or role_result.stdout).strip()
        raise BootstrapError("Engine RLS preflight failed" + (f": {_redact(details, connection.password)}" if details else "."))
    if role_result.stdout.strip() != "t":
        raise BootstrapError(
            "Engine RLS preflight failed: Engine runtime role does not exist. "
            "Run aurea db provision-engine-rls before migrating Engine RLS."
        )

    result = run_psql(repo_root, connection, ["-tAc", f"SELECT {render_engine_rls_preflight_predicates_sql(runtime_username)}"], input_text="")
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise BootstrapError("Engine RLS preflight failed" + (f": {_redact(details, connection.password)}" if details else "."))
    values = result.stdout.strip().split("|")
    checks = ENGINE_RLS_VERIFICATION_CHECKS[:5]
    if len(values) != len(checks):
        raise BootstrapError("Engine RLS preflight failed: unexpected verification result.")
    failed_checks = [check for check, value in zip(checks, values) if value.strip() != "t"]
    if failed_checks:
        raise BootstrapError("Engine RLS preflight failed: " + "; ".join(failed_checks) + ".")


def run_installation_migrations_barrier(repo_root: Path = REPO_ROOT) -> int:
    """Wait until every database used by the active installation finished Liquibase."""
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    try:
        env_values = parse_env_file(env_path)
        profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
        target = read_active_target(repo_root)
        if target is None:
            raise BootstrapError("Select an active target before starting installation migrations.")

        services = ["admin", "dashboards"]
        if "bpmn" in profiles or "*" in profiles:
            services.extend(["engine", "modeler"])

        for service in services:
            if service == "engine":
                connection = engine_connection_from_env(env_values)
            else:
                connection = application_liquibase_connection_from_env(env_values, service.upper())
            report_step_message(f"Waiting for {service} Liquibase migrations...")
            wait_for_liquibase_idle(repo_root, connection, f"aurea-{service}", service.title())
    except (BootstrapError, PostgresConfigError) as exc:
        print(f"Error: {exc}")
        return 1

    print("All active Aurea database migrations are complete.")
    return 0


def decode_engine_message_queue_config(value: str) -> str | None:
    """Distinguish a missing row from invalid data and reject ambiguous rows."""
    rows = json.loads(value)
    if not isinstance(rows, list) or len(rows) > 1:
        raise ValueError("Unexpected Engine MESSAGE_QUEUE row count or format.")
    if not rows:
        return None
    if rows[0] is None:
        return ""
    if not isinstance(rows[0], str):
        raise ValueError("Unexpected Engine MESSAGE_QUEUE data format.")
    return rows[0]


def is_engine_message_queue_factory_default(raw_xml: str) -> bool:
    return re.sub(r"\s+", "", raw_xml) in _ENGINE_MESSAGE_QUEUE_FACTORY_VALUES


ENGINE_RABBITMQ_UTF8_QUERY = "uri_encoding=utf-8"


# The legacy SQL initializer must not write an address that requires the new
# Engine decoder. Doctor also checks this option on addresses written by Engine.
def _rabbitmq_requires_utf8_uri(env_values: dict[str, str]) -> bool:
    username = env_values.get("AUREA_RABBITMQ_USERNAME", "aurea") or "aurea"
    password = env_values.get("AUREA_RABBITMQ_PASSWORD", "")
    vhost = env_values.get("AUREA_RABBITMQ_VHOST", "aurea") or "aurea"
    return not username.isascii() or not password.isascii() or "%" in vhost


def engine_message_queue_mismatches(raw_xml: str, env_values: dict[str, str]) -> list[str] | None:
    """Return differing field names only; None means malformed XML or URI."""
    try:
        root = ElementTree.fromstring(raw_xml)
        addresses = root.findall("BootstrapAddress")
        if root.tag != "MessageQueueConfig" or len(addresses) != 1 or not addresses[0].text:
            return None
        parsed = urllib.parse.urlsplit(addresses[0].text)
        if not parsed.scheme or not parsed.hostname:
            return None
        actual = {
            "protocol": parsed.scheme,
            "host": parsed.hostname,
            "port": parsed.port if parsed.port is not None else (5671 if parsed.scheme == "amqps" else 5672),
            "username": urllib.parse.unquote(parsed.username or ""),
            "vhost": urllib.parse.unquote(parsed.path[1:] if parsed.path.startswith("/") else parsed.path),
        }
        password = urllib.parse.unquote(parsed.password or "")
    except (ElementTree.ParseError, ValueError):
        return None
    expected = {
        "protocol": "amqp",
        "host": "aurea-rabbitmq",
        "port": 5672,
        "username": env_values.get("AUREA_RABBITMQ_USERNAME", "aurea") or "aurea",
        "vhost": env_values.get("AUREA_RABBITMQ_VHOST", "aurea") or "aurea",
    }
    expected_password = env_values.get("AUREA_RABBITMQ_PASSWORD", "")
    if not all(value.strip() for value in (expected["username"], expected_password, expected["vhost"])):
        return None
    mismatches = [name for name, value in expected.items() if actual[name] != value]
    if not hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8")):
        mismatches.append("password")
    if _rabbitmq_requires_utf8_uri(env_values) and parsed.query != ENGINE_RABBITMQ_UTF8_QUERY:
        mismatches.append("uri_encoding")
    return mismatches


def _read_engine_message_queue_config(repo_root: Path, connection: PostgresConnection) -> str | None:
    result = run_psql(repo_root, connection, ["-tAc", ENGINE_MESSAGE_QUEUE_CONFIG_QUERY], input_text="")
    if result.returncode:
        # Never print raw output from a query returning credential-bearing XML.
        raise BootstrapError("Could not read Engine MESSAGE_QUEUE configuration.")
    try:
        return decode_engine_message_queue_config(result.stdout)
    except ValueError as exc:
        raise BootstrapError("Engine MESSAGE_QUEUE query returned an invalid or ambiguous result.") from exc


def run_engine_message_queue_config_bootstrap(repo_root: Path = REPO_ROOT, only_if_factory_default: bool = False) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "bpmn" not in profiles and "*" not in profiles:
        print("BPMN profile is not active; skipping Engine message queue configuration bootstrap.")
        return 0

    rabbitmq_password = env_values.get("AUREA_RABBITMQ_PASSWORD", "")
    try:
        connection = engine_connection_from_env(env_values)
        if only_if_factory_default:
            # Install has already passed the migration barrier. The Engine
            # health endpoint is available only after its startup listener.
            report_step_message("Waiting for Engine startup...")
            wait_service(repo_root, "aurea-engine", {}, "service_healthy", time.monotonic() + 900)
        else:
            report_step_message("Waiting for Engine Liquibase migrations...")
            liquibase_state = wait_for_liquibase_idle(repo_root, connection, "aurea-engine", "Engine")
            _wait_for_engine_message_queue_config_schema(repo_root, connection, service_name="aurea-engine", service_label="Engine", liquibase_state=liquibase_state)

        before = _read_engine_message_queue_config(repo_root, connection)
        if before is not None and engine_message_queue_mismatches(before, env_values) == []:
            print("Engine message queue configuration already matches .env.")
            return 0
        if only_if_factory_default and before is not None and not is_engine_message_queue_factory_default(before):
            print("Warning: Existing non-factory Engine MESSAGE_QUEUE configuration differs from .env or is invalid; preserved. Review aurea doctor before changing it explicitly.")
            return 0

        address = render_amqp_uri(env_values)
        xml = render_message_queue_config_xml(address, existing_xml=before if not only_if_factory_default else None)
        report_step_message("Configuring Engine message queue connection...")
        _run_psql(
            repo_root,
            connection,
            render_engine_message_queue_config_sql(xml, only_if_factory_default=only_if_factory_default),
            secrets=[rabbitmq_password],
        )
        after = _read_engine_message_queue_config(repo_root, connection)
        if after is None or engine_message_queue_mismatches(after, env_values) != []:
            raise BootstrapError("Engine MESSAGE_QUEUE configuration did not match .env after initialization. Run aurea doctor before retrying.")
        print("Engine message queue configuration is initialized and verified.")
        if only_if_factory_default:
            report_step_message("Restarting Engine to activate message queue configuration...")
            if _docker_compose(repo_root, ["restart", "aurea-engine"]).returncode:
                raise BootstrapError("Engine configuration was saved, but restart failed. Restart aurea-engine manually before continuing.")
        else:
            print("Restart aurea-engine in a maintenance window to activate the stored configuration.")
    except (BootstrapError, ReadinessError) as exc:
        print(f"Error: {_redact_many(str(exc), [rabbitmq_password])}")
        return 1

    return 0


def run_release_engine_liquibase_lock(repo_root: Path = REPO_ROOT, force: bool = False) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    try:
        connection = engine_connection_from_env(env_values)
        metadata_ready, changelog_exists, lock_exists, metadata_stderr = _read_liquibase_metadata(repo_root, connection)
        if not metadata_ready:
            raise BootstrapError("Engine Liquibase metadata could not be read" + (f": {metadata_stderr}" if metadata_stderr else "."))
        if not changelog_exists:
            print("Engine Liquibase changelog table does not exist yet.")
            return 1
        if not lock_exists:
            print("Engine Liquibase lock table does not exist yet.")
            return 1

        state = _read_liquibase_state_row(repo_root, connection, metadata_stderr)
        if not state.state_query_ready:
            raise BootstrapError("Engine Liquibase lock state could not be read" + (f": {state.stderr}" if state.stderr else "."))

        print("Engine Liquibase lock state:")
        print("  " + _format_liquibase_state(state))
        if not state.locked:
            print("Engine Liquibase lock is already released.")
            return 0

        if not force:
            answer = input("Release Engine Liquibase lock? Type 'yes' to continue: ").strip().lower()
            if answer != "yes":
                print("Lock release cancelled.")
                return 1

        result = run_psql(repo_root, connection, ["-c", LIQUIBASE_RELEASE_LOCK_SQL], input_text="")
        if result.returncode != 0:
            details = (result.stderr or result.stdout).strip()
            raise BootstrapError("Engine Liquibase lock release failed" + (f": {_redact(details, connection.password)}" if details else "."))
    except (PostgresConfigError, BootstrapError) as exc:
        print(f"Error: {exc}")
        return 1

    print("Engine Liquibase lock released.")
    return 0


def run_dashboards_tasks_application_bootstrap(repo_root: Path = REPO_ROOT) -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    env_values = parse_env_file(env_path)
    profiles = parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))
    if "bpmn" not in profiles:
        print("BPMN profile is not active; skipping Dashboards aurea-tasks application bootstrap.")
        return 0

    try:
        connection = dashboards_connection_from_env(env_values)
        report_step_message("Waiting for Dashboards Liquibase migrations...")
        liquibase_state = wait_for_liquibase_idle(repo_root, connection, "aurea-dashboards", "Dashboards")
        _wait_for_dashboards_applications_schema(repo_root, connection, service_name="aurea-dashboards", service_label="Dashboards", liquibase_state=liquibase_state)
        report_step_message(f"Registering Aurea tasks application in Dashboards: {DASHBOARDS_TASKS_APPLICATION_URL}")
        _run_psql(repo_root, connection, render_dashboards_tasks_application_sql())
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("Dashboards aurea-tasks application is initialized.")
    return 0


def run_dashboards_features_application_bootstrap(repo_root: Path = REPO_ROOT) -> int:
    target = read_active_target(repo_root)
    if target is None or not shared_features_target(repo_root):
        print("Features is disabled for this target; skipping Dashboards aurea-features application bootstrap.")
        return 0

    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    try:
        env_values = parse_env_file(env_path)
        if not features_enabled(env_values):
            print("BPMN profile is not active; skipping Features registration.")
            return 0
        connection = dashboards_connection_from_env(env_values)
        report_step_message("Waiting for Dashboards Liquibase migrations...")
        liquibase_state = wait_for_liquibase_idle(repo_root, connection, "aurea-dashboards", "Dashboards")
        _wait_for_dashboards_applications_schema(repo_root, connection, service_name="aurea-dashboards", service_label="Dashboards", liquibase_state=liquibase_state)
        report_step_message("Registering Aurea features application in Dashboards: http://aurea-features:8080")
        _run_psql(repo_root, connection, render_dashboards_features_application_sql())
    except BootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("Dashboards aurea-features application is initialized.")
    return 0


def database_name_from_jdbc_url(value: str) -> str:
    try:
        return parse_jdbc_postgres_url(value).database
    except PostgresConfigError as exc:
        raise BootstrapError(str(exc)) from exc


def application_connection_from_env(env_values: dict[str, str], prefix: str) -> PostgresConnection:
    parsed = _parse_jdbc_url(_required(env_values, "ENGINE_DATABASE_URL" if prefix == "FEATURES" else f"{prefix}_DATABASE_URL"))
    username = _required(env_values, f"{prefix}_DATABASE_USERNAME")
    password = _required(env_values, f"{prefix}_DATABASE_PASSWORD")
    _validate_identifier(parsed.database, "database name")
    _validate_identifier(username, "database username")
    return PostgresConnection(
        host=parsed.host,
        port=int(parsed.port),
        database=parsed.database,
        username=username,
        password=password,
    )


def application_liquibase_connection_from_env(env_values: dict[str, str], prefix: str) -> PostgresConnection:
    connection = application_connection_from_env(env_values, prefix)
    if prefix == "FEATURES":
        return connection
    username = env_values.get(f"{prefix}_LIQUIBASE_USER") or connection.username
    password = env_values.get(f"{prefix}_LIQUIBASE_PASSWORD") or connection.password
    if bool(env_values.get(f"{prefix}_LIQUIBASE_USER")) != bool(env_values.get(f"{prefix}_LIQUIBASE_PASSWORD")):
        raise BootstrapError(f"Incomplete Liquibase database credentials for {prefix.lower()}.")
    _validate_identifier(username, "database username")
    return PostgresConnection(
        host=connection.host,
        port=connection.port,
        database=connection.database,
        username=username,
        password=password,
    )


def database_specs_from_env(
    env_values: dict[str, str],
    services: list[str] | None = None,
    include_keycloak: bool = True,
) -> list[DatabaseSpec]:
    specs = []
    if include_keycloak:
        specs.append(
            DatabaseSpec(
                database=_required(env_values, "KEYCLOAK_DATABASE_NAME"),
                username=_required(env_values, "KEYCLOAK_DATABASE_USERNAME"),
                password=_required(env_values, "KEYCLOAK_DATABASE_PASSWORD"),
                service="keycloak",
            )
        )

    selected_services = services or DATABASE_SERVICES
    for prefix in [service.upper() for service in selected_services if service != "keycloak"]:
        if prefix == "FEATURES":
            continue
        service = prefix.lower()
        specs.append(
            DatabaseSpec(
                database=database_name_from_jdbc_url(_required(env_values, f"{prefix}_DATABASE_URL")),
                username=_required(env_values, f"{prefix}_DATABASE_USERNAME"),
                password=_required(env_values, f"{prefix}_DATABASE_PASSWORD"),
                service=service,
                liquibase_username=env_values.get(f"{prefix}_LIQUIBASE_USER") if service in RLS_DATABASE_SERVICES else None,
                liquibase_password=env_values.get(f"{prefix}_LIQUIBASE_PASSWORD") if service in RLS_DATABASE_SERVICES else None,
                runtime_username=env_values.get("ENGINE_RUNTIME_DATABASE_USERNAME") if service == "engine" else None,
                runtime_password=env_values.get("ENGINE_RUNTIME_DATABASE_PASSWORD") if service == "engine" else None,
            )
        )

    for spec in specs:
        _validate_identifier(spec.database, "database name")
        _validate_identifier(spec.username, "database username")
        if bool(spec.liquibase_username) != bool(spec.liquibase_password):
            raise BootstrapError(f"Incomplete Liquibase database credentials for {spec.service or spec.database}.")
        if spec.liquibase_username:
            _validate_identifier(spec.liquibase_username, "database username")
        if bool(spec.runtime_username) != bool(spec.runtime_password):
            raise BootstrapError(f"Incomplete Engine runtime database credentials for {spec.service or spec.database}.")
        if spec.runtime_username:
            _validate_identifier(spec.runtime_username, "database username")
            if spec.runtime_username == spec.username:
                raise BootstrapError("Engine runtime and owner database users must be different.")

    return specs


def database_specs_from_plan(plan: PostgresPlan) -> list[DatabaseSpec]:
    specs = [
        DatabaseSpec(
            database=service.connection.database,
            username=service.connection.username,
            password=service.connection.password,
            service=service.service,
        )
        for service in plan.service_connections
        if service.service != "features"
    ]
    for spec in specs:
        _validate_identifier(spec.database, "database name")
        _validate_identifier(spec.username, "database username")
        if bool(spec.liquibase_username) != bool(spec.liquibase_password):
            raise BootstrapError(f"Incomplete Liquibase database credentials for {spec.service or spec.database}.")
        if spec.liquibase_username:
            _validate_identifier(spec.liquibase_username, "database username")
    return specs


def keycloak_fdw_spec_from_env(env_values: dict[str, str]) -> KeycloakFdwSpec:
    port = env_values.get("KEYCLOAK_DATABASE_PORT", "5432") or "5432"
    if not port.isdigit():
        raise BootstrapError("KEYCLOAK_DATABASE_PORT must be a port number.")
    spec = KeycloakFdwSpec(
        database=_required(env_values, "KEYCLOAK_DATABASE_NAME"),
        username=_required(env_values, "KEYCLOAK_DATABASE_USERNAME"),
        password=_required(env_values, "KEYCLOAK_DATABASE_PASSWORD"),
        host=_required(env_values, "KEYCLOAK_DATABASE_HOST"),
        port=port,
    )
    _validate_identifier(spec.database, "database name")
    _validate_identifier(spec.username, "database username")
    if not spec.host.strip():
        raise BootstrapError("Required variable KEYCLOAK_DATABASE_HOST is missing or empty.")
    return spec


def keycloak_fdw_spec_from_plan(plan: PostgresPlan) -> KeycloakFdwSpec:
    connection = plan.keycloak_connection.connection
    spec = KeycloakFdwSpec(
        database=connection.database,
        username=connection.username,
        password=connection.password,
        host=connection.host,
        port=str(connection.port),
    )
    _validate_identifier(spec.database, "database name")
    _validate_identifier(spec.username, "database username")
    return spec


def application_fdw_specs_from_env(env_values: dict[str, str], repo_root: Path = REPO_ROOT) -> list[ApplicationFdwSpec]:
    return [
        _application_fdw_spec_from_env(env_values, repo_root, "Admin", "ADMIN", "admin_foreign_schema.sql"),
        _application_fdw_spec_from_env(env_values, repo_root, "Dashboards", "DASHBOARDS", "dashboards_foreign_schema.sql"),
    ]


def application_fdw_specs_from_plan(plan: PostgresPlan, repo_root: Path = REPO_ROOT) -> list[ApplicationFdwSpec]:
    by_service = {service.service: service.connection for service in plan.service_connections}
    return [
        _application_fdw_spec(repo_root, "Admin", by_service["admin"], "admin_foreign_schema.sql"),
        _application_fdw_spec(repo_root, "Dashboards", by_service["dashboards"], "dashboards_foreign_schema.sql"),
    ]


def engine_connection_from_env(env_values: dict[str, str]) -> PostgresConnection:
    parsed = _parse_jdbc_url(_required(env_values, "ENGINE_DATABASE_URL"))
    username = _required(env_values, "ENGINE_DATABASE_USERNAME")
    password = _required(env_values, "ENGINE_DATABASE_PASSWORD")
    _validate_identifier(parsed.database, "database name")
    _validate_identifier(username, "database username")
    return PostgresConnection(
        host=parsed.host,
        port=int(parsed.port),
        database=parsed.database,
        username=username,
        password=password,
    )


def dashboards_connection_from_env(env_values: dict[str, str]) -> PostgresConnection:
    return application_connection_from_env(env_values, "DASHBOARDS")


def render_amqp_uri(env_values: dict[str, str]) -> str:
    username = env_values.get("AUREA_RABBITMQ_USERNAME", "aurea") or "aurea"
    password = _required(env_values, "AUREA_RABBITMQ_PASSWORD")
    vhost = env_values.get("AUREA_RABBITMQ_VHOST", "aurea") or "aurea"
    if not all(value.strip() for value in (username, password, vhost)):
        raise BootstrapError("RabbitMQ username, password and vhost must not be blank.")
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for value in (username, password, vhost) for char in value) or len(vhost.encode("utf-8")) > 255:
        raise BootstrapError("RabbitMQ settings contain control characters or an oversized vhost.")
    if _rabbitmq_requires_utf8_uri(env_values):
        raise BootstrapError("These RabbitMQ credentials or vhost require startup configuration by a supporting Engine. Check its environment and restart or recreate Engine.")
    return (
        "amqp://"
        f"{urllib.parse.quote(username, safe='')}:"
        f"{urllib.parse.quote(password, safe='')}"
        "@aurea-rabbitmq/"
        f"{urllib.parse.quote(vhost, safe='')}"
    )


def render_message_queue_config_xml(bootstrap_address: str, max_pool_records: int = 100, *,
                                    existing_xml: str | None = None) -> str:
    if existing_xml is not None:
        try:
            root = ElementTree.fromstring(existing_xml)
        except ElementTree.ParseError:
            root = None
        if root is not None and root.tag == "MessageQueueConfig":
            addresses = root.findall("BootstrapAddress")
            if len(addresses) == 1:
                addresses[0].text = bootstrap_address
                return ElementTree.tostring(root, encoding="unicode")
    escaped_address = xml.sax.saxutils.escape(bootstrap_address)
    return (
        "<MessageQueueConfig>\n"
        f"  <BootstrapAddress>{escaped_address}</BootstrapAddress>\n"
        f"  <MaxPoolRecords>{max_pool_records}</MaxPoolRecords>\n"
        "</MessageQueueConfig>\n"
    )


def render_bootstrap_sql(specs: list[DatabaseSpec]) -> str:
    statements: list[str] = ["\\set ON_ERROR_STOP on"]
    for spec in specs:
        if spec.service == "features":
            raise BootstrapError("Features is a consumer login, not an owned DatabaseSpec.")
        role_name = _sql_literal(spec.username)
        database_name = _sql_literal(spec.database)
        role_ident = _sql_identifier(spec.username)
        database_ident = _sql_identifier(spec.database)
        password = _sql_literal(spec.password)
        owner_ident = _sql_identifier(spec.liquibase_username) if spec.has_separate_liquibase_role else role_ident
        role_rls_mode = "BYPASSRLS" if spec.service == "engine" else "NOBYPASSRLS"
        create_database = _sql_literal(f"CREATE DATABASE {database_ident} OWNER {owner_ident}")
        statements.extend(
            [
                "DO $$",
                "BEGIN",
                f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role_name}) THEN",
                f"    CREATE ROLE {role_ident} LOGIN;",
                "  END IF;",
                "END",
                "$$;",
                f"ALTER ROLE {role_ident} WITH LOGIN {role_rls_mode} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {password};",
            ]
        )
        if spec.has_runtime_role:
            runtime_name = _sql_literal(spec.runtime_username or "")
            runtime_ident = _sql_identifier(spec.runtime_username or "")
            runtime_password = _sql_literal(spec.runtime_password or "")
            statements.extend(
                [
                    "DO $$",
                    "BEGIN",
                    f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {runtime_name}) THEN",
                    f"    CREATE ROLE {runtime_ident} LOGIN;",
                    "  END IF;",
                    "END",
                    "$$;",
                    f"ALTER ROLE {runtime_ident} WITH LOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {runtime_password};",
                ]
            )
        if spec.has_separate_liquibase_role:
            liquibase_name = _sql_literal(spec.liquibase_username or "")
            liquibase_ident = _sql_identifier(spec.liquibase_username or "")
            liquibase_password = _sql_literal(spec.liquibase_password or "")
            statements.extend(
                [
                    "DO $$",
                    "BEGIN",
                    f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {liquibase_name}) THEN",
                    f"    CREATE ROLE {liquibase_ident} LOGIN;",
                    "  END IF;",
                    "END",
                    "$$;",
                    f"ALTER ROLE {liquibase_ident} WITH LOGIN BYPASSRLS PASSWORD {liquibase_password};",
                ]
            )
        statements.extend(
            [
                f"SELECT {create_database} WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = {database_name})\\gexec",
            ]
        )
        if spec.has_separate_liquibase_role:
            liquibase_ident = _sql_identifier(spec.liquibase_username or "")
            statements.extend([
                f"ALTER DATABASE {database_ident} OWNER TO {liquibase_ident};",
                f"GRANT ALL PRIVILEGES ON DATABASE {database_ident} TO {liquibase_ident};",
                f"GRANT CONNECT, TEMPORARY ON DATABASE {database_ident} TO {role_ident};",
                f"\\connect {database_ident}",
                f"REASSIGN OWNED BY {role_ident} TO {liquibase_ident};",
                render_application_object_owner_sql(spec.liquibase_username or "", schemas=("public", "runtime")),
            ])
            if spec.service != "features":
                statements.extend([
                    f"GRANT USAGE ON SCHEMA public TO {role_ident};",
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role_ident};",
                    f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {role_ident};",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role_ident};",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {role_ident};",
                ])
        else:
            statements.extend(
                [
                    f"ALTER DATABASE {database_ident} OWNER TO {role_ident};",
                    f"GRANT ALL PRIVILEGES ON DATABASE {database_ident} TO {role_ident};",
                ]
            )
        if spec.has_runtime_role:
            runtime_ident = _sql_identifier(spec.runtime_username or "")
            statements.extend(
                [
                    f"GRANT CONNECT, TEMPORARY ON DATABASE {database_ident} TO {runtime_ident};",
                    f"\\connect {database_ident}",
                    f"GRANT USAGE ON SCHEMA public TO {runtime_ident};",
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {runtime_ident};",
                    f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {runtime_ident};",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {role_ident} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {runtime_ident};",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {role_ident} IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {runtime_ident};",
                ]
            )
        if spec.service == "modeler":
            if not spec.has_separate_liquibase_role:
                statements.append(f"\\connect {database_ident}")
            statements.append(render_modeler_large_object_grants_sql(spec.username))
        if spec.service == "dashboards":
            if not spec.has_separate_liquibase_role:
                statements.append(f"\\connect {database_ident}")
            statements.append(render_dashboards_large_object_grants_sql(spec.username))
    return "\n".join(statements) + "\n"


def render_verify_rls_role_sql(spec: DatabaseSpec) -> str:
    if not spec.has_separate_liquibase_role:
        raise BootstrapError(f"Missing Liquibase role for {spec.service or spec.database}.")
    return f"""select
  exists(select 1 from pg_roles where rolname = {_sql_literal(spec.username)} and rolcanlogin and not rolbypassrls and not rolsuper and not rolcreatedb and not rolcreaterole and not rolreplication),
  exists(select 1 from pg_roles where rolname = {_sql_literal(spec.liquibase_username or "")} and rolbypassrls),
  exists(
    select 1
    from pg_database db
    join pg_roles owner on owner.oid = db.datdba
    where db.datname = {_sql_literal(spec.database)}
      and owner.rolname = {_sql_literal(spec.liquibase_username or "")}
  );"""


def render_rls_provisioning_sql(
    specs: list[DatabaseSpec],
    fdw_specs: list[ApplicationFdwSpec] | None = None,
    keycloak_spec: KeycloakFdwSpec | None = None,
) -> str:
    if any(spec.service == "features" for spec in specs):
        raise BootstrapError("Features is a consumer login, not an owned DatabaseSpec.")
    statements: list[str] = [
        "\\set ON_ERROR_STOP on",
        "",
        "-- Aurea RLS role provisioning for existing PostgreSQL environments.",
        "-- Run this script as a PostgreSQL role that can create roles, set BYPASSRLS,",
        "-- change database ownership, and reassign object ownership.",
        "",
    ]

    for spec in specs:
        if not spec.has_separate_liquibase_role:
            continue

        role_name = _sql_literal(spec.username)
        liquibase_name = _sql_literal(spec.liquibase_username or "")
        database_ident = _sql_identifier(spec.database)
        role_ident = _sql_identifier(spec.username)
        liquibase_ident = _sql_identifier(spec.liquibase_username or "")
        liquibase_password = _sql_literal(spec.liquibase_password or "")

        statements.extend([
            f"-- {spec.service or spec.database}: split runtime and Liquibase roles",
            "DO $$",
            "BEGIN",
            f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {role_name}) THEN",
            f"    CREATE ROLE {role_ident} LOGIN;",
            "  END IF;",
            f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {liquibase_name}) THEN",
            f"    CREATE ROLE {liquibase_ident} LOGIN;",
            "  END IF;",
            "END",
            "$$;",
            f"ALTER ROLE {role_ident} WITH LOGIN NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;",
            f"ALTER ROLE {liquibase_ident} WITH LOGIN BYPASSRLS PASSWORD {liquibase_password};",
            f"ALTER DATABASE {database_ident} OWNER TO {liquibase_ident};",
            f"GRANT ALL PRIVILEGES ON DATABASE {database_ident} TO {liquibase_ident};",
            f"GRANT CONNECT, TEMPORARY ON DATABASE {database_ident} TO {role_ident};",
            f"\\connect {database_ident}",
            f"REASSIGN OWNED BY {role_ident} TO {liquibase_ident};",
            render_application_schema_owner_sql(spec.liquibase_username or "", schemas=("public", "runtime", "keycloak")),
            render_application_object_owner_sql(spec.liquibase_username or "", schemas=("public", "runtime", "keycloak")),
        ])
        if spec.service != "features":
            statements.extend([
                f"GRANT USAGE ON SCHEMA public TO {role_ident};",
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role_ident};",
                f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {role_ident};",
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role_ident};",
                f"ALTER DEFAULT PRIVILEGES FOR ROLE {liquibase_ident} IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {role_ident};",
            ])
        statements.append("")
        if spec.service == "modeler":
            statements.insert(-1, render_modeler_large_object_grants_sql(spec.username))
        if spec.service == "dashboards":
            statements.insert(-1, render_dashboards_large_object_grants_sql(spec.username))

    if fdw_specs and keycloak_spec:
        statements.extend(
            [
                "-- Keycloak FDW provisioning for environments without Aurea maintenance credentials.",
                "-- Keycloak must have already created its schema before this section runs.",
                "",
            ]
        )
        for fdw_spec in fdw_specs:
            statements.extend(
                [
                    f"-- {fdw_spec.label}: Keycloak foreign schema",
                    f"\\connect {_sql_identifier(fdw_spec.database)}",
                    render_foreign_schema_sql(fdw_spec, keycloak_spec),
                    "",
                ]
            )

    return "\n".join(statements).rstrip() + "\n"


def render_application_schema_owner_sql(owner: str, schemas: tuple[str, ...]) -> str:
    owner_literal = _sql_literal(owner)
    schema_values = ", ".join(_sql_literal(schema) for schema in schemas)
    return f"""DO $$
DECLARE
  schema record;
  target_owner name := {owner_literal};
BEGIN
  FOR schema IN
    SELECT nspname schema_name
    FROM pg_namespace
    WHERE nspname IN ({schema_values})
  LOOP
    EXECUTE format('ALTER SCHEMA %I OWNER TO %I', schema.schema_name, target_owner);
  END LOOP;
END
$$;"""


def render_application_object_owner_sql(owner: str, schemas: tuple[str, ...]) -> str:
    owner_literal = _sql_literal(owner)
    schema_values = ", ".join(_sql_literal(schema) for schema in schemas)
    return f"""DO $$
DECLARE
  object record;
  target_owner name := {owner_literal};
BEGIN
  FOR object IN
    SELECT namespace.nspname schema_name, class.relname object_name, class.relkind
    FROM pg_class class
    JOIN pg_namespace namespace ON namespace.oid = class.relnamespace
    WHERE namespace.nspname IN ({schema_values})
      AND class.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  LOOP
    IF object.relkind = 'S' THEN
      EXECUTE format('ALTER SEQUENCE %I.%I OWNER TO %I', object.schema_name, object.object_name, target_owner);
    ELSE
      EXECUTE format('ALTER TABLE %I.%I OWNER TO %I', object.schema_name, object.object_name, target_owner);
    END IF;
  END LOOP;

  FOR object IN
    SELECT
      namespace.nspname schema_name,
      proc.proname object_name,
      oidvectortypes(proc.proargtypes) arguments,
      CASE proc.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END object_type
    FROM pg_proc proc
    JOIN pg_namespace namespace ON namespace.oid = proc.pronamespace
    WHERE namespace.nspname IN ({schema_values})
  LOOP
    EXECUTE format('ALTER %s %I.%I(%s) OWNER TO %I', object.object_type, object.schema_name, object.object_name, object.arguments, target_owner);
  END LOOP;
END
$$;"""


def render_modeler_large_object_grants_sql(runtime_role: str) -> str:
    runtime_role_literal = _sql_literal(runtime_role)
    return f"""DO $$
DECLARE
  large_object record;
  target_role name := {runtime_role_literal};
BEGIN
  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'project_files'
      AND column_name = 'file_data'
      AND udt_name = 'oid'
  ) THEN
    FOR large_object IN
      EXECUTE 'SELECT DISTINCT file_data::oid AS oid FROM public.project_files WHERE file_data IS NOT NULL'
    LOOP
      EXECUTE format('GRANT SELECT, UPDATE ON LARGE OBJECT %s TO %I', large_object.oid, target_role);
    END LOOP;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'project_files_aud'
      AND column_name = 'file_data'
      AND udt_name = 'oid'
  ) THEN
    FOR large_object IN
      EXECUTE 'SELECT DISTINCT file_data::oid AS oid FROM public.project_files_aud WHERE file_data IS NOT NULL'
    LOOP
      EXECUTE format('GRANT SELECT, UPDATE ON LARGE OBJECT %s TO %I', large_object.oid, target_role);
    END LOOP;
  END IF;
END
$$;"""


def render_dashboards_large_object_grants_sql(runtime_role: str) -> str:
    runtime_role_literal = _sql_literal(runtime_role)
    return f"""DO $$
DECLARE
  large_object record;
  target_role name := {runtime_role_literal};
BEGIN
  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'wiki_pages_attachments'
      AND column_name = 'file_data'
      AND udt_name = 'oid'
  ) THEN
    FOR large_object IN
      EXECUTE 'SELECT DISTINCT file_data::oid AS oid FROM public.wiki_pages_attachments WHERE file_data IS NOT NULL'
    LOOP
      EXECUTE format('GRANT SELECT, UPDATE ON LARGE OBJECT %s TO %I', large_object.oid, target_role);
    END LOOP;
  END IF;
END
$$;"""


def render_engine_message_queue_config_sql(xml: str, only_if_factory_default: bool = False) -> str:
    xml_literal = _sql_literal(xml)
    factory_default_condition = ""
    if only_if_factory_default:
        factory_values = ", ".join(_sql_literal(value) for value in _ENGINE_MESSAGE_QUEUE_FACTORY_VALUES)
        factory_default_condition = f"\n  and regexp_replace(data, '[[:space:]]+', '', 'g') in ({factory_values})"
    return f"""begin;
update t_config_core
set
    data = {xml_literal},
    date_updated = current_timestamp,
    user_updated = 'SYSTEM',
    entity_version = entity_version + 1
where code = 'MESSAGE_QUEUE'
  and name is null
  and version = 0
  and data is distinct from {xml_literal}{factory_default_condition};

insert into t_config_core (
    id,
    code,
    name,
    data,
    version,
    hidden,
    date_created,
    user_created,
    entity_version
)
select
    nextval('t_config_core_id_seq'),
    'MESSAGE_QUEUE',
    null,
    {xml_literal},
    0,
    'N',
    current_timestamp,
    'SYSTEM',
    0
where not exists (
    select 1
    from t_config_core
    where code = 'MESSAGE_QUEUE'
      and name is null
      and version = 0
);
commit;
"""


def render_dashboards_tasks_application_sql() -> str:
    app_url = DASHBOARDS_TASKS_APPLICATION_URL
    app_id = "2f9c8dc0-7bd3-4e32-9225-b6136e328b79"
    app_name = "aurea-tasks"
    return f"""update applications
set application_url = {_sql_literal(app_url)}
where application_name = {_sql_literal(app_name)};

insert into applications (
    application_id,
    application_name,
    application_url
)
select
    {_sql_literal(app_id)}::uuid,
    {_sql_literal(app_name)},
    {_sql_literal(app_url)}
where not exists (
    select 1
    from applications
    where application_name = {_sql_literal(app_name)}
);
"""


def render_dashboards_features_application_sql(app_url: str = "http://aurea-features:8080") -> str:
    app_id = "8d1176e4-70fd-4cae-9876-9b49b21aa184"
    app_name = "aurea-features"
    return f"""update applications
set application_url = {_sql_literal(app_url)}
where application_name = {_sql_literal(app_name)};

insert into applications (
    application_id,
    application_name,
    application_url
)
select
    {_sql_literal(app_id)}::uuid,
    {_sql_literal(app_name)},
    {_sql_literal(app_url)}
where not exists (
    select 1
    from applications
    where application_name = {_sql_literal(app_name)}
);
"""


def render_engine_function_access_sql() -> str:
    return """SELECT setval(
    't_function_access_id_seq',
    COALESCE((SELECT max(id) FROM t_function_access), 1),
    (SELECT count(*) > 0 FROM t_function_access)
);

insert into t_function_access (
    id,
    code,
    group_code,
    user_created
)
select
    nextval('t_function_access_id_seq') id,
    code,
    'USER' group_code,
    'SYSTEM' user_created
from (
    select f.code
    from t_functions f
    except
    select fa.code
    from t_function_access fa
    where fa.group_code = 'USER'
);
"""


def render_foreign_schema_sql(app_spec: ApplicationFdwSpec, keycloak_spec: KeycloakFdwSpec) -> str:
    target_user = _sql_identifier(app_spec.username)
    runtime_user = _sql_identifier(app_spec.runtime_user)
    role_literals = [_sql_literal(app_spec.username)]
    if app_spec.runtime_user != app_spec.username:
        role_literals.append(_sql_literal(app_spec.runtime_user))
    imported_tables = _foreign_schema_import_tables(app_spec.template, app_spec.label)
    required_table_values = [
        f"    ({_sql_literal(table)}, {index}){',' if index < len(imported_tables) else ''}"
        for index, table in enumerate(imported_tables, start=1)
    ]
    statements = [
        "DO $$",
        "BEGIN",
        "  IF EXISTS (",
        "    SELECT 1 FROM pg_foreign_server server",
        "    JOIN pg_foreign_data_wrapper wrapper ON wrapper.oid = server.srvfdw",
        "    WHERE server.srvname = 'keycloak' AND wrapper.fdwname <> 'postgres_fdw'",
        "  ) THEN",
        "    RAISE EXCEPTION 'Foreign server keycloak must use postgres_fdw; refusing to modify it.';",
        "  END IF;",
        "END;",
        "$$;",
        "",
        "CREATE EXTENSION IF NOT EXISTS postgres_fdw;",
        f"CREATE SCHEMA IF NOT EXISTS keycloak AUTHORIZATION {target_user};",
        f"ALTER SCHEMA keycloak OWNER TO {target_user};",
        f"GRANT USAGE ON SCHEMA keycloak TO {runtime_user};",
        "",
        "DO $$",
        "DECLARE",
        "  option_action text;",
        "  overridden_table record;",
        "BEGIN",
        "  IF NOT EXISTS (SELECT 1 FROM pg_foreign_server WHERE srvname = 'keycloak') THEN",
        "    CREATE SERVER keycloak",
        "      FOREIGN DATA WRAPPER postgres_fdw",
        "      OPTIONS (",
        f"        dbname {_sql_literal(keycloak_spec.database)},",
        f"        host {_sql_literal(keycloak_spec.host)},",
        f"        port {_sql_literal(keycloak_spec.port)},",
        "        use_remote_estimate 'true'",
        "      );",
        "  ELSE",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1 FROM pg_foreign_server server, pg_options_to_table(server.srvoptions) option",
        "      WHERE server.srvname = 'keycloak' AND option.option_name = 'dbname'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        f"    EXECUTE format('ALTER SERVER keycloak OPTIONS (%s dbname %L)', option_action, {_sql_literal(keycloak_spec.database)});",
        "",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1 FROM pg_foreign_server server, pg_options_to_table(server.srvoptions) option",
        "      WHERE server.srvname = 'keycloak' AND option.option_name = 'host'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        f"    EXECUTE format('ALTER SERVER keycloak OPTIONS (%s host %L)', option_action, {_sql_literal(keycloak_spec.host)});",
        "",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1 FROM pg_foreign_server server, pg_options_to_table(server.srvoptions) option",
        "      WHERE server.srvname = 'keycloak' AND option.option_name = 'port'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        f"    EXECUTE format('ALTER SERVER keycloak OPTIONS (%s port %L)', option_action, {_sql_literal(keycloak_spec.port)});",
        "",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1 FROM pg_foreign_server server, pg_options_to_table(server.srvoptions) option",
        "      WHERE server.srvname = 'keycloak' AND option.option_name = 'use_remote_estimate'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        "    EXECUTE format('ALTER SERVER keycloak OPTIONS (%s use_remote_estimate %L)', option_action, 'true');",
        "  END IF;",
        "",
        "  FOR overridden_table IN",
        "    SELECT namespace.nspname, class.relname",
        "    FROM pg_foreign_table foreign_table",
        "    JOIN pg_foreign_server server ON server.oid = foreign_table.ftserver",
        "    JOIN pg_class class ON class.oid = foreign_table.ftrelid",
        "    JOIN pg_namespace namespace ON namespace.oid = class.relnamespace",
        "    CROSS JOIN LATERAL pg_options_to_table(foreign_table.ftoptions) option",
        "    WHERE server.srvname = 'keycloak'",
        "      AND CASE WHEN option.option_name = 'use_remote_estimate' THEN NOT option.option_value::boolean ELSE false END",
        "  LOOP",
        "    RAISE WARNING 'Foreign table % overrides server keycloak use_remote_estimate=true with false; preserving table option.',",
        "      format('%I.%I', overridden_table.nspname, overridden_table.relname);",
        "  END LOOP;",
        "END;",
        "$$;",
        "",
        "DO $$",
        "DECLARE",
        "  target_servers name[];",
        "  target_server name;",
        f"  target_roles name[] := ARRAY[{', '.join(role_literals)}]::name[];",
        "  target_role name;",
        "  option_action text;",
        "BEGIN",
        "  SELECT array_agg(DISTINCT server.srvname ORDER BY server.srvname)",
        "  INTO target_servers",
        "  FROM pg_foreign_server server",
        "  WHERE server.srvname = 'keycloak'",
        "     OR EXISTS (",
        "       SELECT 1",
        "       FROM pg_foreign_table foreign_table",
        "       JOIN pg_class class ON class.oid = foreign_table.ftrelid",
        "       JOIN pg_namespace namespace ON namespace.oid = class.relnamespace",
        "       WHERE foreign_table.ftserver = server.oid",
        "         AND namespace.nspname = 'keycloak'",
        "     );",
        "  IF target_servers IS NULL THEN",
        "    target_servers := ARRAY['keycloak']::name[];",
        "  END IF;",
        "",
        "  FOREACH target_server IN ARRAY target_servers LOOP",
        "  FOREACH target_role IN ARRAY target_roles LOOP",
        "  IF NOT EXISTS (SELECT 1 FROM pg_user_mappings WHERE srvname = target_server AND usename = target_role) THEN",
        f"    EXECUTE format('CREATE USER MAPPING FOR %I SERVER %I OPTIONS (user %L, password %L)', target_role, target_server, {_sql_literal(keycloak_spec.username)}, {_sql_literal(keycloak_spec.password)});",
        "  ELSE",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1",
        "      FROM pg_user_mapping mapping",
        "      JOIN pg_foreign_server server ON server.oid = mapping.umserver",
        "      JOIN pg_roles role ON role.oid = mapping.umuser",
        "      CROSS JOIN LATERAL pg_options_to_table(mapping.umoptions) option",
        "      WHERE server.srvname = target_server AND role.rolname = target_role AND option.option_name = 'user'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        f"    EXECUTE format('ALTER USER MAPPING FOR %I SERVER %I OPTIONS (%s user %L)', target_role, target_server, option_action, {_sql_literal(keycloak_spec.username)});",
        "",
        "    SELECT CASE WHEN EXISTS (",
        "      SELECT 1",
        "      FROM pg_user_mapping mapping",
        "      JOIN pg_foreign_server server ON server.oid = mapping.umserver",
        "      JOIN pg_roles role ON role.oid = mapping.umuser",
        "      CROSS JOIN LATERAL pg_options_to_table(mapping.umoptions) option",
        "      WHERE server.srvname = target_server AND role.rolname = target_role AND option.option_name = 'password'",
        "    ) THEN 'SET' ELSE 'ADD' END INTO option_action;",
        f"    EXECUTE format('ALTER USER MAPPING FOR %I SERVER %I OPTIONS (%s password %L)', target_role, target_server, option_action, {_sql_literal(keycloak_spec.password)});",
        "  END IF;",
        "  END LOOP;",
        "  END LOOP;",
        "END;",
        "$$;",
        "",
        "DO $$",
        "DECLARE",
        "  target_server record;",
        "BEGIN",
        "  FOR target_server IN",
        "    SELECT DISTINCT server.srvname",
        "    FROM pg_foreign_server server",
        "    WHERE server.srvname = 'keycloak'",
        "       OR EXISTS (",
        "         SELECT 1",
        "         FROM pg_foreign_table foreign_table",
        "         JOIN pg_class class ON class.oid = foreign_table.ftrelid",
        "         JOIN pg_namespace namespace ON namespace.oid = class.relnamespace",
        "         WHERE foreign_table.ftserver = server.oid",
        "           AND namespace.nspname = 'keycloak'",
        "       )",
        "  LOOP",
        f"    EXECUTE format('GRANT USAGE ON FOREIGN SERVER %I TO {target_user}', target_server.srvname);",
        f"    EXECUTE format('GRANT USAGE ON FOREIGN SERVER %I TO {runtime_user}', target_server.srvname);",
        "  END LOOP;",
        "END;",
        "$$;",
        "",
        f"SET ROLE {target_user};",
        "",
        "DO $$",
        "DECLARE",
        "  missing_tables text[];",
        "BEGIN",
        "  WITH required_tables(table_name, ordinal) AS (",
        "    VALUES",
        *required_table_values,
        "  )",
        "  SELECT array_agg(required_tables.table_name ORDER BY required_tables.ordinal)",
        "  INTO missing_tables",
        "  FROM required_tables",
        "  WHERE NOT EXISTS (",
        "    SELECT 1",
        "    FROM pg_foreign_table foreign_table",
        "    JOIN pg_class class ON class.oid = foreign_table.ftrelid",
        "    JOIN pg_namespace namespace ON namespace.oid = class.relnamespace",
        "    WHERE namespace.nspname = 'keycloak' AND class.relname = required_tables.table_name",
        "  );",
        "",
        "  IF array_length(missing_tables, 1) IS NOT NULL THEN",
        "    EXECUTE format(",
        "      'IMPORT FOREIGN SCHEMA public LIMIT TO (%s) FROM SERVER keycloak INTO keycloak',",
        "      (SELECT string_agg(format('%I', missing_table), ', ') FROM unnest(missing_tables) AS missing_table)",
        "    );",
        "  END IF;",
        "END;",
        "$$;",
        "",
        "RESET ROLE;",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA keycloak TO {runtime_user};",
    ]
    sql = "\n".join(statements) + "\n"
    if re.search(r"CHANGE_[A-Za-z0-9_]+_CHANGE", sql):
        raise BootstrapError(f"Unrendered placeholder left in {app_spec.label} FDW SQL.")
    return sql


def _foreign_schema_import_tables(template: str, label: str) -> list[str]:
    match = re.search(r"IMPORT\s+FOREIGN\s+SCHEMA\s+public\s+LIMIT\s+TO\s*\((.*?)\)\s*FROM\s+SERVER", template, re.IGNORECASE | re.DOTALL)
    if not match:
        raise BootstrapError(f"Cannot find IMPORT FOREIGN SCHEMA table list in {label} FDW SQL template.")
    tables = [table.strip() for table in match.group(1).replace("\r", "").replace("\n", " ").split(",")]
    tables = [table for table in tables if table]
    if not tables:
        raise BootstrapError(f"Empty IMPORT FOREIGN SCHEMA table list in {label} FDW SQL template.")
    for table in tables:
        _validate_identifier(table, "foreign table name")
    return tables


def keycloak_schema_ready(repo_root: Path, admin_connection: PostgresConnection, keycloak_database: str) -> bool:
    connection = PostgresConnection(
        host=admin_connection.host,
        port=admin_connection.port,
        database=keycloak_database,
        username=admin_connection.username,
        password=admin_connection.password,
    )
    result = run_psql(
        repo_root,
        connection,
        ["-tAc", "SELECT to_regclass('public.realm') IS NOT NULL OR to_regclass('public.user_entity') IS NOT NULL"],
        input_text="",
    )
    if result.returncode != 0:
        return False
    return result.stdout.strip().lower() in {"t", "true"}


def wait_for_liquibase_idle(
    repo_root: Path,
    connection: PostgresConnection,
    service_name: str,
    service_label: str,
    timeout_seconds: int = 1800,
    interval_seconds: int = 5,
    quiet_seconds: int = 20,
    stale_lock_seconds: int = LIQUIBASE_STALE_LOCK_SECONDS,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    last_state: LiquibaseState | None = None
    last_progress_marker: tuple[int | None, int | None, str | None] | None = None
    locked_marker: tuple[int | None, int | None, str | None] | None = None
    locked_since: float | None = None
    quiet_since: float | None = None
    last_message_at = -float("inf")

    while True:
        now = time.monotonic()
        state = _read_liquibase_state(repo_root, connection)
        last_state = state

        if not state.metadata_ready:
            if now - last_message_at >= max(interval_seconds, 1):
                report_step_message(f"Waiting for {service_name} Liquibase metadata...")
                last_message_at = now
        elif not state.state_query_ready:
            quiet_since = None
            if now - last_message_at >= max(interval_seconds, 1):
                report_step_message(f"Waiting for {service_name} Liquibase state ({_format_liquibase_state(state)})...")
                last_message_at = now
        elif state.locked:
            quiet_since = None
            marker = state.progress_marker
            last_progress_marker = marker
            if marker != locked_marker:
                locked_marker = marker
                locked_since = now
            elif locked_since is None:
                locked_since = now
            elif stale_lock_seconds > 0 and now - locked_since >= stale_lock_seconds:
                raise BootstrapError(_liquibase_stale_lock_message(service_name, service_label, state, stale_lock_seconds))
            if now - last_message_at >= max(interval_seconds, 1):
                report_step_message(f"Waiting for {service_name} Liquibase migrations to finish... {_format_liquibase_progress_status(state)}")
                last_message_at = now
        else:
            marker = state.progress_marker
            if marker != last_progress_marker:
                last_progress_marker = marker
                quiet_since = now
                if quiet_seconds <= 0:
                    return _format_liquibase_state(state)
                if now - last_message_at >= max(interval_seconds, 1):
                    report_step_message(f"Waiting for {service_name} Liquibase to stay idle... {_format_liquibase_progress_status(state)}")
                    last_message_at = now
            elif quiet_since is None:
                quiet_since = now
                if quiet_seconds <= 0:
                    return _format_liquibase_state(state)
            elif now - quiet_since >= quiet_seconds:
                return _format_liquibase_state(state)

        if now >= deadline:
            raise BootstrapError(_liquibase_timeout_message(service_name, service_label, last_state))
        time.sleep(interval_seconds)


def _read_liquibase_state(repo_root: Path, connection: PostgresConnection) -> LiquibaseState:
    metadata_ready, changelog_exists, lock_exists, metadata_stderr = _read_liquibase_metadata(repo_root, connection)
    if not metadata_ready:
        return LiquibaseState(metadata_ready=False, stderr=metadata_stderr)
    if not changelog_exists or not lock_exists:
        return LiquibaseState(metadata_ready=False, stderr=metadata_stderr)
    return _read_liquibase_state_row(repo_root, connection, metadata_stderr)


def _read_liquibase_metadata(repo_root: Path, connection: PostgresConnection) -> tuple[bool, bool, bool, str]:
    metadata_result = run_psql(repo_root, connection, ["-At", "-F", "|", "-c", LIQUIBASE_METADATA_SQL], input_text="")
    metadata_stderr = _redact(metadata_result.stderr.strip(), connection.password)
    if metadata_result.returncode != 0:
        return (False, False, False, metadata_stderr)
    metadata_line = metadata_result.stdout.strip().splitlines()[0] if metadata_result.stdout.strip() else ""
    metadata = metadata_line.split("|")
    if len(metadata) < 2:
        return (True, False, False, metadata_stderr)
    return (True, metadata[0].lower() in {"t", "true"}, metadata[1].lower() in {"t", "true"}, metadata_stderr)


def _read_liquibase_state_row(repo_root: Path, connection: PostgresConnection, metadata_stderr: str = "") -> LiquibaseState:
    state_result = run_psql(repo_root, connection, ["-At", "-F", "|", "-c", LIQUIBASE_STATE_SQL], input_text="")
    state_stderr = _redact(state_result.stderr.strip(), connection.password)
    if state_result.returncode != 0:
        return LiquibaseState(metadata_ready=True, state_query_ready=False, stderr=state_stderr or metadata_stderr)
    line = state_result.stdout.strip().splitlines()[0] if state_result.stdout.strip() else ""
    locked, changeset_count, max_order_executed, last_changeset_at = (line.split("|") + ["", "", "", ""])[:4]
    return LiquibaseState(
        metadata_ready=True,
        state_query_ready=True,
        locked=locked.lower() in {"t", "true"},
        changeset_count=_parse_optional_int(changeset_count),
        max_order_executed=_parse_optional_int(max_order_executed),
        last_changeset_at=last_changeset_at or None,
        stderr=state_stderr or metadata_stderr,
    )


def _parse_optional_int(value: str) -> int | None:
    return int(value) if value.isdigit() else None


def _parse_verify_rls_role_result(value: str) -> tuple[bool, bool, bool]:
    line = value.strip().splitlines()[0] if value.strip() else ""
    parts = (line.split("|") + ["", "", ""])[:3]
    return (
        parts[0].strip().lower() in {"t", "true"},
        parts[1].strip().lower() in {"t", "true"},
        parts[2].strip().lower() in {"t", "true"},
    )


def _format_liquibase_progress_status(state: LiquibaseState) -> str:
    parts = []
    if state.locked:
        parts.append("lock active")
    if state.max_order_executed is not None:
        changeset = f"last changeset: {state.max_order_executed}"
    elif state.changeset_count is not None:
        changeset = f"changesets: {state.changeset_count}"
    else:
        changeset = ""
    if state.last_changeset_at:
        changeset = (changeset + " " if changeset else "") + "at " + _format_liquibase_timestamp(state.last_changeset_at)
    if changeset:
        parts.append(changeset)
    return ", ".join(parts) if parts else "waiting for changesets"


def _format_liquibase_timestamp(value: str) -> str:
    timestamp = value.split("+", 1)[0].strip()
    if "." in timestamp:
        timestamp = timestamp.split(".", 1)[0]
    return timestamp


def _format_liquibase_state(state: LiquibaseState | None) -> str:
    if state is None:
        return "metadata_ready=False"
    return (
        f"metadata_ready={state.metadata_ready}, state_query_ready={state.state_query_ready}, locked={state.locked}, "
        f"changeset_count={state.changeset_count}, max_order_executed={state.max_order_executed}, "
        f"last_changeset_at={state.last_changeset_at}"
    )


def _liquibase_stale_lock_message(service_name: str, service_label: str, state: LiquibaseState, stale_lock_seconds: int) -> str:
    minutes = max(1, stale_lock_seconds // 60)
    lines = [
        f"{service_label} Liquibase lock looks stale; no migration progress was detected for {minutes} minutes.",
        f"Service: {service_name}",
        "Last Liquibase state: " + _format_liquibase_state(state),
    ]
    if state.stderr:
        lines.append("Last psql stderr: " + state.stderr)
    lines.extend([
        "Check service logs before releasing the lock:",
        f"  docker compose logs {service_name} --tail 200",
        "If the service is not actively running migrations, release the Engine lock with:",
        "  aurea db release-liquibase-lock engine",
    ])
    return "\n".join(lines)


def _liquibase_timeout_message(service_name: str, service_label: str, state: LiquibaseState | None) -> str:
    lines = [
        f"{service_label} Liquibase migrations did not become idle in time.",
        f"Service: {service_name}",
        "Last Liquibase state: " + _format_liquibase_state(state),
    ]
    if state and state.stderr:
        lines.append("Last psql stderr: " + state.stderr)
    lines.extend([
        "Check service status and logs:",
        f"  docker compose ps {service_name}",
        f"  docker compose logs {service_name} --tail 200",
    ])
    return "\n".join(lines)


def _wait_for_engine_function_access_schema(
    repo_root: Path,
    connection: PostgresConnection,
    timeout_seconds: int = 120,
    interval_seconds: int = 2,
    service_name: str = "aurea-engine",
    service_label: str = "Engine",
    liquibase_state: str | None = None,
) -> None:
    query = (
        "select "
        "to_regclass('public.t_functions') is not null "
        "and to_regclass('public.t_function_access') is not null "
        "and to_regclass('public.t_function_access_id_seq') is not null;"
    )
    deadline = time.monotonic() + timeout_seconds
    last_result = None
    while True:
        result = run_psql(repo_root, connection, ["-tAc", query], input_text="")
        last_result = result
        if result.returncode == 0 and result.stdout.strip().lower() in {"t", "true"}:
            return
        if time.monotonic() >= deadline:
            raise BootstrapError(
                _schema_not_ready_message(
                    "Engine function access schema is not ready after Liquibase became idle.",
                    service_name,
                    service_label,
                    last_result,
                    connection.password,
                    liquibase_state,
                )
            )
        time.sleep(interval_seconds)


def _wait_for_engine_message_queue_config_schema(
    repo_root: Path,
    connection: PostgresConnection,
    timeout_seconds: int = 120,
    interval_seconds: int = 2,
    service_name: str = "aurea-engine",
    service_label: str = "Engine",
    liquibase_state: str | None = None,
) -> None:
    query = (
        "select "
        "to_regclass('public.t_config_core') is not null "
        "and to_regclass('public.t_config_core_id_seq') is not null;"
    )
    deadline = time.monotonic() + timeout_seconds
    last_result = None
    while True:
        result = run_psql(repo_root, connection, ["-tAc", query], input_text="")
        last_result = result
        if result.returncode == 0 and result.stdout.strip().lower() in {"t", "true"}:
            return
        if time.monotonic() >= deadline:
            raise BootstrapError(
                _schema_not_ready_message(
                    "Engine message queue configuration schema is not ready after Liquibase became idle.",
                    service_name,
                    service_label,
                    last_result,
                    connection.password,
                    liquibase_state,
                )
            )
        time.sleep(interval_seconds)


def _wait_for_dashboards_applications_schema(
    repo_root: Path,
    connection: PostgresConnection,
    timeout_seconds: int = 120,
    interval_seconds: int = 2,
    service_name: str = "aurea-dashboards",
    service_label: str = "Dashboards",
    liquibase_state: str | None = None,
) -> None:
    query = "select to_regclass('public.applications') is not null;"
    deadline = time.monotonic() + timeout_seconds
    last_result = None
    while True:
        result = run_psql(repo_root, connection, ["-tAc", query], input_text="")
        last_result = result
        if result.returncode == 0 and result.stdout.strip().lower() in {"t", "true"}:
            return
        if time.monotonic() >= deadline:
            raise BootstrapError(
                _schema_not_ready_message(
                    "Dashboards applications schema is not ready after Liquibase became idle.",
                    service_name,
                    service_label,
                    last_result,
                    connection.password,
                    liquibase_state,
                )
            )
        time.sleep(interval_seconds)


def _schema_not_ready_message(
    summary: str,
    service_name: str,
    service_label: str,
    result: subprocess.CompletedProcess[str] | None,
    password: str,
    liquibase_state: str | None = None,
) -> str:
    lines = [
        summary,
        f"Service: {service_name}",
        f"Database label: {service_label}",
    ]
    if result is not None:
        details = (result.stderr or result.stdout).strip()
        if details:
            lines.append("Last psql output: " + _redact(details, password))
    if liquibase_state:
        lines.append("Last Liquibase state: " + liquibase_state)
    lines.extend([
        "Check service status and logs:",
        f"  docker compose ps {service_name}",
        f"  docker compose logs {service_name} --tail 200",
    ])
    return "\n".join(lines)


def _required(env_values: dict[str, str], name: str) -> str:
    value = env_values.get(name, "")
    if not value:
        raise BootstrapError(f"Required variable {name} is missing or empty.")
    return value


def _set_or_append_env_value(env_path: Path, env_values: dict[str, str], section: str, name: str, value: str) -> None:
    if name in env_values:
        update_env_value(env_path, name, value)
    else:
        append_env_value(env_path, section, name, value)
    env_values[name] = value


def _application_fdw_spec_from_env(
    env_values: dict[str, str], repo_root: Path, label: str, prefix: str, template_name: str
) -> ApplicationFdwSpec:
    runtime_connection = application_connection_from_env(env_values, prefix)
    owner_connection = application_liquibase_connection_from_env(env_values, prefix)
    return _application_fdw_spec(
        repo_root,
        label,
        owner_connection,
        template_name,
        runtime_connection=runtime_connection,
    )


def _application_fdw_spec(repo_root: Path, label: str, connection: PostgresConnection, template_name: str, runtime_connection: PostgresConnection | None = None) -> ApplicationFdwSpec:
    _validate_identifier(connection.database, "database name")
    _validate_identifier(connection.username, "database username")
    if runtime_connection is not None:
        _validate_identifier(runtime_connection.username, "database username")
    template_path = repo_root / "install" / template_name
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BootstrapError(f"Cannot read FDW SQL template {template_path}: {exc}") from exc
    return ApplicationFdwSpec(
        label=label,
        template=template,
        database=connection.database,
        username=connection.username,
        password=connection.password,
        runtime_username=runtime_connection.username if runtime_connection else None,
        runtime_password=runtime_connection.password if runtime_connection else None,
    )


def _parse_jdbc_url(value: str):
    try:
        return parse_jdbc_postgres_url(value)
    except PostgresConfigError as exc:
        raise BootstrapError(str(exc)) from exc


def _print_keycloak_schema_not_ready() -> None:
    print("Keycloak schema is not ready yet.")
    print("Start Keycloak first:")
    print("  aurea up aurea-keycloak")
    print("Then run:")
    print("  aurea db configure-fdw")


def _validate_identifier(value: str, label: str) -> None:
    if not VALID_IDENTIFIER.match(value):
        raise BootstrapError(f"Unsupported {label}: {value}. Allowed characters: letters, digits, underscore, dash.")


def _sql_identifier(value: str) -> str:
    _validate_identifier(value, "identifier")
    return '"' + value.replace('"', '""') + '"'


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _valid_admin_password(value: str) -> bool:
    return bool(value and value != ADMIN_PASSWORD_FALLBACK)


def _managed_postgres_status(repo_root: Path) -> str | None:
    result = _docker_compose(repo_root, ["ps", "--all", "--format", "{{.Service}}\t{{.State}}\t{{.Status}}"])
    if result.returncode != 0:
        raise BootstrapError(_docker_compose_failure_message(result))
    for line in result.stdout.splitlines():
        service, state, status = (line.split("\t") + ["", "", ""])[:3]
        if service.strip() == MANAGED_POSTGRES_SERVICE:
            return (status or state).strip()
    return None


def _managed_postgres_ready(status: str) -> bool:
    normalized = status.lower()
    if "unhealthy" in normalized or "health: starting" in normalized:
        return False
    return normalized.startswith("running") or normalized.startswith("up")


def _managed_postgres_starting(status: str) -> bool:
    return "health: starting" in status.lower()


def _wait_for_managed_postgres_container_ready(repo_root: Path, timeout_seconds: int = 90, interval_seconds: int = 2) -> str | None:
    status = _managed_postgres_status(repo_root)
    if status is None or _managed_postgres_ready(status) or not _managed_postgres_starting(status):
        return status

    print("Waiting for managed PostgreSQL to become healthy...")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        time.sleep(interval_seconds)
        status = _managed_postgres_status(repo_root)
        if status is None or _managed_postgres_ready(status) or not _managed_postgres_starting(status):
            return status
    return status


def _managed_connection(admin_password: str, admin_username: str = "postgres") -> PostgresConnection:
    return PostgresConnection(
        host=MANAGED_POSTGRES_SERVICE,
        port=5432,
        database="postgres",
        username=admin_username or "postgres",
        password=admin_password,
    )


def _wait_for_postgres(repo_root: Path, connection: PostgresConnection) -> None:
    from .docker_images import classify_docker_error, docker_failure_details

    for _attempt in range(30):
        result = run_psql(repo_root, connection, ["-c", "SELECT 1"], input_text="")
        if result.returncode == 0:
            return
        details = _redact((result.stderr or result.stdout).strip(), connection.password)
        category = classify_docker_error(details, result.returncode)
        if category:
            raise BootstrapError("\n".join(docker_failure_details(details, category)))
        transient = any(text in details.lower() for text in (
            "connection refused", "timeout expired", "connection timed out",
            "database system is starting up", "database system is shutting down",
            "cannot connect now", "server closed the connection unexpectedly",
        ))
        if not transient:
            raise BootstrapError("PostgreSQL readiness check failed: " + (details or f"exit code {result.returncode}"))
        if _attempt < 29:
            time.sleep(2)
    raise BootstrapError("PostgreSQL did not become ready in time. Last error: " + details)


def _check_postgres_version(repo_root: Path, connection: PostgresConnection) -> None:
    result = run_psql(repo_root, connection, ["-tAc", "SHOW server_version_num"], input_text="")
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise BootstrapError("PostgreSQL version check failed" + (f": {_redact(details, connection.password)}" if details else "."))
    raw_version = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    if not raw_version.isdigit():
        raise BootstrapError(f"PostgreSQL version check returned an unsupported value: {raw_version}")
    if int(raw_version) < MIN_POSTGRES_VERSION_NUM:
        raise BootstrapError("PostgreSQL 16 or newer is required.")


def _run_psql(repo_root: Path, connection: PostgresConnection, sql: str, secrets: list[str] | None = None) -> None:
    result = run_psql(repo_root, connection, ["-f", "-"], input_text=sql)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        if details:
            raise BootstrapError("psql bootstrap failed: " + _redact_many(details, [connection.password, *(secrets or [])]))
        raise BootstrapError("psql bootstrap failed.")


def is_local_only_client(client: dict) -> bool:
    return client.get("pull_policy") == "never" and client.get("build") is None and bool(client.get("image"))


def run_psql(repo_root: Path, connection: PostgresConnection, args: list[str], input_text: str, *, allow_pull: bool = True) -> subprocess.CompletedProcess[str]:
    command = [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "-e",
        f"PGHOST={connection.host}",
        "-e",
        f"PGPORT={connection.port}",
        "-e",
        f"PGDATABASE={connection.database}",
        "-e",
        f"PGUSER={connection.username}",
        "-e",
        "PGPASSWORD",
        "-e",
        "PGCONNECT_TIMEOUT=10",
        POSTGRES_CLIENT_SERVICE,
        "-w",
        "-v",
        "ON_ERROR_STOP=1",
        *args,
    ]
    env = os.environ.copy()
    env["PGPASSWORD"] = connection.password
    if not allow_pull:
        # Validate the effective tools service, including user overrides. Never
        # rewrite configuration or override an unsafe policy during diagnostics.
        config = _docker_compose(repo_root, ["--profile", "*", "config", "--format", "json"])
        if config.returncode:
            return config
        try:
            model = json.loads(config.stdout)
            client = model["services"][POSTGRES_CLIENT_SERVICE]
            safe = is_local_only_client(client)
        except ValueError:
            return subprocess.CompletedProcess([], 1, "", "Could not parse PostgreSQL client Compose configuration as JSON.")
        except (KeyError, TypeError):
            return subprocess.CompletedProcess([], 1, "", f"PostgreSQL client service {POSTGRES_CLIENT_SERVICE} is missing or invalid in Compose configuration, including inactive profiles.")
        if not safe:
            return subprocess.CompletedProcess([], 1, "", "PostgreSQL diagnostic client configuration is unsafe. "
                "Required: pull_policy: never, an image, and no build for aurea-postgresql-client. "
                "Refresh the target with aurea target refresh and check Compose overrides, then rerun aurea doctor. "
                "No client was started and no image was downloaded.")
    return _docker_compose(repo_root, command, input_text=input_text, env=env)


def _docker_compose(repo_root: Path, args: list[str], input_text: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", "compose", *args],
            cwd=repo_root,
            env=env,
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise BootstrapError("Docker CLI is not available. Run aurea doctor for diagnostics.") from exc
    except OSError as exc:
        raise BootstrapError(f"Docker Compose could not be started: {exc}. Run aurea doctor for diagnostics.") from exc


def _redact(value: str, secret: str) -> str:
    return redact(value, [secret])


def _redact_many(value: str, secrets: list[str]) -> str:
    return redact(value, secrets)


def _docker_compose_failure_message(result: subprocess.CompletedProcess[str]) -> str:
    details = (result.stderr or result.stdout).strip()
    if details:
        return "Docker Compose command failed. Run aurea doctor for diagnostics. " + details.splitlines()[0]
    return "Docker Compose command failed. Run aurea doctor for diagnostics."
