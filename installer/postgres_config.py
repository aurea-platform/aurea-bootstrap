from __future__ import annotations

import re
from dataclasses import dataclass


DATABASE_SERVICES = ["admin", "dashboards", "engine", "features", "keycloak", "modeler"]
OWNED_DATABASE_SERVICES = [service for service in DATABASE_SERVICES if service != "features"]
JDBC_URL_SERVICES = [service for service in OWNED_DATABASE_SERVICES if service != "keycloak"]
RLS_DATABASE_SERVICES = ("admin", "dashboards", "modeler")
MANAGED_POSTGRES_SERVICE = "aurea-postgresql"
JDBC_POSTGRESQL = re.compile(r"^jdbc:postgresql://([^/:?]+)(?::([0-9]+))?/([^?]+)(?:\?.*)?$")


@dataclass(frozen=True)
class JdbcPostgresUrl:
    host: str
    port: str
    database: str


@dataclass(frozen=True)
class PostgresConnection:
    host: str
    port: int
    database: str
    username: str
    password: str

    @property
    def user(self) -> str:
        return self.username


@dataclass(frozen=True)
class ServiceDatabaseConnection:
    service: str
    connection: PostgresConnection
    jdbc_url: str | None = None


@dataclass(frozen=True)
class PostgresPlan:
    compose_managed: bool
    admin_connection: PostgresConnection | None
    service_connections: list[ServiceDatabaseConnection]
    keycloak_connection: ServiceDatabaseConnection


class PostgresConfigError(Exception):
    pass


def parse_jdbc_postgres_url(value: str) -> JdbcPostgresUrl:
    match = JDBC_POSTGRESQL.match(value.strip())
    if not match:
        raise PostgresConfigError(f"Unsupported JDBC PostgreSQL URL: {value}")
    host = match.group(1).strip()
    port = (match.group(2) or "5432").strip()
    database = match.group(3).strip()
    if not host:
        raise PostgresConfigError(f"JDBC PostgreSQL URL has empty host: {value}")
    if not port.isdigit():
        raise PostgresConfigError(f"JDBC PostgreSQL URL has invalid port: {value}")
    if not database:
        raise PostgresConfigError(f"JDBC PostgreSQL URL has empty database name: {value}")
    return JdbcPostgresUrl(host=host, port=port, database=database)


def parse_compose_profiles(value: str) -> set[str]:
    return {profile.strip() for profile in value.split(",") if profile.strip()}


def bpmn_enabled(values: dict[str, str]) -> bool:
    return "bpmn" in parse_compose_profiles(values.get("COMPOSE_PROFILES", ""))


def database_url_variable(prefix: str) -> str:
    return "ENGINE_DATABASE_URL" if prefix == "FEATURES" else f"{prefix}_DATABASE_URL"


def has_compose_managed_postgres(env_values: dict[str, str]) -> bool:
    return "database" in parse_compose_profiles(env_values.get("COMPOSE_PROFILES", ""))


def managed_admin_connection_from_env(env_values: dict[str, str]) -> PostgresConnection | None:
    if not has_compose_managed_postgres(env_values):
        return None
    password = _required(env_values, "AUREA_POSTGRESQL_ADMIN_PASSWORD")
    return PostgresConnection(
        host=MANAGED_POSTGRES_SERVICE,
        port=5432,
        database="postgres",
        username=env_values.get("AUREA_POSTGRESQL_ADMIN_USERNAME", "postgres") or "postgres",
        password=password,
    )


def maintenance_connection_from_env(env_values: dict[str, str]) -> PostgresConnection | None:
    names = [
        "AUREA_POSTGRES_MAINTENANCE_URL",
        "AUREA_POSTGRES_MAINTENANCE_USERNAME",
        "AUREA_POSTGRES_MAINTENANCE_PASSWORD",
    ]
    if not any(env_values.get(name) for name in names):
        return None
    missing = [name for name in names if not env_values.get(name)]
    if missing:
        raise PostgresConfigError(f"Incomplete PostgreSQL maintenance connection: missing {', '.join(missing)}.")
    parsed = parse_jdbc_postgres_url(env_values["AUREA_POSTGRES_MAINTENANCE_URL"])
    return PostgresConnection(
        host=parsed.host,
        port=int(parsed.port),
        database=parsed.database,
        username=env_values["AUREA_POSTGRES_MAINTENANCE_USERNAME"],
        password=env_values["AUREA_POSTGRES_MAINTENANCE_PASSWORD"],
    )


def admin_connection_from_env(env_values: dict[str, str]) -> PostgresConnection | None:
    return managed_admin_connection_from_env(env_values) or maintenance_connection_from_env(env_values)


def keycloak_connection_from_env(env_values: dict[str, str]) -> ServiceDatabaseConnection:
    port = env_values.get("KEYCLOAK_DATABASE_PORT", "5432") or "5432"
    if not port.isdigit():
        raise PostgresConfigError("KEYCLOAK_DATABASE_PORT must be a port number.")
    connection = PostgresConnection(
        host=_required(env_values, "KEYCLOAK_DATABASE_HOST"),
        port=int(port),
        database=_required(env_values, "KEYCLOAK_DATABASE_NAME"),
        username=_required(env_values, "KEYCLOAK_DATABASE_USERNAME"),
        password=_required(env_values, "KEYCLOAK_DATABASE_PASSWORD"),
    )
    jdbc_url = f"jdbc:postgresql://{connection.host}:{connection.port}/{connection.database}"
    return ServiceDatabaseConnection(service="keycloak", connection=connection, jdbc_url=jdbc_url)


def service_connections_from_env(
    env_values: dict[str, str], services: list[str] | None = None
) -> list[ServiceDatabaseConnection]:
    connections = [keycloak_connection_from_env(env_values)]
    selected_services = DATABASE_SERVICES if services is None else services
    for service in selected_services:
        if service == "keycloak" or (service == "features" and not bpmn_enabled(env_values)):
            continue
        prefix = service.upper()
        jdbc_url = _required(env_values, database_url_variable(prefix))
        username = _required(env_values, f"{prefix}_DATABASE_USERNAME")
        if service == "features" and username in {env_values.get("ENGINE_DATABASE_USERNAME"), env_values.get("ENGINE_RUNTIME_DATABASE_USERNAME")}:
            raise PostgresConfigError("Features, Engine owner and Engine runtime must use distinct accounts.")
        parsed = parse_jdbc_postgres_url(jdbc_url)
        connections.append(
            ServiceDatabaseConnection(
                service=service,
                connection=PostgresConnection(
                    host=parsed.host,
                    port=int(parsed.port),
                    database=parsed.database,
                    username=username,
                    password=_required(env_values, f"{prefix}_DATABASE_PASSWORD"),
                ),
                jdbc_url=jdbc_url,
            )
        )
    return connections


def liquibase_connection_for_service(env_values: dict[str, str], service: ServiceDatabaseConnection) -> ServiceDatabaseConnection:
    if service.service not in RLS_DATABASE_SERVICES:
        return service

    prefix = service.service.upper()
    configured_username = env_values.get(f"{prefix}_LIQUIBASE_USER")
    configured_password = env_values.get(f"{prefix}_LIQUIBASE_PASSWORD")
    if bool(configured_username) != bool(configured_password):
        raise PostgresConfigError(f"Incomplete Liquibase database credentials for {service.service}.")
    username = configured_username or service.connection.username
    password = configured_password or service.connection.password
    if username == service.connection.username and password == service.connection.password:
        return service
    return ServiceDatabaseConnection(
        service=service.service,
        connection=PostgresConnection(
            host=service.connection.host,
            port=service.connection.port,
            database=service.connection.database,
            username=username,
            password=password,
        ),
        jdbc_url=service.jdbc_url,
    )


def build_postgres_plan(env_values: dict[str, str], services: list[str] | None = None) -> PostgresPlan:
    service_connections = service_connections_from_env(env_values, services)
    keycloak_connection = next(connection for connection in service_connections if connection.service == "keycloak")
    admin_connection = admin_connection_from_env(env_values)
    if admin_connection is not None and not has_compose_managed_postgres(env_values):
        _validate_single_postgres_instance(admin_connection, service_connections)
    return PostgresPlan(
        compose_managed=has_compose_managed_postgres(env_values),
        admin_connection=admin_connection,
        service_connections=service_connections,
        keycloak_connection=keycloak_connection,
    )


def _validate_single_postgres_instance(admin_connection: PostgresConnection, service_connections: list[ServiceDatabaseConnection]) -> None:
    expected = (admin_connection.host, admin_connection.port)
    for service in service_connections:
        actual = (service.connection.host, service.connection.port)
        if actual != expected:
            variable = "KEYCLOAK_DATABASE_HOST/PORT" if service.service == "keycloak" else database_url_variable(service.service.upper())
            raise PostgresConfigError(
                "PostgreSQL maintenance URL points to "
                f"{admin_connection.host}:{admin_connection.port}, but service database {variable} points to "
                f"{service.connection.host}:{service.connection.port}. "
                "Aurea currently expects one PostgreSQL instance per environment."
            )


def _required(env_values: dict[str, str], name: str) -> str:
    value = env_values.get(name, "")
    if not value:
        raise PostgresConfigError(f"Required variable {name} is missing or empty.")
    return value
