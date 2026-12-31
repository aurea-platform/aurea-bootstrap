from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from urllib.parse import urlparse, urlsplit

from .compose_vars import classify_variables, find_compose_variables_file, validate_required_variables
from .env_file import parse_env_file
from .bool_env import parse_env_bool
from .engine_credentials import ENGINE_GRANTS_MASTER_KEY_ID
from .postgres_config import bpmn_enabled
from .secrets import ENCRYPTION_KEYS, ENCRYPTION_KEY_RECOVERY_HINT, EncryptionKeyError, encryption_key_value


DOCTOR_WARNING_ONLY_REQUIRED = frozenset(
    {
        "AUREA_PUBLIC_URL",
        "AUREA_PROXY_HTTP_PORT",
        "KEYCLOAK_ADMIN_USERNAME",
        "KEYCLOAK_ADMIN_PASSWORD",
    }
)
@dataclass(frozen=True)
class EnvValidationIssue:
    variable: str
    message: str
    hint: str = ""


@dataclass(frozen=True)
class EnvValidationResult:
    required: list[str]
    optional: list[str]
    missing: list[str]
    set_required: int
    set_optional: int
    validation_errors: list[EnvValidationIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.validation_errors


def validate_env_files(env_path: Path, compose_path: Path, warning_only_required: set[str] | frozenset[str] = frozenset()) -> EnvValidationResult:
    env_values = parse_env_file(env_path)
    variables = find_compose_variables_file(compose_path)
    required, optional = classify_variables(variables)
    required = [name for name in required if name not in warning_only_required]
    if not bpmn_enabled(env_values):
        required = [name for name in required if not name.startswith("FEATURES_")]
    missing = validate_required_variables(required, env_values)
    set_optional = len([name for name in optional if env_values.get(name, "")])
    validation_errors = validate_env_values(env_values)
    return EnvValidationResult(
        required=required,
        optional=optional,
        missing=missing,
        set_required=len(required) - len(missing),
        set_optional=set_optional,
        validation_errors=validation_errors,
    )


def validate_env_values(env_values: dict[str, str]) -> list[EnvValidationIssue]:
    issues: list[EnvValidationIssue] = []
    for name in ENCRYPTION_KEYS:
        try:
            encryption_key_value(env_values, name)
        except EncryptionKeyError as exc:
            issues.append(EnvValidationIssue(name, str(exc), ENCRYPTION_KEY_RECOVERY_HINT))
    key_id = env_values.get(ENGINE_GRANTS_MASTER_KEY_ID)
    if key_id is not None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", key_id):
            issues.append(EnvValidationIssue(ENGINE_GRANTS_MASTER_KEY_ID, f"{ENGINE_GRANTS_MASTER_KEY_ID} must match [A-Za-z0-9._-]{{1,100}}; preserve the original identifier."))
    try:
        parse_env_bool(env_values.get("AUREA_MCP_ENABLED"), default=True)
    except ValueError:
        issues.append(EnvValidationIssue("AUREA_MCP_ENABLED", "AUREA_MCP_ENABLED must be a boolean (true/false, yes/no, on/off, 1/0)."))

    proxy_port = env_values.get("AUREA_PROXY_HTTP_PORT", "")
    if proxy_port and not _is_valid_port(proxy_port):
        issues.append(EnvValidationIssue("AUREA_PROXY_HTTP_PORT", "AUREA_PROXY_HTTP_PORT must be a port number from 1 to 65535."))

    public_url = env_values.get("AUREA_PUBLIC_URL", "")
    if public_url and normalize_public_url(public_url) is None:
        issues.append(EnvValidationIssue("AUREA_PUBLIC_URL", "AUREA_PUBLIC_URL must be an absolute http(s) origin without a path, query or fragment."))

    for key in ("AUREA_OCR_ENDPOINT", "AUREA_LLM_ENDPOINT"):
        endpoint = env_values.get(key, "")
        # Both Java providers require a lowercase scheme and a host accepted by URI.getHost().
        if endpoint and (not _valid_http_url(endpoint, allow_path=True)
                         or not endpoint.startswith(("http://", "https://")) or "_" in urlsplit(endpoint).netloc):
            issues.append(EnvValidationIssue(key, "Use http:// or https:// in lowercase and a host without underscores. "
                                                  "Omit credentials, query and fragment."))

    keycloak_server_path = env_values.get("KEYCLOAK_SERVER_PATH", "")
    if not _is_http_url(keycloak_server_path):
        issues.append(EnvValidationIssue("KEYCLOAK_SERVER_PATH", "KEYCLOAK_SERVER_PATH must be a URL starting with http:// or https://."))

    return issues


def _is_valid_port(value: str) -> bool:
    if not value or not value.isdigit():
        return False
    port = int(value)
    return 1 <= port <= 65535


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _valid_http_url(value: str, *, allow_path: bool) -> bool:
    try:
        parsed = urlsplit(value)
        return bool(parsed.scheme in {"http", "https"} and parsed.hostname and "@" not in parsed.netloc
                    and (allow_path or not parsed.path) and "?" not in value and "#" not in value
                    and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
                    and (parsed.port is None or parsed.port > 0))
    except ValueError:
        return False


def normalize_public_url(public_url: str) -> str | None:
    normalized = public_url.strip().rstrip("/")
    return normalized if _valid_http_url(normalized, allow_path=False) else None
