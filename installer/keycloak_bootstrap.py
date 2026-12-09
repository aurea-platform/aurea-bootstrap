from __future__ import annotations

import json
import ipaddress
import http.client
import os
import re
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cli_ui import report_step_message
from .bool_env import parse_env_bool
from .env_file import parse_env_file
from .env_validate import normalize_public_url
from .env_override import shell_env_override_warning_lines, shell_env_overrides
from .init_env import AUREA_PROXY_HTTP_PORT_DEFAULT
from .process import REPO_ROOT
from .redaction import is_secret_key, redact, secret_values


REQUIRED_ENV_VARS = [
    "KEYCLOAK_SERVER_PATH",
    "KEYCLOAK_REALM",
    "KEYCLOAK_ADMIN_USERNAME",
    "KEYCLOAK_ADMIN_PASSWORD",
]

MCP_PATH = "/mcp"
MCP_SCOPE = "aurea:mcp:read"
MCP_ACT_SCOPE = "aurea:mcp:act"
MCP_APPLICATION_SCOPES = (MCP_SCOPE, "aurea:mcp:configure", "aurea:mcp:admin", MCP_ACT_SCOPE)
MCP_PROCESS_SCOPE = "aurea:mcp:deploy"
MCP_CAPABILITY_SCOPES = (*MCP_APPLICATION_SCOPES, MCP_PROCESS_SCOPE)
OPENCODE_DEFAULT_SCOPES = (MCP_SCOPE, "aurea:mcp:configure", "aurea:mcp:admin", MCP_ACT_SCOPE, MCP_PROCESS_SCOPE)
MCP_DCR_PROVIDER = "aurea-mcp-read-default"
MCP_TRUSTED_HOSTS = (
    "chatgpt.com",
    "authorization-manager.consent.azure-apim.net",
    "global.consent.azure-apim.net",
)
DCR_POLICY_TYPE = "org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy"
DCR_REQUIRED_POLICIES = (
    ("trusted-hosts", "Trusted Hosts", {
        "trusted-hosts": [],
        "host-sending-registration-request-must-match": ["true"],
        "client-uris-must-match": ["true"],
    }),
    ("allowed-client-templates", "Allowed Client Scopes", {
        "allowed-client-scopes": [], "allow-default-scopes": ["true"],
    }),
)
DASHBOARDS_CLIENT = "aurea-dashboards"
DEFAULT_ENGINE_CLIENT_ID = "aurea-engine"
FEATURE_PROVIDER_AUDIENCE = "aurea-feature-provider-api"
FEATURE_PROVIDER_SCOPE = "aurea:feature-provider:read"
FEATURE_PROVIDER_ACT_SCOPE = "aurea:feature-provider:act"
MCP_AUDIENCES = tuple((scope, DASHBOARDS_CLIENT) for scope in MCP_APPLICATION_SCOPES) + (
    (MCP_PROCESS_SCOPE, None),
    (FEATURE_PROVIDER_SCOPE, FEATURE_PROVIDER_AUDIENCE),
    (FEATURE_PROVIDER_ACT_SCOPE, FEATURE_PROVIDER_AUDIENCE),
)


def mcp_enabled(env_values: dict[str, str]) -> bool:
    try:
        return parse_env_bool(env_values.get("AUREA_MCP_ENABLED"), default=True)
    except ValueError as exc:
        raise KeycloakBootstrapError("Invalid AUREA_MCP_ENABLED boolean value.") from exc

DEFAULT_INITIAL_ADMIN_USERNAME = "admin"
DEFAULT_INITIAL_ADMIN_EMAIL = "admin@local.aurea"
DEFAULT_KEYCLOAK_LOGIN_THEME = "aurea-cosmic"
LEGACY_KEYCLOAK_LOGIN_THEME = "aurea"
GENERATED_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
GENERATED_PASSWORD_UPPERCASE = "ABCDEFGHJKLMNPQRSTUVWXYZ"
GENERATED_PASSWORD_LOWERCASE = "abcdefghijkmnopqrstuvwxyz"
GENERATED_PASSWORD_DIGITS = "23456789"
PASSKEY_REQUIRED_ACTION_ALIAS = "webauthn-register-passwordless"
STALE_REQUIRED_ACTION_ALIASES = {
    "create-tenant",
    "review-tenant-invitations",
    "select-active-tenant",
}


def user_profile_payload() -> dict[str, Any]:
    return {
        "attributes": [
            {
                "name": "username",
                "displayName": "${username}",
                "validations": {
                    "length": {"min": 3, "max": 255},
                    "username-prohibited-characters": {},
                    "up-username-not-idn-homograph": {},
                },
                "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                "multivalued": False,
            },
            {
                "name": "email",
                "displayName": "${email}",
                "validations": {"email": {}, "length": {"max": 255}},
                "required": {"roles": ["user"]},
                "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                "multivalued": False,
            },
            {
                "name": "firstName",
                "displayName": "${firstName}",
                "validations": {"length": {"max": 255}, "person-name-prohibited-characters": {}},
                "required": {"roles": ["user"]},
                "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                "multivalued": False,
            },
            {
                "name": "lastName",
                "displayName": "${lastName}",
                "validations": {"length": {"max": 255}, "person-name-prohibited-characters": {}},
                "required": {"roles": ["user"]},
                "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                "multivalued": False,
            },
            user_profile_attribute("displayName", "Nazwa wyświetlana"),
            user_profile_attribute("initials", "Inicjały"),
            user_profile_attribute("manager", "Przełożony"),
            user_profile_attribute("mobile", "Nr komórki"),
            user_profile_attribute("telephoneNumber", "Nr telefonu"),
            user_profile_attribute("title", "Stanowisko"),
            user_profile_attribute("department", "Wydział"),
            user_profile_attribute("company", "Firma"),
        ],
        "groups": [
            {
                "name": "user-metadata",
                "displayHeader": "User metadata",
                "displayDescription": "Attributes, which refer to user metadata",
            }
        ],
    }


def user_profile_attribute(name: str, display_name: str) -> dict[str, Any]:
    return {
        "name": name,
        "displayName": display_name,
        "validations": {},
        "annotations": {},
        "permissions": {"view": ["user"], "edit": ["admin"]},
        "multivalued": False,
    }

EXPECTED_KEYCLOAK_REALM_SETTINGS: dict[str, bool | int] = {
    "rememberMe": True,
    "resetPasswordAllowed": True,
    "editUsernameAllowed": True,
    "ssoSessionIdleTimeout": 12 * 60 * 60,
    "ssoSessionMaxLifespan": 7 * 24 * 60 * 60,
    "ssoSessionIdleTimeoutRememberMe": 30 * 24 * 60 * 60,
    "ssoSessionMaxLifespanRememberMe": 365 * 24 * 60 * 60,
    "eventsEnabled": True,
    "adminEventsEnabled": True,
    "adminEventsDetailsEnabled": True,
    "eventsExpiration": 90 * 24 * 60 * 60,
}


def expected_keycloak_realm_settings(env_values: dict[str, str]) -> dict[str, bool | int]:
    return EXPECTED_KEYCLOAK_REALM_SETTINGS

AUREA_USER_PROFILE_ATTRIBUTES = [
    "title",
    "mobile",
    "company",
    "department",
    "displayName",
    "managerId",
    "manager",
    "telephoneNumber",
    "locale",
    "timezone",
]
USER_PROFILE_ADMIN_PERMISSION = "admin"
ENTRA_MANAGERS_ATTRIBUTE = "aurea.entra.managers"
AUREA_USER_PROFILE_LOCALIZATION = {
    "en": {
        "aurea.userProfile.title": "Position",
        "aurea.userProfile.mobile": "Mobile number",
        "aurea.userProfile.company": "Company",
        "aurea.userProfile.department": "Department",
        "aurea.userProfile.displayName": "Display name",
        "aurea.userProfile.managerId": "Manager ID",
        "aurea.userProfile.manager": "Manager",
        "aurea.userProfile.telephoneNumber": "Landline number",
        "aurea.userProfile.locale": "Language",
        "aurea.userProfile.timezone": "Time zone",
    },
    "pl": {
        "aurea.userProfile.title": "Stanowisko",
        "aurea.userProfile.mobile": "Nr komórki",
        "aurea.userProfile.company": "Firma",
        "aurea.userProfile.department": "Departament",
        "aurea.userProfile.displayName": "Nazwa wyświetlana",
        "aurea.userProfile.managerId": "ID przełożonego",
        "aurea.userProfile.manager": "Przełożony",
        "aurea.userProfile.telephoneNumber": "Nr telefonu stacjonarnego",
        "aurea.userProfile.locale": "Język",
        "aurea.userProfile.timezone": "Strefa czasowa",
    },
    "de": {
        "aurea.userProfile.title": "Allgemein",
        "aurea.userProfile.mobile": "Handynummer",
        "aurea.userProfile.company": "Unternehmen",
        "aurea.userProfile.department": "Abteilung",
        "aurea.userProfile.displayName": "Anzeigename",
        "aurea.userProfile.managerId": "Manager-ID",
        "aurea.userProfile.manager": "Manager",
        "aurea.userProfile.telephoneNumber": "Festnetznummer",
        "aurea.userProfile.locale": "Sprache",
        "aurea.userProfile.timezone": "Zeitzone",
    },
    "ru": {
        "aurea.userProfile.title": "Должность",
        "aurea.userProfile.mobile": "Мобильный номер",
        "aurea.userProfile.company": "Компания",
        "aurea.userProfile.department": "Отдел",
        "aurea.userProfile.displayName": "Отображаемое имя",
        "aurea.userProfile.managerId": "Идентификатор руководителя",
        "aurea.userProfile.manager": "Руководитель",
        "aurea.userProfile.telephoneNumber": "Стационарный номер",
        "aurea.userProfile.locale": "Язык",
        "aurea.userProfile.timezone": "Часовой пояс",
    },
}

REALM_ROLES = [
    ("member", "Aurea - Standard access"),
    ("designer", "Aurea - Designer permissions"),
    ("administrator", "Aurea - Full control"),
    ("manage-replacements", "Aurea - manage replacements"),
    ("view-replacements", "Aurea - view replacements"),
    ("manage-tenants", "Aurea - manage tenants"),
    ("view-tenants", "Aurea - view tenants"),
]

COMPOSITE_ROLES = {
    "member": ["manage-replacements", "view-replacements"],
    "designer": ["member"],
    "administrator": ["designer", "member"],
}

CONFIDENTIAL_CLIENT_SECRET_VARS = {
    "aurea-dashboards": "DASHBOARDS_CLIENT_SECRET",
    "aurea-admin": "ADMIN_CLIENT_SECRET",
    "aurea-modeler": "MODELER_CLIENT_SECRET",
    "aurea-engine": "ENGINE_CLIENT_SECRET",
    "aurea-features": "FEATURES_CLIENT_SECRET",
    "aurea-tasks": "TASKS_CLIENT_SECRET",
}
OPTIONAL_CLIENT_SECRET_VARS = {"FEATURES_CLIENT_SECRET"}

ADMIN_API_SCOPE = "kc-admin-api"
ADMIN_API_CLIENTS = ("aurea-admin", "aurea-tasks")

SERVICE_ACCOUNT_ROLE_MAPPINGS = {
    "aurea-dashboards": {
        "realm": ["view-replacements"],
    },
    "aurea-admin": {
        "realm": ["view-tenants", "manage-tenants"],
        "realm-management": ["query-realms", "view-realm", "query-groups", "view-users", "query-users", "manage-users", "impersonation", "realm-admin"],
        "account": ["view-groups"],
    },
    "aurea-engine": {
        "realm": ["view-tenants"],
    },
    "aurea-tasks": {
        "realm-management": ["query-users", "view-users"],
        "realm": ["view-tenants"],
    },
}


class KeycloakBootstrapError(Exception):
    pass


class KeycloakAuthError(KeycloakBootstrapError):
    pass


class KeycloakAuthEndpointUnavailableError(KeycloakBootstrapError):
    pass


class KeycloakUnavailableError(KeycloakBootstrapError):
    pass


class KeycloakTlsTrustError(KeycloakBootstrapError):
    def __init__(self, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.details = details or [message]


class KeycloakProviderError(KeycloakBootstrapError):
    pass


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] | None = None

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True)
class SeedResult:
    username: str
    password: str | None
    password_changed: bool
    existing_password_unchanged: bool = False
    temporarily_remove_password_update: bool = False
    password_source: str = "generated"


class UrllibHttpClient:
    def __init__(self, *, insecure_tls: bool = False, bypass_proxy: bool = False) -> None:
        self.bypass_proxy = bypass_proxy
        self.ssl_context = None
        if insecure_tls:
            self.ssl_context = ssl.create_default_context()
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: int = 15,
        follow_redirects: bool = True,
    ) -> HttpResponse:
        request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            if self.bypass_proxy:
                # Loopback credentials must never pass through an environment HTTP proxy.
                handlers = [urllib.request.ProxyHandler({})]
                if not follow_redirects:
                    handlers.append(_NoRedirectHandler)
                if self.ssl_context is not None:
                    handlers.append(urllib.request.HTTPSHandler(context=self.ssl_context))
                with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
                    return HttpResponse(response.status, response.read(), dict(response.headers.items()))
            opener = urllib.request.urlopen if follow_redirects else _urlopen_without_redirects
            options = {"context": self.ssl_context} if self.ssl_context is not None else {}
            with opener(request, timeout=timeout, **options) as response:
                return HttpResponse(response.status, response.read(), dict(response.headers.items()))
        except urllib.error.HTTPError as exc:
            with exc:
                return HttpResponse(exc.code, exc.read(), dict(exc.headers.items()))
        except urllib.error.URLError as exc:
            if _is_tls_trust_error(exc):
                raise KeycloakTlsTrustError(
                    "Keycloak TLS certificate is not trusted by this host.",
                    keycloak_tls_trust_error_lines(url, exc.reason),
                ) from exc
            raise KeycloakBootstrapError(str(exc.reason)) from exc
        except ssl.SSLCertVerificationError as exc:
            raise KeycloakTlsTrustError(
                "Keycloak TLS certificate is not trusted by this host.",
                keycloak_tls_trust_error_lines(url, exc),
            ) from exc
        except NETWORK_ERRORS as exc:
            if _is_tls_trust_error(exc):
                raise KeycloakTlsTrustError(
                    "Keycloak TLS certificate is not trusted by this host.",
                    keycloak_tls_trust_error_lines(url, exc),
                ) from exc
            raise KeycloakBootstrapError(str(exc)) from exc


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urlopen_without_redirects(request, timeout: int, context=None):
    handlers = [_NoRedirectHandler]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR = "AUREA_KEYCLOAK_BOOTSTRAP_INSECURE_TLS"


def keycloak_bootstrap_http_client(env_values: dict[str, str]) -> UrllibHttpClient:
    # This is an invocation-only switch, never read from or written to .env.
    insecure = os.environ.get(KEYCLOAK_BOOTSTRAP_INSECURE_TLS_VAR) == "1"
    if insecure:
        print("WARNING: TLS certificate verification is disabled for Keycloak bootstrap.")
        print("WARNING: This setting is insecure and must only be used temporarily.")
    return UrllibHttpClient(insecure_tls=insecure)


class BootstrapHttpClient:
    """Invocation-scoped transport; never follow redirects carrying credentials."""

    def __init__(self, base_url: str, http_client, headers: dict[str, str]) -> None:
        self.base_url = base_url
        self.http = http_client
        self.headers = headers

    def request(self, method, url, headers=None, data=None, timeout=15, follow_redirects=False):
        if not url.startswith(self.base_url + "/"):
            raise KeycloakBootstrapError("Refusing Keycloak bootstrap request outside the selected endpoint.")
        return self.http.request(method, url, headers={**(headers or {}), **self.headers},
                                 data=data, timeout=timeout, follow_redirects=False)


def keycloak_bootstrap_uses_local_transport(env_values: dict[str, str], transport: str = "auto") -> bool:
    canonical = normalize_keycloak_url(env_values.get("KEYCLOAK_SERVER_PATH", ""))
    public = normalize_keycloak_url(env_values.get("AUREA_PUBLIC_URL", ""))
    if transport not in {"auto", "local", "public"}:
        raise KeycloakBootstrapError("Invalid Keycloak bootstrap transport; use auto, local or public.")
    # Legacy/custom deployments without the standard public /auth mapping retain
    # their configured endpoint. This is configuration selection, not a fallback.
    return transport == "local" or (transport == "auto" and bool(public) and canonical == public + "/auth")


def keycloak_bootstrap_transport(env_values: dict[str, str], http_client=None, transport: str = "auto") -> tuple[str, BootstrapHttpClient]:
    canonical = normalize_keycloak_url(env_values["KEYCLOAK_SERVER_PATH"])
    local = keycloak_bootstrap_uses_local_transport(env_values, transport)
    headers = {}
    base_url = canonical
    if local:
        try:
            parsed = urllib.parse.urlsplit(canonical)
            canonical_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            port_text = env_values.get("AUREA_PROXY_HTTP_PORT", "") or AUREA_PROXY_HTTP_PORT_DEFAULT
            if not port_text.isascii() or not port_text.isdecimal() or not 1 <= int(port_text) <= 65535:
                raise ValueError("Invalid proxy port")
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.path != "/auth" or parsed.query or parsed.fragment):
                raise ValueError("Local proxy requires a canonical HTTP(S) /auth URL")
        except ValueError as exc:
            raise KeycloakBootstrapError(f"Invalid local Keycloak bootstrap configuration: {exc}.") from exc
        base_url = f"http://127.0.0.1:{int(port_text)}/auth"
        headers = {"Host": parsed.netloc, "X-Forwarded-Host": parsed.netloc,
                   "X-Forwarded-Proto": parsed.scheme, "X-Forwarded-Port": str(canonical_port)}
        if http_client is None:
            http_client = UrllibHttpClient(bypass_proxy=True)
        elif isinstance(http_client, UrllibHttpClient):
            # Do not mutate an injected/shared client's TLS or proxy policy.
            http_client = UrllibHttpClient(bypass_proxy=True)
    elif http_client is None:
        http_client = keycloak_bootstrap_http_client(env_values)
    return base_url, BootstrapHttpClient(base_url, http_client, headers)


def _redact_keycloak_diagnostic(text: str, secrets=()) -> str:
    secrets = list(secrets)
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        payload = None

    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str) and (is_secret_key(key) or key.lower() == "authorization"):
                    secrets.append(item)
                    if key.lower() == "authorization" and " " in item:
                        secrets.append(item.split(" ", 1)[1])
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(payload)
    text = redact(text, secrets)
    text = re.sub(r"(?i)\bAuthorization\s*[:=]\s*(?:Bearer|Basic)\s+[^\s\"'<>,}]+", "Authorization: <redacted>", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


class KeycloakAdminClient:
    def __init__(self, base_url: str, token: str, http_client=None) -> None:
        self.base_url = normalize_keycloak_url(base_url)
        self.token = token
        self.http = http_client or UrllibHttpClient()

    def get(self, path: str, query: dict[str, str] | None = None) -> Any:
        response = self._request("GET", path, query=query)
        return response.json()

    def post(self, path: str, payload: Any, ok_statuses: set[int] | None = None) -> HttpResponse:
        return self._request("POST", path, payload=payload, ok_statuses=ok_statuses or {200, 201, 204, 409})

    def put(self, path: str, payload: Any, ok_statuses: set[int] | None = None) -> HttpResponse:
        return self._request("PUT", path, payload=payload, ok_statuses=ok_statuses or {200, 204, 409})

    def put_text(self, path: str, value: str, ok_statuses: set[int] | None = None) -> HttpResponse:
        return self._request("PUT", path, payload=value, content_type="text/plain", ok_statuses=ok_statuses or {200, 204, 409})

    def _request(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        query: dict[str, str] | None = None,
        ok_statuses: set[int] | None = None,
        content_type: str | None = None,
    ) -> HttpResponse:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if payload is not None:
            data = payload.encode("utf-8") if content_type else json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = content_type or "application/json"
        response = self.http.request(method, url, headers=headers, data=data)
        expected = ok_statuses or {200}
        if response.status in expected:
            return response
        if response.status in {401, 403}:
            raise KeycloakBootstrapError(f"Keycloak admin API returned HTTP {response.status}. Check admin permissions.")
        provider = _missing_provider_from_response(response)
        if provider:
            raise KeycloakProviderError(f"Keycloak provider is not available: {provider}.\nCheck that the Aurea Keycloak image contains required custom providers.")
        details = _response_error_details(response)
        raise KeycloakBootstrapError(f"Keycloak admin API returned HTTP {response.status} for {method} {path}.{details}")


def run_keycloak_bootstrap(repo_root: Path = REPO_ROOT, http_client=None, transport: str = "auto") -> int:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    overrides = shell_env_overrides(env_path)
    if overrides:
        print("Error: Shell environment overrides .env values.")
        for line in shell_env_override_warning_lines(overrides):
            print(f"    {line}")
        return 1

    env_values = parse_env_file(env_path)
    missing = missing_required_env_vars(env_values)
    if missing:
        print("Error: required Keycloak variables are missing or empty:")
        for name in missing:
            print(f"  {name}")
        return 1

    print("Bootstrapping Keycloak...")
    diagnostic_secrets = secret_values(env_values)
    try:
        configured_url, http_client = keycloak_bootstrap_transport(env_values, http_client, transport)
        print("[1/9] Checking Keycloak availability...")
        report_step_message("Waiting for Keycloak admin API; the crown takes a moment...")
        base_url = resolve_keycloak_url(configured_url, http_client=http_client)
        print(f"Keycloak URL: {base_url}")

        print("[2/9] Authenticating as master admin...")
        report_step_message("Signing in as the bootstrap admin...")
        token = get_admin_token(
            base_url,
            env_values["KEYCLOAK_ADMIN_USERNAME"],
            env_values["KEYCLOAK_ADMIN_PASSWORD"],
            http_client=http_client,
        )
        diagnostic_secrets.append(token)
        client = KeycloakAdminClient(base_url, token, http_client=http_client)

        realm = env_values["KEYCLOAK_REALM"]
        print("[3/9] Creating/updating realm...")
        report_step_message("Creating or updating the Aurea realm...")
        upsert_realm(client, realm_payload(env_values))
        print("[4/9] Configuring user profile attributes...")
        report_step_message("Configuring Aurea user attributes...")
        upsert_user_profile(client, realm)
        upsert_user_profile_localization(client, realm)
        print("[5/9] Creating/updating realm roles...")
        report_step_message("Arranging realm roles; everyone gets the right badge...")
        upsert_realm_roles(client, realm)
        print("[6/9] Creating/updating public client and scopes...")
        report_step_message("Configuring public client and scopes...")
        upsert_public_client_and_scopes(client, realm)
        print("[7/9] Creating/updating confidential clients...")
        report_step_message("Configuring confidential clients; secrets stay backstage...")
        upsert_confidential_clients(client, realm, env_values)
        upsert_mcp_oauth(client, realm, env_values)
        print("[8/9] Assigning service account roles...")
        report_step_message("Assigning service account roles...")
        assign_service_account_roles(client, realm)
        ensure_admin_api_client_scopes(client, realm)
        print("[9/9] Updating realm settings...")
        report_step_message("Final realm polish before the curtain goes up...")
        upsert_realm(client, realm_payload(env_values))
        upsert_user_profile(client, realm)
        register_required_actions(client, realm)
        enable_passkey_required_action(client, realm)
    except KeycloakTlsTrustError as exc:
        print_keycloak_tls_trust_error(exc)
        return 1
    except KeycloakAuthError as exc:
        print_auth_error(KeycloakAuthError(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets)))
        return 1
    except KeycloakAuthEndpointUnavailableError as exc:
        print(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets))
        return 1
    except KeycloakUnavailableError as exc:
        print_keycloak_unavailable_error(local_proxy=keycloak_bootstrap_uses_local_transport(env_values, transport))
        if str(exc):
            print(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets))
        return 1
    except KeycloakBootstrapError as exc:
        print(f"Error: {_redact_keycloak_diagnostic(str(exc), diagnostic_secrets)}")
        return 1

    print("Keycloak bootstrap completed.")
    return 0


def run_keycloak_theme_set(theme: str, repo_root: Path = REPO_ROOT, http_client=None) -> int:
    if not theme.strip():
        print("Error: Keycloak login theme cannot be empty.")
        return 1

    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run aurea init first.")
        return 1

    overrides = shell_env_overrides(env_path)
    if overrides:
        print("Error: Shell environment overrides .env values.")
        for line in shell_env_override_warning_lines(overrides):
            print(f"    {line}")
        return 1

    env_values = parse_env_file(env_path)
    missing = [name for name in REQUIRED_ENV_VARS if not env_values.get(name)]
    if missing:
        print("Error: required Keycloak variables are missing or empty:")
        for name in missing:
            print(f"  {name}")
        return 1

    print("Updating Keycloak login theme...")
    try:
        base_url = resolve_keycloak_url(env_values["KEYCLOAK_SERVER_PATH"], http_client=http_client)
        token = get_admin_token(
            base_url,
            env_values["KEYCLOAK_ADMIN_USERNAME"],
            env_values["KEYCLOAK_ADMIN_PASSWORD"],
            http_client=http_client,
        )
        client = KeycloakAdminClient(base_url, token, http_client=http_client)
        previous, current = set_keycloak_login_theme(client, env_values["KEYCLOAK_REALM"], theme)
    except KeycloakTlsTrustError as exc:
        print_keycloak_tls_trust_error(exc)
        return 1
    except KeycloakAuthError as exc:
        print_auth_error(exc)
        return 1
    except KeycloakAuthEndpointUnavailableError as exc:
        print(str(exc))
        return 1
    except KeycloakUnavailableError:
        print_keycloak_unavailable_error()
        return 1
    except KeycloakBootstrapError as exc:
        print(f"Error: {exc}")
        return 1

    print("Keycloak login theme updated.")
    print(f"Previous theme: {previous or '(none)'}")
    print(f"Current theme: {current}")
    return 0


def run_mcp_client_create(preset: str, repo_root: Path = REPO_ROOT, http_client=None, redirect_uri: str | None = None, scope: str | None = None) -> int:
    if preset != "opencode":
        print(f"Error: Unsupported MCP client preset: {preset}")
        return 1
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found. Run aurea init first.")
        return 1
    overrides = shell_env_overrides(env_path)
    if overrides:
        print("Error: Shell environment overrides .env values.")
        for line in shell_env_override_warning_lines(overrides):
            print(f"    {line}")
        return 1
    env_values = parse_env_file(env_path)
    missing = [name for name in [*REQUIRED_ENV_VARS, "AUREA_PUBLIC_URL"] if not env_values.get(name)]
    if missing:
        print("Error: required MCP registration variables are missing or empty: " + ", ".join(missing))
        return 1
    try:
        requested_scopes = OPENCODE_DEFAULT_SCOPES if scope is None else tuple(dict.fromkeys(scope.split()))
        if not requested_scopes or any(name not in MCP_CAPABILITY_SCOPES for name in requested_scopes):
            raise KeycloakBootstrapError("Unsupported MCP capability scope.")
        resource = mcp_resource_uri(env_values["AUREA_PUBLIC_URL"])
        if not mcp_enabled(env_values):
            raise KeycloakBootstrapError("MCP is disabled by AUREA_MCP_ENABLED; client creation is unavailable.")
        redirect = mcp_redirect_uri(redirect_uri)
        base_url = resolve_keycloak_url(env_values["KEYCLOAK_SERVER_PATH"], http_client=http_client)
        token = get_admin_token(base_url, env_values["KEYCLOAK_ADMIN_USERNAME"],
                                env_values["KEYCLOAK_ADMIN_PASSWORD"], http_client=http_client)
        client = KeycloakAdminClient(base_url, token, http_client=http_client)
        ensure_realm_exists(client, env_values["KEYCLOAK_REALM"])
        client_id = upsert_mcp_client(client, env_values["KEYCLOAK_REALM"], preset, resource, redirect, requested_scopes)
    except KeycloakTlsTrustError as exc:
        print_keycloak_tls_trust_error(exc)
        return 1
    except KeycloakAuthError as exc:
        print_auth_error(exc)
        return 1
    except KeycloakUnavailableError:
        print_keycloak_unavailable_error()
        return 1
    except KeycloakBootstrapError as exc:
        print(f"Error: {exc}")
        return 1
    print(f"Registered MCP client: {client_id}")
    servers = {}
    for name, label, url, scopes in (
        ("aurea", "Application MCP", resource, tuple(s for s in requested_scopes if s in MCP_APPLICATION_SCOPES)),
        ("aurea-process", "Process MCP", resource + "/process", tuple(s for s in requested_scopes if s == MCP_PROCESS_SCOPE)),
    ):
        if not scopes:
            continue
        print(f"\n{label}:\n  URL: {url}\n  Scopes: {' '.join(scopes)}")
        servers[name] = {"type": "remote", "url": url, "oauth": {
            "client_id": client_id, "scope": " ".join(scopes),
            "callback_port": urllib.parse.urlsplit(redirect).port or 19876, "redirect_uri": redirect,
        }}
    print("\nOpenCode v2 configuration:")
    print(json.dumps({"$schema": "https://opencode.ai/config.json", "mcp": {"servers": servers}}, indent=2))
    print("Authenticate:")
    for name in servers:
        print(f"  opencode mcp auth {name}")
    print("If this client or its scopes changed, remove old OpenCode OAuth credentials first:")
    for name in servers:
        print(f"  opencode mcp logout {name}")
    return 0


def run_keycloak_seed(repo_root: Path = REPO_ROOT, http_client=None, transport: str = "auto") -> int:
    exit_code, _result = run_keycloak_seed_result(repo_root=repo_root, http_client=http_client, print_login=True, transport=transport)
    return exit_code


def run_keycloak_seed_result(
    repo_root: Path = REPO_ROOT,
    http_client=None,
    print_login: bool = False,
    initial_admin_password: str | None = None,
    transport: str = "auto",
) -> tuple[int, SeedResult | None]:
    env_path = repo_root / ".env"
    if not env_path.exists():
        print("Error: .env was not found.")
        print("Run:")
        print("  aurea init")
        return 1, None

    overrides = shell_env_overrides(env_path)
    if overrides:
        print("Error: Shell environment overrides .env values.")
        for line in shell_env_override_warning_lines(overrides):
            print(f"    {line}")
        return 1, None

    env_values = parse_env_file(env_path)
    missing = missing_required_env_vars_for_seed(env_values)
    if missing:
        print("Error: required seed variables are missing or empty:")
        for name in missing:
            print(f"  {name}")
        return 1, None

    if initial_admin_password is not None and not initial_admin_password:
        print("Error: initial Aurea admin password cannot be empty.")
        return 1, None

    print("Seeding initial Aurea access...")
    seed_result: SeedResult | None = None
    diagnostic_secrets = secret_values(env_values)
    if initial_admin_password:
        diagnostic_secrets.append(initial_admin_password)
    try:
        configured_url, http_client = keycloak_bootstrap_transport(env_values, http_client, transport)
        report_step_message("Checking Keycloak before creating the first Aurea keys...")
        base_url = resolve_keycloak_url(configured_url, http_client=http_client)
        report_step_message("Authenticating before initial access seed...")
        token = get_admin_token(
            base_url,
            env_values["KEYCLOAK_ADMIN_USERNAME"],
            env_values["KEYCLOAK_ADMIN_PASSWORD"],
            http_client=http_client,
        )
        diagnostic_secrets.append(token)
        client = KeycloakAdminClient(base_url, token, http_client=http_client)
        realm = env_values["KEYCLOAK_REALM"]
        ensure_realm_exists(client, realm)
        seed_result, user = upsert_initial_admin_user(client, realm, initial_admin_password=initial_admin_password)
        if seed_result.password_changed and seed_result.password_source == "provided":
            print("Initial Aurea application admin password set from provided value.")
        elif seed_result.password_changed:
            print("Initial Aurea application admin password generated.")
        else:
            print(f"Initial Aurea application admin already exists: {seed_result.username}")
            print("Existing user password was not changed.")
        try:
            if seed_result.password_source == "provided":
                remove_password_update_requirement(client, realm, user)
            ensure_initial_admin_role(client, realm, user)
        finally:
            if seed_result.password_changed and seed_result.password_source != "provided":
                require_password_update(client, realm, user)
                print("Initial password must be changed after first login.")
        print("Registering Keycloak organization required actions...")
        register_required_actions(client, realm)
    except KeycloakTlsTrustError as exc:
        print_keycloak_tls_trust_error(exc)
        _print_seed_error_password(seed_result)
        return 1, seed_result
    except KeycloakAuthError as exc:
        print_auth_error(KeycloakAuthError(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets)))
        _print_seed_error_password(seed_result)
        return 1, seed_result
    except KeycloakAuthEndpointUnavailableError as exc:
        print(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets))
        _print_seed_error_password(seed_result)
        return 1, seed_result
    except KeycloakUnavailableError as exc:
        print_keycloak_unavailable_error(local_proxy=keycloak_bootstrap_uses_local_transport(env_values, transport))
        if str(exc):
            print(_redact_keycloak_diagnostic(str(exc), diagnostic_secrets))
        _print_seed_error_password(seed_result)
        return 1, seed_result
    except KeycloakBootstrapError as exc:
        print(f"Error: {_redact_keycloak_diagnostic(str(exc), diagnostic_secrets)}")
        _print_seed_error_password(seed_result)
        return 1, seed_result

    print("Initial Aurea access seed completed.")
    if print_login and seed_result is not None:
        print_initial_login(seed_result)
    return 0, seed_result


def normalize_keycloak_url(value: str) -> str:
    return value.strip().rstrip("/")


NETWORK_ERRORS = (
    ConnectionResetError,
    ConnectionRefusedError,
    TimeoutError,
    socket.timeout,
    urllib.error.URLError,
    http.client.HTTPException,
    OSError,
)

TRANSIENT_KEYCLOAK_STATUSES = {502, 503, 504}
KEYCLOAK_AVAILABILITY_TIMEOUT_SECONDS = 240.0
TRANSIENT_AUTH_ERRORS = (KeycloakBootstrapError, *NETWORK_ERRORS)


def resolve_keycloak_url(
    configured_url: str,
    http_client=None,
    attempts: int | None = None,
    sleep_seconds: float = 2.0,
    timeout_seconds: float = KEYCLOAK_AVAILABILITY_TIMEOUT_SECONDS,
    status_interval_seconds: float = 10.0,
    quiet: bool = False,
) -> str:
    candidates = [normalize_keycloak_url(configured_url)]
    deadline = time.monotonic() + timeout_seconds
    attempt = 0
    next_status_at = 0.0
    last_status: int | None = None
    last_error = ""
    while True:
        attempt += 1
        for candidate in candidates:
            status, error = token_endpoint_probe(candidate, http_client=http_client)
            last_status = status or last_status
            last_error = error or last_error
            if status and status != 404 and status not in TRANSIENT_KEYCLOAK_STATUSES:
                return candidate
        now = time.monotonic()
        if not quiet and now >= next_status_at:
            print(f"Waiting for Keycloak at {candidates[0]} ...")
            report_step_message("Still waiting for Keycloak; the realm portal is almost awake...")
            next_status_at = now + status_interval_seconds
        if attempts is not None and attempt >= attempts:
            break
        if attempts is None and time.monotonic() + sleep_seconds > deadline:
            break
        time.sleep(sleep_seconds)
    raise KeycloakUnavailableError(_keycloak_unavailable_message(last_status, last_error))


def token_endpoint_url(base_url: str) -> str:
    return f"{normalize_keycloak_url(base_url)}/realms/master/protocol/openid-connect/token"


def realm_token_endpoint_url(base_url: str, realm: str) -> str:
    return f"{normalize_keycloak_url(base_url)}/realms/{quote(realm)}/protocol/openid-connect/token"


def token_endpoint_status(base_url: str, http_client=None) -> int:
    status, _error = token_endpoint_probe(base_url, http_client=http_client)
    return status


def token_endpoint_probe(base_url: str, http_client=None) -> tuple[int, str]:
    http = http_client or UrllibHttpClient()
    try:
        response = http.request("GET", token_endpoint_url(base_url), headers={})
    except KeycloakTlsTrustError:
        raise
    except KeycloakBootstrapError as exc:
        return 0, str(exc)
    except NETWORK_ERRORS as exc:
        if _is_tls_trust_error(exc):
            raise KeycloakTlsTrustError(
                "Keycloak TLS certificate is not trusted by this host.",
                keycloak_tls_trust_error_lines(token_endpoint_url(base_url), exc),
            ) from exc
        return 0, str(exc)
    return response.status, ""


def _keycloak_unavailable_message(last_status: int | None, last_error: str) -> str:
    details: list[str] = ["Keycloak is not available yet."]
    if last_status:
        details.append(f"Last HTTP status: {last_status}")
    if last_error:
        details.append(f"Last error: {last_error}")
    return "\n".join(details)


def _is_tls_trust_error(exc: BaseException) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return True
    text = str(reason if reason is not None else exc).lower()
    return any(
        marker in text
        for marker in [
            "certificate verify failed",
            "self-signed certificate",
            "self signed certificate",
            "unable to get local issuer certificate",
        ]
    )


def keycloak_tls_trust_error_lines(url: str, reason: object) -> list[str]:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "<keycloak-host>"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    lines = [
        "TLS certificate verification failed while connecting to Keycloak.",
        f"URL: {url}",
        f"Reason: {reason}",
        "The server certificate is probably self-signed or signed by an internal CA not trusted by this host.",
        "Import the issuing CA certificate into the system trust store, then retry.",
    ]
    lines.extend(_system_ca_store_hint_lines())
    lines.extend([
        "To inspect the certificate chain:",
        f"  openssl s_client -connect {host}:{port} -servername {host} -showcerts </dev/null",
    ])
    return lines


def keycloak_connection_error_details(exc: KeycloakBootstrapError) -> list[str]:
    if isinstance(exc, KeycloakTlsTrustError):
        return exc.details
    text = str(exc).strip()
    return text.splitlines() if text else ["Keycloak is not available yet."]


def print_keycloak_tls_trust_error(exc: KeycloakTlsTrustError) -> None:
    print("Could not connect to Keycloak because TLS certificate trust validation failed.")
    for line in _keycloak_tls_trust_command_output_lines(exc.details):
        print(line)


def _keycloak_tls_trust_command_output_lines(details: list[str]) -> list[str]:
    lines: list[str] = []
    skipping_fix = False
    for line in details:
        if line.startswith("Suggested fix"):
            skipping_fix = True
            continue
        if skipping_fix and line == "To inspect the certificate chain:":
            skipping_fix = False
        if not skipping_fix:
            lines.append(line)
    lines.extend(
        [
            "Run aurea doctor to see system-specific trust-store fix commands.",
        ]
    )
    return lines


def _system_ca_store_hint_lines() -> list[str]:
    rhel_anchor_dir = Path("/etc/pki/ca-trust/source/anchors")
    debian_anchor_dir = Path("/usr/local/share/ca-certificates")
    if rhel_anchor_dir.exists():
        return [
            "Suggested fix for this system:",
            "  sudo cp /path/to/internal-ca.crt /etc/pki/ca-trust/source/anchors/aurea-internal-ca.crt",
            "  sudo update-ca-trust extract",
        ]
    if debian_anchor_dir.exists():
        return [
            "Suggested fix for this system:",
            "  sudo cp /path/to/internal-ca.crt /usr/local/share/ca-certificates/aurea-internal-ca.crt",
            "  sudo update-ca-certificates",
        ]
    return [
        "Suggested fix for common Linux distributions:",
        "  # RHEL / AlmaLinux / Rocky Linux / Fedora:",
        "  sudo cp /path/to/internal-ca.crt /etc/pki/ca-trust/source/anchors/aurea-internal-ca.crt",
        "  sudo update-ca-trust extract",
        "  # Debian / Ubuntu:",
        "  sudo cp /path/to/internal-ca.crt /usr/local/share/ca-certificates/aurea-internal-ca.crt",
        "  sudo update-ca-certificates",
    ]


def get_admin_token(
    base_url: str,
    username: str,
    password: str,
    http_client=None,
    timeout_seconds: float = 120.0,
    sleep_seconds: float = 2.0,
    quiet: bool = False,
) -> str:
    http = http_client or UrllibHttpClient()
    data = urllib.parse.urlencode(
        {"client_id": "admin-cli", "grant_type": "password", "username": username, "password": password}
    ).encode("utf-8")
    deadline = time.monotonic() + timeout_seconds
    wait_printed = False
    last_status: int | None = None
    last_error = ""
    while True:
        try:
            response = _request_admin_token(http, base_url, data)
        except KeycloakTlsTrustError:
            raise
        except TRANSIENT_AUTH_ERRORS as exc:
            last_error = str(exc)
            response = None
        if response is not None:
            last_status = response.status
            if response.status == 200:
                payload = response.json() or {}
                token = payload.get("access_token", "")
                if not token:
                    raise KeycloakAuthError("Keycloak token endpoint returned HTTP 200 but no access token was present.")
                return token
            if response.status not in TRANSIENT_KEYCLOAK_STATUSES:
                raise KeycloakAuthError(_token_auth_error_message(response))
        if not quiet and not wait_printed:
            print("Waiting for Keycloak authentication endpoint...")
            report_step_message("Waiting for Keycloak authentication endpoint...")
            wait_printed = True
        if time.monotonic() + sleep_seconds >= deadline:
            raise KeycloakAuthEndpointUnavailableError(_auth_endpoint_unavailable_message(last_status, last_error))
        time.sleep(sleep_seconds)


def _request_admin_token(http, base_url: str, data: bytes) -> HttpResponse:
    try:
        return http.request("POST", token_endpoint_url(base_url), headers={"Content-Type": "application/x-www-form-urlencoded"}, data=data, follow_redirects=False)
    except TypeError:
        return http.request("POST", token_endpoint_url(base_url), headers={"Content-Type": "application/x-www-form-urlencoded"}, data=data)


def get_realm_client_token(base_url: str, realm: str, client_id: str, client_secret: str, http_client=None) -> str:
    http = http_client or UrllibHttpClient()
    data = urllib.parse.urlencode(
        {"client_id": client_id, "client_secret": client_secret, "grant_type": "client_credentials"}
    ).encode("utf-8")
    response = http.request(
        "POST",
        realm_token_endpoint_url(base_url, realm),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
        follow_redirects=False,
    )
    if response.status != 200:
        raise KeycloakAuthError(_token_auth_error_message(response))
    payload = response.json() or {}
    token = payload.get("access_token", "")
    if not token:
        raise KeycloakAuthError("Keycloak token endpoint returned HTTP 200 but no access token was present.")
    return token


def _auth_endpoint_unavailable_message(last_status: int | None, last_error: str = "") -> str:
    lines = [
        "Keycloak authentication endpoint is not ready.",
    ]
    if last_status is not None:
        lines.append(f"Last HTTP status: {last_status}")
    elif last_error:
        lines.append(f"Last error: {last_error}")
    lines.extend(
        [
            "The reverse proxy returned HTTP 502/503/504 or the upstream was unavailable.",
            "Check:",
            "  docker compose logs aurea-keycloak --tail 200",
            "  docker compose logs aurea-proxy --tail 200",
        ]
    )
    return "\n".join(lines)


def _token_auth_error_message(response: HttpResponse) -> str:
    lines = [f"Keycloak token endpoint returned HTTP {response.status}."]
    headers = response.headers or {}
    location = headers.get("Location") or headers.get("location")
    if response.status in {301, 302, 303, 307, 308} and location:
        lines.extend(["", "Unexpected redirect from token endpoint:", f"  {location}"])
    excerpt = _safe_body_excerpt(response.body)
    if excerpt:
        lines.extend(["", f"Response body excerpt: {excerpt}"])
    return "\n".join(lines)


def _safe_body_excerpt(body: bytes) -> str:
    if not body:
        return ""
    text = body.decode("utf-8", errors="replace")
    text = " ".join(text.split())
    return _redact_keycloak_diagnostic(text)[:300]


def missing_required_env_vars(env_values: dict[str, str]) -> list[str]:
    missing = [name for name in REQUIRED_ENV_VARS if not env_values.get(name)]
    for _client_id, secret_var in CONFIDENTIAL_CLIENT_SECRET_VARS.items():
        if secret_var in OPTIONAL_CLIENT_SECRET_VARS and secret_var not in env_values:
            continue
        if not env_values.get(secret_var):
            missing.append(secret_var)
    return missing


def missing_required_env_vars_for_seed(env_values: dict[str, str]) -> list[str]:
    return [name for name in REQUIRED_ENV_VARS if not env_values.get(name)]


def ensure_realm_exists(client: KeycloakAdminClient, realm: str) -> None:
    response = client.http.request("GET", client.base_url + f"/admin/realms/{quote(realm)}", headers={"Authorization": f"Bearer {client.token}"})
    if response.status == 404:
        raise KeycloakBootstrapError(f"Keycloak realm does not exist: {realm}. Run aurea keycloak bootstrap first.")
    if response.status != 200:
        client._request("GET", f"/admin/realms/{quote(realm)}")


def upsert_initial_admin_user(client: KeycloakAdminClient, realm: str, initial_admin_password: str | None = None) -> tuple[SeedResult, dict[str, Any]]:
    username = DEFAULT_INITIAL_ADMIN_USERNAME
    existing = find_user(client, realm, username)
    password: str | None = None
    if initial_admin_password is not None and not initial_admin_password:
        raise KeycloakBootstrapError("Initial Aurea admin password cannot be empty.")

    if existing is None:
        password = initial_admin_password or generate_initial_admin_password()
        payload = initial_admin_user_payload(username, DEFAULT_INITIAL_ADMIN_EMAIL, password)
        client.post(f"/admin/realms/{quote(realm)}/users", payload, ok_statuses={201, 204, 409})
        existing = find_user(client, realm, username)
        if existing is None:
            raise KeycloakBootstrapError(f"Could not create initial Aurea application admin: {username}.")
        if initial_admin_password is not None:
            result = SeedResult(username=username, password=None, password_changed=True, password_source="provided")
        else:
            result = SeedResult(username=username, password=password, password_changed=True)
    else:
        existing = get_full_user(client, realm, existing["id"])
        if initial_admin_password is not None:
            reset_user_password(client, realm, existing["id"], initial_admin_password)
            result = SeedResult(username=username, password=None, password_changed=True, password_source="provided")
        elif user_requires_password_update(existing):
            password = generate_initial_admin_password()
            reset_user_password(client, realm, existing["id"], password)
            result = SeedResult(username=username, password=password, password_changed=True, temporarily_remove_password_update=True)
        else:
            result = SeedResult(username=username, password=None, password_changed=False, existing_password_unchanged=True, password_source="existing")

    return result, existing


def ensure_initial_admin_role(client: KeycloakAdminClient, realm: str, user: dict[str, Any]) -> None:
    role = get_realm_role(client, realm, "administrator")
    if role is None:
        raise KeycloakBootstrapError("Keycloak realm role is missing: administrator.")
    client.post(f"/admin/realms/{quote(realm)}/users/{quote(user['id'])}/role-mappings/realm", [role])


def initial_admin_user_payload(username: str, email: str, password: str) -> dict[str, Any]:
    return {
        "username": username,
        "enabled": True,
        "firstName": username,
        "lastName": username,
        "email": email,
        "credentials": [{"type": "password", "value": password, "temporary": False}],
    }


def require_password_update(client: KeycloakAdminClient, realm: str, user: dict[str, Any]) -> None:
    user_id = user["id"]
    full_user = client.get(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}") or {}
    payload = {**full_user, "requiredActions": sorted({*full_user.get("requiredActions", []), "UPDATE_PASSWORD"})}
    client.put(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}", payload)


def remove_password_update_requirement(client: KeycloakAdminClient, realm: str, user: dict[str, Any]) -> None:
    user_id = user["id"]
    required_actions = [action for action in user.get("requiredActions", []) if action != "UPDATE_PASSWORD"]
    payload = {**user, "requiredActions": required_actions}
    client.put(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}", payload)


def get_full_user(client: KeycloakAdminClient, realm: str, user_id: str) -> dict[str, Any]:
    return client.get(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}") or {}


def user_requires_password_update(user: dict[str, Any]) -> bool:
    return "UPDATE_PASSWORD" in set(user.get("requiredActions") or [])


def reset_user_password(client: KeycloakAdminClient, realm: str, user_id: str, password: str) -> None:
    payload = {"type": "password", "value": password, "temporary": False}
    client.put(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}/reset-password", payload)


def generate_initial_admin_password(length: int = 12) -> str:
    if length < 3:
        raise ValueError("Initial admin password length must be at least 3.")

    password = [
        secrets.choice(GENERATED_PASSWORD_UPPERCASE),
        secrets.choice(GENERATED_PASSWORD_LOWERCASE),
        secrets.choice(GENERATED_PASSWORD_DIGITS),
        *(secrets.choice(GENERATED_PASSWORD_ALPHABET) for _ in range(length - 3)),
    ]
    for index in range(length - 1, 0, -1):
        swap_index = secrets.randbelow(index + 1)
        password[index], password[swap_index] = password[swap_index], password[index]
    return "".join(password)


def print_initial_login(result: SeedResult) -> None:
    print()
    print("Initial Aurea login:")
    print(f"  username: {result.username}")
    if result.password_changed and result.password_source == "provided":
        print("  password: provided via option/env")
    elif result.password_changed and result.password:
        print(f"  password: {result.password}")
        print()
        print("Important:")
        print("  Change this password after first login.")
    else:
        print("  password: existing user password was not changed")
        print()
        print("Note:")
        print("  The initial admin user already existed and did not require a password reset.")


def _print_seed_error_password(result: SeedResult | None) -> None:
    if result is None or not result.password_changed or not result.password:
        return
    print()
    print("Initial admin password that was generated during this run:")
    print(f"  username: {result.username}")
    print(f"  password: {result.password}")


def find_user(client: KeycloakAdminClient, realm: str, username: str) -> dict[str, Any] | None:
    users = client.get(f"/admin/realms/{quote(realm)}/users", query={"username": username, "exact": "true"}) or []
    return next((item for item in users if item.get("username") == username), None)


def realm_payload(env_values: dict[str, str]) -> dict[str, Any]:
    return {
        "realm": env_values["KEYCLOAK_REALM"],
        "displayName": env_values.get("PWA_NAME") or "Aurea",
        "enabled": True,
        "sslRequired": "external",
        "internationalizationEnabled": True,
        "supportedLocales": ["en", "pl"],
        "defaultLocale": "pl",
        "loginTheme": DEFAULT_KEYCLOAK_LOGIN_THEME,
        "emailTheme": DEFAULT_KEYCLOAK_LOGIN_THEME,
        "registrationAllowed": False,
        "organizationsEnabled": True,
        "webAuthnPolicyPasswordlessPasskeysEnabled": True,
        **expected_keycloak_realm_settings(env_values),
    }


def role_payloads() -> list[dict[str, str]]:
    return [{"name": name, "description": description} for name, description in REALM_ROLES]


def public_client_payload() -> dict[str, Any]:
    return {
        "clientId": "public",
        "name": "Public application",
        "enabled": True,
        "publicClient": True,
        "protocol": "openid-connect",
        "directAccessGrantsEnabled": True,
        "redirectUris": ["*"],
    }


def confidential_client_payload(client_id: str, secret: str) -> dict[str, Any]:
    return {
        "clientId": client_id,
        "enabled": True,
        "publicClient": False,
        "clientAuthenticatorType": "client-secret",
        "secret": secret,
        "protocol": "openid-connect",
        "standardFlowEnabled": True,
        "directAccessGrantsEnabled": True,
        "serviceAccountsEnabled": True,
        "authorizationServicesEnabled": True,
        "fullScopeAllowed": True,
        "redirectUris": ["*"],
        "webOrigins": ["+"],
    }


def confidential_client_payloads(env_values: dict[str, str]) -> dict[str, dict[str, Any]]:
    return {
        client_id: confidential_client_payload(client_id, env_values[secret_var])
        for client_id, secret_var in CONFIDENTIAL_CLIENT_SECRET_VARS.items()
        if secret_var not in OPTIONAL_CLIENT_SECRET_VARS or secret_var in env_values
    }


def mapper_payload(name: str, provider_id: str, claim_name: str) -> dict[str, Any]:
    return {
        "name": name,
        "protocol": "openid-connect",
        "protocolMapper": provider_id,
        "config": {
            "claim.name": claim_name,
            "id.token.claim": "true",
            "access.token.claim": "true",
            "userinfo.token.claim": "true",
            "lightweight.claim": "false",
        },
    }


def audience_mapper_payload(name: str, included_client_audience: str) -> dict[str, Any]:
    return {
        "name": name,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.client.audience": included_client_audience,
            "access.token.claim": "true",
            "introspection.token.claim": "true",
            "id.token.claim": "false",
            "userinfo.token.claim": "false",
            "lightweight.claim": "false",
        },
    }


def dashboards_audience_mapper_payload() -> dict[str, Any]:
    return audience_mapper_payload(f"aud-{DASHBOARDS_CLIENT}", DASHBOARDS_CLIENT)


def public_client_mapper_payloads() -> list[dict[str, Any]]:
    return [
        mapper_payload("active_tenant", "oidc-active-tenant-mapper", "active_tenant"),
        dashboards_audience_mapper_payload(),
    ]


def confidential_client_mapper_payloads(client_id: str, engine_id: str = DEFAULT_ENGINE_CLIENT_ID) -> list[dict[str, Any]]:
    if client_id == engine_id:
        return [dashboards_audience_mapper_payload()]
    if client_id == DASHBOARDS_CLIENT:
        return [mapper_payload("active_tenant", "oidc-active-tenant-mapper", "active_tenant")]
    return []


def engine_keycloak_client_id(env_values: dict[str, str]) -> str:
    client_id = env_values.get("ENGINE_CLIENT_ID", DEFAULT_ENGINE_CLIENT_ID)
    if (not client_id or client_id != client_id.strip() or not client_id.isprintable() or len(client_id) > 255
            or client_id == "public"
            or (client_id in CONFIDENTIAL_CLIENT_SECRET_VARS and client_id != DEFAULT_ENGINE_CLIENT_ID)):
        raise KeycloakBootstrapError("ENGINE_CLIENT_ID must name a dedicated Keycloak client for the engine.")
    return client_id


def client_scope_payloads() -> dict[str, dict[str, Any]]:
    return {
        "groups_ids": {"name": "groups_ids", "description": "Client scope for group IDs", "protocol": "openid-connect", "type": "default"},
        "replacement_user_ids": {"name": "replacement_user_ids", "description": "Client scope for replacement user IDs", "protocol": "openid-connect", "type": "default"},
    }


def client_scope_mapper_payloads() -> dict[str, dict[str, Any]]:
    return {
        "groups_ids": mapper_payload("groups_ids", "group-id-mapper", "groups_ids"),
        "replacement_user_ids": mapper_payload("replacement_user_ids", "oidc-active-replacement-mapper", "replacement_user_ids"),
    }


def planned_service_account_role_mappings() -> dict[str, dict[str, list[str]]]:
    return SERVICE_ACCOUNT_ROLE_MAPPINGS


def upsert_realm(client: KeycloakAdminClient, payload: dict[str, Any]) -> None:
    realm = payload["realm"]
    response = client.http.request("GET", client.base_url + f"/admin/realms/{quote(realm)}", headers={"Authorization": f"Bearer {client.token}"})
    if response.status == 404:
        client.post("/admin/realms", payload, ok_statuses={201, 204, 409})
    elif response.status == 200:
        current = response.json() or {}
        current_theme = current.get("loginTheme") if isinstance(current, dict) else None
        if isinstance(current_theme, str) and current_theme.strip():
            payload = {**payload, "loginTheme": current_theme}
        if isinstance(current, dict) and current.get("emailTheme"):
            payload = {**payload, "emailTheme": current["emailTheme"]}
        elif payload["loginTheme"] in (DEFAULT_KEYCLOAK_LOGIN_THEME, LEGACY_KEYCLOAK_LOGIN_THEME):
            payload = {**payload, "emailTheme": payload["loginTheme"]}
        else:
            payload = {k: v for k, v in payload.items() if k != "emailTheme"}
        if isinstance(current, dict) and "registrationAllowed" in current:
            payload = {**payload, "registrationAllowed": current["registrationAllowed"]}
        client.put(f"/admin/realms/{quote(realm)}", payload)
    else:
        client._request("GET", f"/admin/realms/{quote(realm)}")


def upsert_user_profile(client: KeycloakAdminClient, realm: str) -> None:
    path = f"/admin/realms/{quote(realm)}/users/profile"
    profile = client.get(path) or {}
    if not isinstance(profile, dict):
        raise KeycloakBootstrapError("Keycloak User Profile representation is invalid.")
    attributes = profile.get("attributes")
    if attributes is None:
        attributes = []
    if not isinstance(attributes, list):
        raise KeycloakBootstrapError("Keycloak User Profile attributes representation is invalid.")

    payload = {**profile, "attributes": _merge_aurea_user_profile_attributes(attributes)}
    client.put(path, payload)


def upsert_user_profile_localization(client: KeycloakAdminClient, realm: str) -> None:
    for locale, labels in AUREA_USER_PROFILE_LOCALIZATION.items():
        path = f"/admin/realms/{quote(realm)}/localization/{quote(locale)}"
        current = client.get(path) or {}
        if not isinstance(current, dict):
            raise KeycloakBootstrapError(f"Keycloak realm localization representation is invalid: {locale}.")
        missing = {key: value for key, value in labels.items() if key not in current}
        for key, value in missing.items():
            client.put_text(f"{path}/{quote(key)}", value)


def _merge_aurea_user_profile_attributes(attributes: list[Any]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for attribute in attributes:
        if not isinstance(attribute, dict):
            continue
        name = attribute.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name in seen_names:
            continue
        seen_names.add(name)
        if name == ENTRA_MANAGERS_ATTRIBUTE:
            merged.append({**attribute, "permissions": {"view": ["admin"], "edit": []}, "multivalued": False})
        elif name in AUREA_USER_PROFILE_ATTRIBUTES:
            merged.append(_with_default_aurea_user_profile_display_name(_with_admin_user_profile_permissions(attribute)))
        else:
            merged.append(dict(attribute))

    for name in AUREA_USER_PROFILE_ATTRIBUTES:
        if name not in seen_names:
            merged.append(_with_default_aurea_user_profile_display_name(_with_admin_user_profile_permissions({"name": name})))
    if ENTRA_MANAGERS_ATTRIBUTE not in seen_names:
        merged.append({"name": ENTRA_MANAGERS_ATTRIBUTE, "permissions": {"view": ["admin"], "edit": []}, "multivalued": False})
    return merged


def _with_default_aurea_user_profile_display_name(attribute: dict[str, Any]) -> dict[str, Any]:
    display_name = attribute.get("displayName")
    if display_name is None or isinstance(display_name, str) and not display_name.strip():
        return {**attribute, "displayName": f"${{aurea.userProfile.{attribute['name']}}}"}
    return attribute


def _with_admin_user_profile_permissions(attribute: dict[str, Any]) -> dict[str, Any]:
    permissions = attribute.get("permissions")
    if not isinstance(permissions, dict):
        permissions = {}
    return {
        **attribute,
        "permissions": {
            **permissions,
            "view": _permission_with_admin(permissions.get("view")),
            "edit": _permission_with_admin(permissions.get("edit")),
        },
    }


def _permission_with_admin(value: Any) -> list[str]:
    permissions = [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
    if USER_PROFILE_ADMIN_PERMISSION not in permissions:
        permissions.append(USER_PROFILE_ADMIN_PERMISSION)
    return permissions


def set_keycloak_login_theme(client: KeycloakAdminClient, realm: str, theme: str) -> tuple[str, str]:
    if not theme.strip():
        raise KeycloakBootstrapError("Keycloak login theme cannot be empty.")
    current = client.get(f"/admin/realms/{quote(realm)}") or {}
    if not isinstance(current, dict):
        raise KeycloakBootstrapError(f"Keycloak realm representation is invalid: {realm}.")
    previous = current.get("loginTheme")
    payload = {**current, "loginTheme": theme.strip()}
    client.put(f"/admin/realms/{quote(realm)}", payload)
    return previous if isinstance(previous, str) else "", payload["loginTheme"]


def upsert_realm_roles(client: KeycloakAdminClient, realm: str) -> None:
    roles_by_name: dict[str, dict[str, Any]] = {}
    for payload in role_payloads():
        role = get_realm_role(client, realm, payload["name"])
        if role is None:
            client.post(f"/admin/realms/{quote(realm)}/roles", payload, ok_statuses={201, 204, 409})
            role = get_realm_role(client, realm, payload["name"])
        else:
            client.put(f"/admin/realms/{quote(realm)}/roles/{quote(payload['name'])}", payload)
        if role:
            roles_by_name[payload["name"]] = role
    for parent, children in COMPOSITE_ROLES.items():
        parent_role = roles_by_name.get(parent) or get_realm_role(client, realm, parent)
        child_roles = [roles_by_name.get(child) or get_realm_role(client, realm, child) for child in children]
        if not parent_role or any(child is None for child in child_roles):
            raise KeycloakBootstrapError(f"Cannot configure composite role {parent}; required role is missing.")
        client.post(f"/admin/realms/{quote(realm)}/roles-by-id/{quote(parent_role['id'])}/composites", child_roles)


def upsert_public_client_and_scopes(client: KeycloakAdminClient, realm: str) -> None:
    public_client = upsert_client(client, realm, public_client_payload())
    for mapper in public_client_mapper_payloads():
        upsert_mapper(client, f"/admin/realms/{quote(realm)}/clients/{quote(public_client['id'])}", mapper)
    scope_payloads = client_scope_payloads()
    scope_mappers = client_scope_mapper_payloads()
    for scope_name, payload in scope_payloads.items():
        scope = upsert_client_scope(client, realm, payload)
        upsert_mapper(client, f"/admin/realms/{quote(realm)}/client-scopes/{quote(scope['id'])}", scope_mappers[scope_name])
        client._request(
            "PUT",
            f"/admin/realms/{quote(realm)}/clients/{quote(public_client['id'])}/default-client-scopes/{quote(scope['id'])}",
            ok_statuses={200, 204, 409},
        )


def upsert_confidential_clients(client: KeycloakAdminClient, realm: str, env_values: dict[str, str]) -> None:
    engine_id = engine_keycloak_client_id(env_values)
    custom_engine = None
    if engine_id != DEFAULT_ENGINE_CLIENT_ID:
        # A non-default deployment already owns this client. Do not create it or overwrite its secret/settings.
        custom_engine = find_client(client, realm, engine_id)
        if (not custom_engine or custom_engine.get("enabled") is not True or custom_engine.get("publicClient") is not False
                or custom_engine.get("serviceAccountsEnabled") is not True or custom_engine.get("bearerOnly")
                or custom_engine.get("protocol") != "openid-connect"):
            raise KeycloakBootstrapError("Custom ENGINE_CLIENT_ID must identify an existing, enabled confidential OIDC client with a service account.")

    for payload in confidential_client_payloads(env_values).values():
        confidential_client = upsert_client(client, realm, payload)
        path = f"/admin/realms/{quote(realm)}/clients/{quote(confidential_client['id'])}"
        for mapper in confidential_client_mapper_payloads(payload["clientId"], engine_id):
            upsert_mapper(client, path, mapper)
    if custom_engine is not None:
        path = f"/admin/realms/{quote(realm)}/clients/{quote(custom_engine['id'])}"
        upsert_mapper(client, path, dashboards_audience_mapper_payload())


def required_admin_api_scope(client: KeycloakAdminClient, realm: str) -> dict[str, Any] | None:
    scope = find_client_scope(client, realm, ADMIN_API_SCOPE)
    if scope is None:
        version = str((client.get("/admin/serverinfo") or {}).get("systemInfo", {}).get("version", ""))
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
        if match and tuple(map(int, match.groups())) < (26, 8, 2):
            return None
        raise KeycloakBootstrapError("Required built-in kc-admin-api scope is missing.")
    return scope


def ensure_admin_api_client_scopes(client: KeycloakAdminClient, realm: str) -> None:
    scope = required_admin_api_scope(client, realm)
    if scope is None:
        return
    for name in ADMIN_API_CLIENTS:
        service = find_client(client, realm, name)
        if service is None:
            raise KeycloakBootstrapError(f"Client is missing: {name}.")
        path = f"/admin/realms/{quote(realm)}/clients/{quote(service['id'])}/default-client-scopes"
        scopes = client.get(path) or []
        if not any(item.get("id") == scope["id"] for item in scopes):
            client._request("PUT", f"{path}/{quote(scope['id'])}", ok_statuses={200, 204})
        if not any(item.get("id") == scope["id"] for item in (client.get(path) or [])):
            raise KeycloakBootstrapError(f"Failed to assign kc-admin-api to {name}.")


def assign_service_account_roles(client: KeycloakAdminClient, realm: str) -> None:
    for service_client_id, source_clients in SERVICE_ACCOUNT_ROLE_MAPPINGS.items():
        service_client = find_client(client, realm, service_client_id)
        if service_client is None:
            raise KeycloakBootstrapError(f"Client is missing: {service_client_id}.")
        service_account = client.get(f"/admin/realms/{quote(realm)}/clients/{quote(service_client['id'])}/service-account-user")
        user_id = service_account.get("id")
        for source_client_id, role_names in source_clients.items():
            if source_client_id == "realm":
                roles = []
                for role_name in role_names:
                    role = get_realm_role(client, realm, role_name)
                    if role is None:
                        raise KeycloakBootstrapError(f"Keycloak realm role is missing: {role_name}.")
                    roles.append(role)
                client.post(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}/role-mappings/realm", roles)
                continue
            source_client = find_client(client, realm, source_client_id)
            if source_client is None:
                raise KeycloakBootstrapError(f"Keycloak system client is missing: {source_client_id}.")
            roles = []
            for role_name in role_names:
                role = get_client_role(client, realm, source_client["id"], role_name)
                if role is None:
                    raise KeycloakBootstrapError(f"Keycloak role is missing: {source_client_id}/{role_name}.")
                roles.append(role)
            client.post(f"/admin/realms/{quote(realm)}/users/{quote(user_id)}/role-mappings/clients/{quote(source_client['id'])}", roles)


def register_required_actions(client: KeycloakAdminClient, realm: str) -> None:
    existing = client.get(f"/admin/realms/{quote(realm)}/authentication/required-actions") or []
    existing_ids = {item.get("providerId") or item.get("alias") for item in existing}
    existing_by_id = {item.get("providerId") or item.get("alias"): item for item in existing}
    for action_id, action in existing_by_id.items():
        if action_id not in STALE_REQUIRED_ACTION_ALIASES:
            continue
        alias = action.get("alias") or action.get("providerId")
        if action.get("enabled") is False and action.get("defaultAction") is False:
            continue
        client.put(
            f"/admin/realms/{quote(realm)}/authentication/required-actions/{quote(alias)}",
            {**action, "enabled": False, "defaultAction": False},
        )

    for payload in required_action_payloads():
        if payload["providerId"] in existing_ids:
            continue
        client.post(f"/admin/realms/{quote(realm)}/authentication/register-required-action", payload, ok_statuses={200, 201, 204, 409})
        existing_by_id[payload["providerId"]] = {"alias": payload["providerId"], **payload}

    for payload in required_action_payloads():
        action = existing_by_id.get(payload["providerId"])
        if action is None:
            continue
        alias = action.get("alias") or action.get("providerId")
        if action.get("enabled") is True and action.get("defaultAction") is False:
            continue
        client.put(
            f"/admin/realms/{quote(realm)}/authentication/required-actions/{quote(alias)}",
            {**action, "enabled": True, "defaultAction": False},
        )


def enable_passkey_required_action(client: KeycloakAdminClient, realm: str) -> None:
    existing = client.get(f"/admin/realms/{quote(realm)}/authentication/required-actions") or []
    for action in existing:
        alias = action.get("alias") or action.get("providerId")
        if alias != PASSKEY_REQUIRED_ACTION_ALIAS:
            continue
        client.put(
            f"/admin/realms/{quote(realm)}/authentication/required-actions/{quote(alias)}",
            {**action, "enabled": True, "defaultAction": False},
        )
        return
    raise KeycloakBootstrapError(
        f"Keycloak required action is not available: {PASSKEY_REQUIRED_ACTION_ALIAS}. Check that Keycloak 26.4+ is used."
    )


def required_action_payloads() -> list[dict[str, str]]:
    return [
        {"name": "Create organization", "providerId": "create-organization"},
        {"name": "Select active tenant", "providerId": "select-active-organization"},
    ]


def upsert_client(client: KeycloakAdminClient, realm: str, payload: dict[str, Any]) -> dict[str, Any]:
    existing = find_client(client, realm, payload["clientId"])
    if existing is None:
        client.post(f"/admin/realms/{quote(realm)}/clients", payload, ok_statuses={201, 204, 409})
        existing = find_client(client, realm, payload["clientId"])
        if existing is None:
            raise KeycloakBootstrapError(f"Could not create client: {payload['clientId']}.")
        return existing
    merged = {**existing, **payload}
    if "attributes" in payload:
        merged["attributes"] = {**(existing.get("attributes") or {}), **payload["attributes"]}
    client.put(f"/admin/realms/{quote(realm)}/clients/{quote(existing['id'])}", merged)
    return merged


def mcp_resource_uri(public_url: str) -> str:
    origin = normalize_public_url(public_url)
    if origin is None:
        raise KeycloakBootstrapError("AUREA_PUBLIC_URL must be an absolute http(s) origin without a path, query or fragment.")
    return origin + MCP_PATH


def upsert_mcp_oauth(client: KeycloakAdminClient, realm: str, env_values: dict[str, str]) -> None:
    if not mcp_enabled(env_values):
        upsert_mcp_dcr_policy(client, realm, enabled=False)
        return
    resource = mcp_resource_uri(env_values.get("AUREA_PUBLIC_URL", ""))
    dashboards = upsert_client(client, realm, {
        "clientId": DASHBOARDS_CLIENT,
        "attributes": {"standard.token.exchange.enabled": "true"},
    })
    upsert_client(client, realm, {
        "clientId": FEATURE_PROVIDER_AUDIENCE, "name": "Aurea Feature Provider API", "enabled": True,
        "protocol": "openid-connect", "bearerOnly": True, "publicClient": False,
        "standardFlowEnabled": False, "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False, "serviceAccountsEnabled": False,
    })
    for name, audience in MCP_AUDIENCES:
        scope = upsert_client_scope(client, realm, {
            "name": name, "protocol": "openid-connect", "type": "optional",
            "attributes": {"include.in.token.scope": "true"},
        })
        path = f"/admin/realms/{quote(realm)}/client-scopes/{quote(scope['id'])}"
        if audience:
            upsert_mapper(client, path, audience_mapper_payload("aud-" + audience, audience))
        if name in MCP_CAPABILITY_SCOPES:
            mapper = audience_mapper_payload("aud-mcp-resource", "")
            mapper["config"].pop("included.client.audience")
            mapper["config"]["included.custom.audience"] = resource + "/process" if name == MCP_PROCESS_SCOPE else resource
            upsert_mapper(client, path, mapper)
            for mapper in mcp_context_mappers():
                upsert_mapper(client, path, mapper)
            # Anonymous DCR keeps Full Scope Disabled. Explicitly permit the user's realm
            # roles, as OpenCode/dashboards already emit them and exchange compares the set.
            # Scope mappings permit emission, never grant roles to the user.
            roles = client.get(f"/admin/realms/{quote(realm)}/roles", query={"briefRepresentation": "true", "first": 0, "max": -1}) or []
            mapped = client.get(path + "/scope-mappings/realm") or []
            mapped_ids = {m["id"] for m in mapped}
            missing = [r for r in roles if r["id"] not in mapped_ids]
            if missing:
                client.post(path + "/scope-mappings/realm", missing, ok_statuses={204})
    for name in ("basic", "profile", "email", "roles"):
        attach_client_scope(client, realm, dashboards["id"], name, "default")
    # V2 resolves requested downstream scopes on the requester, not the MCP consumer.
    for name in (FEATURE_PROVIDER_SCOPE, FEATURE_PROVIDER_ACT_SCOPE, "groups_ids", "replacement_user_ids"):
        attach_client_scope(client, realm, dashboards["id"], name, "optional")
    upsert_mcp_dcr_policy(client, realm)


def mcp_context_mappers() -> list[dict[str, Any]]:
    scopes = client_scope_mapper_payloads()
    return [*confidential_client_mapper_payloads(DASHBOARDS_CLIENT), scopes["groups_ids"], scopes["replacement_user_ids"],
            mcp_realm_roles_mapper(), mcp_subject_mapper()]


def mcp_subject_mapper() -> dict[str, Any]:
    return {"name": "sub", "protocol": "openid-connect", "protocolMapper": "oidc-sub-mapper",
            "config": {"access.token.claim": "true"}}


def mcp_realm_roles_mapper() -> dict[str, Any]:
    return {
        "name": "realm-roles",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-usermodel-realm-role-mapper",
        "config": {
            "claim.name": "realm_access.roles",
            "multivalued": "true",
            "jsonType.label": "String",
            "usermodel.realmRoleMapping.rolePrefix": "",
            "access.token.claim": "true",
            "id.token.claim": "false",
            "userinfo.token.claim": "false",
        },
    }


def migrate_mcp_opencode(client: KeycloakAdminClient, realm: str, client_id: str) -> None:
    base = f"/admin/realms/{quote(realm)}/clients/{quote(client_id)}"
    for kind in ("default", "optional"):
        for scope in client.get(base + f"/{kind}-client-scopes") or []:
            if scope["name"] in ("groups_ids", "replacement_user_ids") or (kind == "default" and scope["name"] == MCP_SCOPE):
                client._request("DELETE", base + f"/{kind}-client-scopes/{quote(scope['id'])}", ok_statuses={204})
    for mapper in client.get(base + "/protocol-mappers/models") or []:
        if mapper.get("protocolMapper") == "oidc-active-tenant-mapper":
            client._request("DELETE", base + f"/protocol-mappers/models/{quote(mapper['id'])}", ok_statuses={204})


def upsert_mcp_dcr_policy(client: KeycloakAdminClient, realm: str, enabled: bool = True) -> None:
    base = f"/admin/realms/{quote(realm)}"
    components = client.get(base + "/components", query={"type": DCR_POLICY_TYPE}) or []
    anonymous = [c for c in components if c.get("subType") == "anonymous"]
    if not enabled:
        # Retain the existing custom policy: it also locks registration-token updates.
        for component in anonymous:
            field, values = {
                "trusted-hosts": ("trusted-hosts", MCP_TRUSTED_HOSTS),
                "allowed-client-templates": ("allowed-client-scopes", (MCP_SCOPE,)),
            }.get(component["providerId"], (None, ()))
            config = component.get("config", {})
            if field and any(value in config.get(field, []) for value in values):
                config = {**config, field: [v for v in config[field] if v not in values]}
                client.put(base + "/components/" + quote(component["id"]), {**component, "config": config})
        return

    # Close Aurea's anonymous path before repairing a partially missing chain.
    for component in anonymous:
        field = {"trusted-hosts": "trusted-hosts", "allowed-client-templates": "allowed-client-scopes"}.get(component["providerId"])
        config = component.get("config", {})
        if field and config.get(field):
            config = {**config, field: []}
            try:
                client.put(base + "/components/" + quote(component["id"]), {**component, "config": config})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not close anonymous DCR policy {component['providerId']} before reconciliation: {exc}") from exc

    for provider_id, name, config in DCR_REQUIRED_POLICIES:
        matches = [c for c in anonymous if c.get("providerId") == provider_id]
        if not matches:
            payload = {"name": name, "providerId": provider_id, "providerType": DCR_POLICY_TYPE,
                       "subType": "anonymous", "config": config}
            try:
                client.post(base + "/components", payload, ok_statuses={201, 409})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not create anonymous DCR policy {provider_id}: {exc}") from exc

    components = client.get(base + "/components", query={"type": DCR_POLICY_TYPE}) or []
    anonymous = [c for c in components if c.get("subType") == "anonymous"]
    for provider_id, _, _ in DCR_REQUIRED_POLICIES:
        if not any(c.get("providerId") == provider_id for c in anonymous):
            raise KeycloakBootstrapError(f"Anonymous DCR policy {provider_id} is missing after reconciliation.")
    for component in anonymous:
        if component["providerId"] == "allowed-client-templates":
            config = {**component.get("config", {}), "allowed-client-scopes": [], "allow-default-scopes": ["true"]}
            try:
                client.put(base + "/components/" + quote(component["id"]), {**component, "config": config})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not update anonymous DCR policy allowed-client-templates: {exc}") from exc

    # Install the restrictive provider before opening the trusted registration path.
    # An old image missing this provider must fail without changing Trusted Hosts.
    payload = {"name": "Aurea MCP anonymous registration", "providerId": MCP_DCR_PROVIDER,
               "providerType": DCR_POLICY_TYPE, "subType": "anonymous", "config": {}}
    current = [c for c in anonymous if c["providerId"] == payload["providerId"]]
    if not current:
        try:
            client.post(base + "/components", payload, ok_statuses={201, 409})
        except KeycloakBootstrapError as exc:
            raise KeycloakBootstrapError(f"Could not create anonymous DCR policy {MCP_DCR_PROVIDER}: {exc}") from exc
        components = client.get(base + "/components", query={"type": DCR_POLICY_TYPE}) or []
        anonymous = [c for c in components if c.get("subType") == "anonymous"]
        current = [c for c in anonymous if c.get("providerId") == MCP_DCR_PROVIDER]
        if not current:
            raise KeycloakBootstrapError(f"Anonymous DCR policy {MCP_DCR_PROVIDER} is missing after creation.")
    for component in current:
        if any(component.get(field) != payload[field] for field in ("name", "providerType", "subType", "config")):
            try:
                client.put(base + "/components/" + quote(component["id"]), {**component, **payload})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not update anonymous DCR policy {MCP_DCR_PROVIDER}: {exc}") from exc
    for component in anonymous:
        if component["providerId"] == "trusted-hosts":
            config = {**component.get("config", {}), "trusted-hosts": list(MCP_TRUSTED_HOSTS),
                      "host-sending-registration-request-must-match": ["false"], "client-uris-must-match": ["true"]}
            try:
                client.put(base + "/components/" + quote(component["id"]), {**component, "config": config})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not update anonymous DCR policy trusted-hosts: {exc}") from exc
        elif component["providerId"] == "allowed-client-templates":
            config = {**component.get("config", {}), "allowed-client-scopes": [MCP_SCOPE], "allow-default-scopes": ["true"]}
            try:
                client.put(base + "/components/" + quote(component["id"]), {**component, "config": config})
            except KeycloakBootstrapError as exc:
                raise KeycloakBootstrapError(f"Could not update anonymous DCR policy allowed-client-templates: {exc}") from exc

    components = client.get(base + "/components", query={"type": DCR_POLICY_TYPE}) or []
    anonymous = [c for c in components if c.get("subType") == "anonymous"]
    for provider_id, _, _ in [*DCR_REQUIRED_POLICIES, (MCP_DCR_PROVIDER, "", {})]:
        matches = [c for c in anonymous if c.get("providerId") == provider_id]
        if not matches:
            raise KeycloakBootstrapError(f"Anonymous DCR policy {provider_id} is missing after reconciliation.")
    hosts = [c.get("config", {}) for c in anonymous if c["providerId"] == "trusted-hosts"]
    if any(not isinstance(config.get("trusted-hosts"), list)
           or sorted(config["trusted-hosts"]) != sorted(MCP_TRUSTED_HOSTS)
           or config.get("host-sending-registration-request-must-match") != ["false"]
           or config.get("client-uris-must-match") != ["true"] for config in hosts):
        actual = [{key: config.get(key) for key in (
            "trusted-hosts", "host-sending-registration-request-must-match", "client-uris-must-match")}
                  for config in hosts]
        raise KeycloakBootstrapError(
            f"Anonymous DCR policy trusted-hosts has an invalid Aurea MCP configuration after reconciliation: {actual!r}.")
    scopes = [c.get("config", {}) for c in anonymous if c["providerId"] == "allowed-client-templates"]
    if any(config.get("allowed-client-scopes") != [MCP_SCOPE]
           or config.get("allow-default-scopes") != ["true"] for config in scopes):
        raise KeycloakBootstrapError("Anonymous DCR policy allowed-client-templates has an invalid Aurea MCP scope configuration after reconciliation.")


def attach_client_scope(client: KeycloakAdminClient, realm: str, client_id: str, scope_name: str, kind: str) -> None:
    scope = find_client_scope(client, realm, scope_name)
    if scope is None:
        raise KeycloakBootstrapError(f"Required MCP scope is missing: {scope_name}. Run aurea keycloak bootstrap first.")
    client._request("PUT", f"/admin/realms/{quote(realm)}/clients/{quote(client_id)}/{kind}-client-scopes/{quote(scope['id'])}",
                    ok_statuses={200, 204, 409})


def mcp_redirect_uri(value: str | None) -> str:
    uri = "http://127.0.0.1:19876/mcp/oauth/callback" if value is None else value
    try:
        url = urllib.parse.urlsplit(uri)
        loopback = url.hostname == "localhost"
        if url.hostname and not loopback:
            try:
                loopback = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                pass
        if (not url.hostname or url.username is not None or url.password is not None
                or "#" in uri or "*" in urllib.parse.unquote(uri)
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri)
                or (url.port is not None and url.port < 1)
                or not (url.scheme == "https" or url.scheme == "http" and loopback)):
            raise ValueError()
    except ValueError:
        raise KeycloakBootstrapError("Redirect URI must be an exact HTTPS or HTTP loopback URL, without credentials, fragments or wildcards.") from None
    return uri


def require_mcp_infrastructure(client: KeycloakAdminClient, realm: str, resource: str, requested_scopes: tuple[str, ...] = (MCP_SCOPE,)) -> None:
    """Read-only checks before creating/updating a consumer; never repair server infrastructure here."""
    def require(condition: bool, description: str) -> None:
        if not condition:
            raise KeycloakBootstrapError(f"Aurea MCP infrastructure is missing or inconsistent: {description}. Run aurea keycloak bootstrap first.")

    base = f"/admin/realms/{quote(realm)}"
    scopes = {scope["name"]: scope for scope in client.get(base + "/client-scopes") or []}
    application_requested = any(name in MCP_APPLICATION_SCOPES for name in requested_scopes)
    downstream_scopes = (FEATURE_PROVIDER_SCOPE,) if application_requested else ()
    if MCP_ACT_SCOPE in requested_scopes:
        downstream_scopes += (FEATURE_PROVIDER_ACT_SCOPE,)
    for name in (*requested_scopes, *downstream_scopes, "basic", "profile", "email", "roles", "groups_ids", "replacement_user_ids"):
        require(name in scopes and scopes[name].get("protocol") == "openid-connect", f"scope {name}")

    def has_mapper(mappers, provider, **settings):
        return any(m.get("protocolMapper") == provider and (m.get("config") or {}).get("access.token.claim") == "true"
                   and all((m.get("config") or {}).get(k) == v for k, v in settings.items()) for m in mappers)

    for name, audience in MCP_AUDIENCES:
        if name not in (*requested_scopes, *downstream_scopes):
            continue
        scope = scopes[name]
        require((scope.get("attributes") or {}).get("include.in.token.scope") == "true", f"token scope {name}")
        mappers = client.get(base + f"/client-scopes/{quote(scope['id'])}/protocol-mappers/models") or []
        if audience:
            require(has_mapper(mappers, "oidc-audience-mapper", **{"included.client.audience": audience}), f"audience {audience}")
        if name in MCP_CAPABILITY_SCOPES:
            expected_resource = resource + "/process" if name == MCP_PROCESS_SCOPE else resource
            require(has_mapper(mappers, "oidc-audience-mapper", **{"included.custom.audience": expected_resource}), "canonical MCP audience (AUREA_PUBLIC_URL)")
            for mapper in mcp_context_mappers():
                require(any(m.get("protocolMapper") == mapper["protocolMapper"]
                            and all((m.get("config") or {}).get(k, "" if k == "usermodel.realmRoleMapping.rolePrefix" else None) == v
                                    for k, v in mapper["config"].items())
                            for m in mappers), f"shared MCP mapper {mapper['protocolMapper']}")
            mapped_roles = client.get(base + f"/client-scopes/{quote(scope['id'])}/scope-mappings/realm") or []
            require({name for name, _ in REALM_ROLES} <= {role.get("name") for role in mapped_roles},
                    "MCP realm role scope mappings")
    for name, provider in (("groups_ids", "group-id-mapper"), ("replacement_user_ids", "oidc-active-replacement-mapper")):
        mappers = client.get(base + f"/client-scopes/{quote(scopes[name]['id'])}/protocol-mappers/models") or []
        require(has_mapper(mappers, provider, **{"claim.name": name}), f"claim mapper {name}")

    if not application_requested:
        return  # Process MCP invokes local services; it has no token-exchange requester.
    requester = find_client(client, realm, DASHBOARDS_CLIENT)
    require(requester is not None, "aurea-dashboards requester")
    require(requester.get("enabled") and requester.get("publicClient") is False
            and requester.get("protocol") == "openid-connect"
            and requester.get("clientAuthenticatorType") == "client-secret"
            and (requester.get("attributes") or {}).get("standard.token.exchange.enabled") == "true", "confidential Standard Token Exchange V2 requester")
    requester_path = base + f"/clients/{quote(requester['id'])}"
    defaults = {s["name"] for s in client.get(requester_path + "/default-client-scopes") or []}
    optional = {s["name"] for s in client.get(requester_path + "/optional-client-scopes") or []}
    require({"basic", "profile", "email", "roles"} <= defaults, "requester identity/role scope attachments")
    require({*downstream_scopes, "groups_ids", "replacement_user_ids"} <= defaults | optional, "requester downstream scope attachments")
    require(has_mapper(client.get(requester_path + "/protocol-mappers/models") or [], "oidc-active-tenant-mapper"), "requester active organization mapper")
    target = find_client(client, realm, FEATURE_PROVIDER_AUDIENCE)
    require(target is not None and target.get("enabled") and target.get("bearerOnly")
            and target.get("protocol") == "openid-connect", "aurea-feature-provider-api resource-only client")


def upsert_mcp_client(client: KeycloakAdminClient, realm: str, preset: str, resource: str, redirect_uri: str | None = None,
                      requested_scopes: tuple[str, ...] = OPENCODE_DEFAULT_SCOPES) -> str:
    """Explicit external-consumer registration; never called by installation/bootstrap."""
    if preset != "opencode":
        raise KeycloakBootstrapError(f"Unsupported MCP client preset: {preset}")
    redirect = mcp_redirect_uri(redirect_uri)
    if not requested_scopes or any(name not in MCP_CAPABILITY_SCOPES for name in requested_scopes):
        raise KeycloakBootstrapError("Unsupported MCP capability scope.")
    if not resource.endswith("/mcp"):
        raise KeycloakBootstrapError("MCP resource must be the Application MCP canonical URI.")
    require_mcp_infrastructure(client, realm, resource, requested_scopes)
    mcp = upsert_client(client, realm, {
        "clientId": "aurea-mcp-opencode",
        "name": "Aurea MCP — OpenCode", "enabled": True,
        "protocol": "openid-connect", "publicClient": True, "standardFlowEnabled": True,
        "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False, "authorizationServicesEnabled": False,
        "redirectUris": [redirect], "webOrigins": [],
        "attributes": {"pkce.code.challenge.method": "S256", "use.refresh.tokens": "true"},
    })
    migrate_mcp_opencode(client, realm, mcp["id"])
    # Explicit registration is least-privilege even when a trusted client is reconfigured.
    base = f"/admin/realms/{quote(realm)}/clients/{quote(mcp['id'])}"
    for kind in ("default", "optional"):
        for attached in client.get(base + f"/{kind}-client-scopes") or []:
            if (kind == "default" and attached["name"] == "roles") or (attached["name"] in MCP_CAPABILITY_SCOPES and (kind == "default" or attached["name"] not in requested_scopes)):
                client._request("DELETE", base + f"/{kind}-client-scopes/{quote(attached['id'])}", ok_statuses={204})
    for name in requested_scopes:
        attach_client_scope(client, realm, mcp["id"], name, "optional")
    for name in ("basic", "profile", "email"):
        attach_client_scope(client, realm, mcp["id"], name, "default")
    return mcp["clientId"]


def upsert_client_scope(client: KeycloakAdminClient, realm: str, payload: dict[str, Any]) -> dict[str, Any]:
    existing = find_client_scope(client, realm, payload["name"])
    if existing is None:
        client.post(f"/admin/realms/{quote(realm)}/client-scopes", payload, ok_statuses={201, 204, 409})
        existing = find_client_scope(client, realm, payload["name"])
        if existing is None:
            raise KeycloakBootstrapError(f"Could not create client scope: {payload['name']}.")
        return existing
    merged = {**existing, **payload}
    if "attributes" in payload:
        merged["attributes"] = {**(existing.get("attributes") or {}), **payload["attributes"]}
    client.put(f"/admin/realms/{quote(realm)}/client-scopes/{quote(existing['id'])}", merged)
    return merged


def upsert_mapper(client: KeycloakAdminClient, base_path: str, payload: dict[str, Any]) -> None:
    existing = client.get(base_path + "/protocol-mappers/models") or []
    current = next((item for item in existing if item.get("name") == payload["name"]), None)
    if current:
        client.put(base_path + f"/protocol-mappers/models/{quote(current['id'])}", {**current, **payload})
    else:
        client.post(base_path + "/protocol-mappers/models", payload, ok_statuses={201, 204, 409})


def find_client(client: KeycloakAdminClient, realm: str, client_id: str) -> dict[str, Any] | None:
    clients = client.get(f"/admin/realms/{quote(realm)}/clients", query={"clientId": client_id}) or []
    return next((item for item in clients if item.get("clientId") == client_id), None)


def find_client_scope(client: KeycloakAdminClient, realm: str, name: str) -> dict[str, Any] | None:
    scopes = client.get(f"/admin/realms/{quote(realm)}/client-scopes") or []
    return next((item for item in scopes if item.get("name") == name), None)


def get_realm_role(client: KeycloakAdminClient, realm: str, name: str) -> dict[str, Any] | None:
    response = client.http.request("GET", client.base_url + f"/admin/realms/{quote(realm)}/roles/{quote(name)}", headers={"Authorization": f"Bearer {client.token}"})
    if response.status == 404:
        return None
    if response.status != 200:
        client._request("GET", f"/admin/realms/{quote(realm)}/roles/{quote(name)}")
    return response.json()


def get_client_role(client: KeycloakAdminClient, realm: str, client_uuid: str, name: str) -> dict[str, Any] | None:
    response = client.http.request("GET", client.base_url + f"/admin/realms/{quote(realm)}/clients/{quote(client_uuid)}/roles/{quote(name)}", headers={"Authorization": f"Bearer {client.token}"})
    if response.status == 404:
        return None
    if response.status != 200:
        client._request("GET", f"/admin/realms/{quote(realm)}/clients/{quote(client_uuid)}/roles/{quote(name)}")
    return response.json()


def quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _missing_provider_from_response(response: HttpResponse) -> str:
    body = response.body.decode("utf-8", errors="replace")
    for provider in [
        MCP_DCR_PROVIDER,
        "oidc-active-tenant-mapper",
        "group-id-mapper",
        "oidc-active-replacement-mapper",
        "create-organization",
        "select-active-organization",
    ]:
        if provider in body:
            return provider
    return ""


def _response_error_details(response: HttpResponse) -> str:
    if not response.body:
        return ""
    body = response.body.decode("utf-8", errors="replace").strip()
    if not body:
        return ""
    return f" Response body: {_redact_keycloak_diagnostic(body)}"


def print_auth_error(error: KeycloakAuthError | None = None) -> None:
    print("Could not authenticate to Keycloak master realm.")
    if error and str(error):
        print(str(error))
    print("Check KEYCLOAK_ADMIN_USERNAME / KEYCLOAK_ADMIN_PASSWORD.")
    print()
    print("Possible causes:")
    print("- Keycloak was initialized before bootstrap admin variables were configured.")
    print("- An existing PostgreSQL named volume already contains the Keycloak master realm.")
    print("- Shell environment variables override values from .env.")
    print()
    print("Check:")
    print("  aurea doctor")
    print("  docker volume ls | grep aurea-postgresql-data")
    print("  docker compose logs aurea-keycloak --tail 200")
    print()
    print("If this is only a disposable test environment, see the documentation section:")
    print("  Resetting a test installation")


def print_keycloak_unavailable_error(*, local_proxy: bool = False) -> None:
    print("Keycloak is not available yet.")
    print("Start Keycloak first:")
    print("  aurea up aurea-keycloak aurea-proxy" if local_proxy else "  aurea up aurea-keycloak")
    if local_proxy:
        print("Check local proxy/Keycloak logs; no public endpoint fallback was attempted:")
        print("  docker compose logs aurea-proxy aurea-keycloak --tail 200")
    print("Then run:")
    print("  aurea keycloak bootstrap")
