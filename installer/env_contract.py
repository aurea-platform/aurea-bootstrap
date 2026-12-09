from __future__ import annotations

from .docker_gid import DOCKER_GID
from .engine_credentials import ENGINE_GRANTS_MASTER_KEY, ENGINE_GRANTS_OPTIONAL_ENV
from .keycloak_bootstrap import CONFIDENTIAL_CLIENT_SECRET_VARS, REQUIRED_ENV_VARS
from .postgres_config import DATABASE_SERVICES, RLS_DATABASE_SERVICES
from .secrets import APPLICATION_KEYS


# The .env names understood outside of Compose interpolation. Compose names are
# discovered from the active configuration at runtime.
KNOWN_ENV_VARIABLES = frozenset(
    {
        "PROJECT_NAME",
        "PWA_NAME",
        "ENVIRONMENT",
        "AUREA_BOOTSTRAP_ROOT",
        "AUREA_PROXY_HTTP_PORT",
        "AUREA_PUBLIC_URL",
        "AUREA_MCP_ENABLED",
        "COMPOSE_PROFILES",
        "COMPOSE_PROJECT_NAME",
        "AUREA_POSTGRESQL_ADMIN_USERNAME",
        "AUREA_POSTGRESQL_ADMIN_PASSWORD",
        "AUREA_POSTGRES_MAINTENANCE_URL",
        "AUREA_POSTGRES_MAINTENANCE_USERNAME",
        "AUREA_POSTGRES_MAINTENANCE_PASSWORD",
        "AUREA_RABBITMQ_USERNAME",
        "AUREA_RABBITMQ_PASSWORD",
        "AUREA_RABBITMQ_VHOST",
        "AUREA_INITIAL_ADMIN_PASSWORD",
        "AUREA_TERMINAL_PROGRESS",
        "COMPOSE_ANSI",
        "COMPOSE_PROGRESS",
        "COMPOSE_STATUS_STDOUT",
        "DASHBOARDS_PRESIGNED_SECRET",
        *APPLICATION_KEYS,
        ENGINE_GRANTS_MASTER_KEY,
        *ENGINE_GRANTS_OPTIONAL_ENV,
        "ENGINE_CLIENT_ID",
        "ENGINE_RUNTIME_DATABASE_USERNAME",
        "ENGINE_RUNTIME_DATABASE_PASSWORD",
        "ENGINE_PROJECT_MIGRATION_USERNAME",
        "ENGINE_PROJECT_MIGRATION_PASSWORD",
        "OTEL_SDK_DISABLED",
        DOCKER_GID,
        *REQUIRED_ENV_VARS,
        *CONFIDENTIAL_CLIENT_SECRET_VARS.values(),
        "KEYCLOAK_DATABASE_HOST",
        "KEYCLOAK_DATABASE_PORT",
        "KEYCLOAK_DATABASE_NAME",
        "KEYCLOAK_DATABASE_USERNAME",
        "KEYCLOAK_DATABASE_PASSWORD",
        *(f"{service.upper()}_DATABASE_{part}" for service in DATABASE_SERVICES if service != "keycloak" for part in ("URL", "USERNAME", "PASSWORD")),
        *(f"{service.upper()}_LIQUIBASE_{part}" for service in RLS_DATABASE_SERVICES for part in ("USER", "PASSWORD")),
    }
)


def is_known_env_variable(name: str) -> bool:
    return name in KNOWN_ENV_VARIABLES
