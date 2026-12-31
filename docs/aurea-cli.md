# Aurea CLI

`aurea` is the local CLI for `aurea-bootstrap`.

## Upgrading historical installations

This checkout runs targets with `compose_bundle: v5`. The first numbered v5 release is `2026.10.1`. `./aurea target show <version>` reads historical metadata and reports `deployable: false` for an unsupported bundle even if the original manifest allowed deployment. `target use-latest` skips unsupported and withdrawn releases. If `current-release` still points to an old bundle, follow the procedure below before selecting a new target.

1. Read the [Upgrade Notes](https://docs.aurea.software/release-notes/upgrade-notes) for the installed and intended releases. Record the current Git branch or commit and active target. Back up the databases, volumes, `.env`, keys and local overrides using the tools for the installed version. Keep a verified copy outside the checkout. Resolve any local Git changes before switching versions.
2. Use the matching Bootstrap tag for historical maintenance. Check that the tag and images exist in your distribution. Some historical entries contain only release notes; the public catalog may lack older releases entirely. If a required tag or image is missing, obtain the corresponding historical distribution before proceeding.
3. Use the migration instructions applicable to the installation. For the legacy tenant/notification migration, use `2026.08.1` (the original `2026.08.0` Git tag still contains v3). For Engine RLS, use `2026.10.0`, the last v4 release. For example, to inspect that checkout:

   ```bash
   git fetch origin --tags
   git switch --detach 2026.10.0
   ./aurea target show 2026.10.0
   ```

   Run `./aurea` from the checked-out directory. Switching Git revisions leaves `current-release`, generated Compose files and the running installation in place. Select the historical target and run the relevant steps in the Upgrade Notes explicitly. Git checkout alone performs no data migration.
4. After verification, return with `git switch <original-branch>` (or `git switch --detach <original-commit>` for a detached checkout). Select the intended v5 release with `./aurea target use <version>`, check `./aurea target show`, and complete the release prerequisites before pulling and applying. Review local overrides for references to the retired Features database. The CLI does not choose intermediate releases for you.

## Required intermediate releases

The list of required intermediate releases is currently empty. Bootstrap skips container inspection for this check when the list is empty, the target is a channel (including `dev` and `experimental`), or no required release precedes the target.

For a numbered update, Bootstrap compares `YYYY.MM.PATCH` components numerically. If `source < required release < target`, `aurea install`, `aurea up` (including `--pull` and selected services) and `aurea target apply` stop before changing services. Release Manager uses the same `target apply` check. The error identifies the first required release. Select it with `./aurea target use <version>`, follow its [Upgrade Notes](https://docs.aurea.software/release-notes/upgrade-notes) and complete that deployment before retrying the intended target. Repeat if another step is required. Bootstrap never performs several updates automatically.

`current-release` and the generated `compose.yaml` describe the prepared target. On a configured installation, `target use` and `target use-latest` can warn about a skipped release while still preparing that target. `target refresh`, `target fingerprint` and `pull` remain preparation steps. Pulling new images leaves the existing containers’ image references unchanged.

Bootstrap reads `Config.Image` from the current Compose project's `aurea-admin`, `aurea-gateway` and `aurea-discovery` containers, including stopped replicas. It ignores one-off containers. All three services and all their replicas must have the same numbered tag. Missing containers (including after `docker compose down`), mixed versions, channel tags and digest-only references produce a warning and allow the operation to continue. A runtime inspection failure produces a separate warning. On an existing installation, verify the upgrade path before proceeding. A new installation has no previous release to apply.

Standard `docker compose pull` and `docker compose up -d` still work. Direct Compose commands bypass this check. On the next checked operation, Bootstrap reads the containers then present, including those created by Compose directly. Image tags alone cannot confirm database migrations or service readiness.

## Commands

```bash
aurea init
aurea install
aurea pull
aurea backup create
aurea backup restore /backup/aurea/aurea-backup-YYYYMMDD-HHMMSS.tar.gz
aurea db bootstrap
aurea db configure-fdw
aurea db configure-message-queue
aurea verify-rls-engine
aurea keycloak bootstrap
aurea keycloak seed
aurea doctor
aurea doctor --verbose
aurea doctor --color auto|always|never
aurea env repair features
aurea env repair quote-whitespace
aurea target refresh
```

`aurea init` prepares a default production configuration for the latest deployable release. The standard flow enables managed PostgreSQL and BPMN services, uses the internal `aurea-proxy`, and sets `AUREA_PUBLIC_URL` to the detected host with the internal proxy port, for example `http://hostname:8780`.

After showing the configuration summary, choose `Use this configuration` to write `.env`, or `Open advanced configuration` to choose the target, environment, BPMN, local OCR, the local language model, PostgreSQL mode, database naming, and internal proxy port and public URL manually.

The initial summary is a proposal of standard settings, not the final advanced configuration. Advanced configuration ends with a final summary and explicit confirmation before writing `.env`. A missing `.env` during the first target selection is normal. Ordinary secrets can be preserved or regenerated. Installation encryption keys are never regenerated during re-init; invalid existing keys stop replacement of the configuration.

It does not start containers automatically. After it finishes, run `aurea doctor`.

### First installation and Docker authentication

After preparing the checkout with `aurea-get` for your selected distribution, continue with:

```bash
aurea init
aurea doctor
aurea install
aurea doctor
```

Registry login is needed only for images that require authentication. `aurea-get` can configure registry login when needed; repeating it is not a standard installation step. If Doctor reports a registry access problem, verify that Aurea runs as the same system user and with the same `HOME` and `DOCKER_CONFIG` used by `aurea-get`. Git credentials do not authenticate Docker, and credentials stored by root or another user are not automatically available to the Aurea user. If `credsStore` or `credHelpers` is configured, the corresponding `docker-credential-*` program and credential store must also be accessible to that user. Never paste `config.json` auth values, tokens or passwords into diagnostics.

During installation, Release Manager can receive saved HTTPS Git credentials for the checkout origin and independently saved registry credentials for the selected release. Registry credentials can come from Docker auth entries, configured credential helpers or supported Podman auth files. Existing registry credentials in Release Manager are preserved; use explicit login to rotate them. If a custom credential store or repository-scoped Podman credential cannot be synchronized, configure access in Release Manager separately. Public repositories and images do not require credentials.

Doctor and installation preflight verify effective Compose image manifests (including the client in the inactive `tools` profile and image overrides) using `skopeo inspect --raw` when available. It reads the top-level manifest or OCI index without retrieving every architecture's manifest. The quick installer installs Skopeo for both Docker and Podman. No image layers are downloaded. Each manifest check has a 30-second timeout and the image checks have a five-minute total budget. A timeout means readiness is unverified, not that the image is missing; authentication, missing manifests and network errors remain distinct.

Skopeo uses the same Docker auth file as Docker CLI (`DOCKER_CONFIG/config.json` or `~/.docker/config.json`), without falling back to unrelated Podman credentials. With Podman, native authentication (including `REGISTRY_AUTH_FILE`) is preserved unless an explicit Docker config is selected. Without Skopeo or when Docker uses a credential helper, the CLI uses `docker manifest inspect` to preserve Docker's authentication behavior. Podman 5.4 can reject single OCI manifests with `Treating single images as manifest lists is not implemented`; in that specific case Skopeo is required. Install it with `dnf install skopeo` or `apt install skopeo`. Cached images do not bypass fresh registry verification, and other manifest errors are not bypassed.

Compose bundle v5 uses the `json-file` logging driver for every service, including the temporary PostgreSQL client. Docker supports it directly and Podman maps it to `k8s-file`. Only the portable `max-size: 20m` option is set: neither Docker's `local` driver nor its `max-file` option is supported by Podman 5.4. Docker defaults to one log file; Podman's bounded log handling differs, so this is a size limit rather than a guarantee of five archived files. Application log files retain their own rotation. The change takes effect when containers are recreated, not in already-running containers, and does not override explicit logging choices in local Compose overrides.

Installation preflight performs the same metadata-only verification, without redundant pulls. Actual downloads happen in installation stages and `aurea pull`, with layer progress and no fixed two-minute download limit. The PostgreSQL client is downloaded in the database preparation stage before database changes. Doctor's database queries explicitly disable implicit Compose pulls; if a live database check needs a client image absent from local cache, it reports the check as unverified rather than downloading it or returning a false OK. Download it explicitly with `aurea pull postgresql_client`, or continue with `aurea install`, then rerun Doctor.

Before provisioning, maintenance connectivity, PostgreSQL version, administrative privileges and `postgres_fdw` availability remain critical. Service databases/roles, configured FDW and Engine schema owned by the installer are deferred. Without maintenance access, prepared service connections still require validation. Runtime Keycloak objects are checked after installation starts. Stage detection uses existing Compose containers (including stopped ones) or `.aurea/installation-started`, written when database preparation begins. Failed/partial installations remain subject to runtime diagnostics; a failed readiness check cannot produce an overall success.

`access forbidden`, authorization failures and missing images stop the PostgreSQL readiness loop immediately. Database startup/refused connections use bounded retries; exhaustion includes the last error. A client execution failure produces one root cause and explicitly marks dependent tests as not executed, rather than reporting every database as broken. Installer failure output includes the cause, recommended action and the full redacted log under `.aurea/logs/install-*.log`. Doctor supports `--no-color`; the installer retains plain output for non-interactive terminals and `NO_COLOR`.

When `.env` already exists and you choose to back it up and replace it, `aurea init` uses current `.env` values as prompt defaults where possible. It also preserves existing generated secrets from the previous `.env`. Missing ordinary generated secrets are created as needed, but existing non-empty secret values are reused and are not printed to the console. Missing encryption keys are never generated during re-init. `aurea init --force` replaces the whole `.env`; it is not a safe command for adding one missing variable. Use a targeted `aurea env repair ...` command or `aurea env set` instead. A timestamped `.env.<timestamp>.bak` copy is created before replacement.

### Installation encryption keys

A new `.env` receives four independent random Base64-encoded 32-byte AES keys:
`ADMIN_ENCRYPTION_KEY`, `DASHBOARDS_CREDENTIALS_ENCRYPTION_KEY`,
`MODELER_ENCRYPTION_KEY` and `AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_BASE64`.
Keep them with the corresponding database backups. Reusing an existing database
requires restoring its original key, even when creating a new `.env`.

Re-init (including `--force` and regeneration of passwords) preserves all existing
encryption keys. Invalid values stop replacement of `.env`; missing or empty keys
are not generated automatically. Doctor reports missing keys with first-use commands.
Only after confirming that the corresponding key has never been used, run the applicable command:

```bash
aurea env set ADMIN_ENCRYPTION_KEY "$(openssl rand -base64 32)"
aurea env set DASHBOARDS_CREDENTIALS_ENCRYPTION_KEY "$(openssl rand -base64 32)"
aurea env set MODELER_ENCRYPTION_KEY "$(openssl rand -base64 32)"
aurea env set AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_BASE64 "$(openssl rand -base64 32)"
```

These commands use OpenSSL on the host to generate independent keys. `aurea env set`
is a general-purpose editor and replaces an existing value if present. Run a
command only for a missing key on confirmed first use; never repeat it for an
existing key. If a key was used before or its history is uncertain, restore the
original from a protected backup instead. Use a private shell without tracing or
session logging because the value is passed as a process argument.
`aurea install`, `aurea up` and `aurea target apply` do not generate keys.

The Engine Credentials grants key is shared by Engine and Process Engine, including
all replicas. Preserve its original identifier as well as the key.

Grant settings follow the same deployment-to-service mapping as other Compose
settings (for example, `DASHBOARDS_CREDENTIALS_ENCRYPTION_KEY` becomes
`CREDENTIALS_ENCRYPTION_KEY` in Dashboard). Bootstrap's `.env` names all engine
grant settings `AUREA_ENGINE_CREDENTIALS_GRANTS_*`; both services read only
the shorter `CREDENTIALS_GRANTS_*` names:

```yaml
CREDENTIALS_GRANTS_MASTER_KEY_BASE64: ${AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_BASE64:-}
CREDENTIALS_GRANTS_MASTER_KEY_ID: ${AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_ID:-engine-key-v1}
```

Process-engine additionally receives the engine's actual technical client identity:

```yaml
CREDENTIALS_GRANTS_ENGINE_CLIENT_ID: ${ENGINE_CLIENT_ID}
```

Engine's `KEYCLOAK_CLIENT_ID` uses that same existing `ENGINE_CLIENT_ID`. It is not
the administrator JWT's azp or process-engine's own client. No second secret such
as `PROCESS_ENGINE_MASTER_KEY` or new `.env` alias exists. Process-engine still uses
`TASKS_CLIENT_SECRET` for its own Keycloak client (`aurea-tasks`, the stable technical identity retained by Process Engine); **ENGINE_CLIENT_SECRET is not
passed to it**. Custom ENGINE_CLIENT_ID is preserved on reinitialization.
Only these two services receive the grants master; Dashboard keeps its separate
Credentials encryption key. Optional engine HTTP tuning below is engine-only.

`aurea keycloak bootstrap` adds or updates the `aud-aurea-dashboards` access-token
mapper on the engine client. A custom `ENGINE_CLIENT_ID` must already exist as an
enabled confidential OIDC client with a service account; bootstrap only manages
its mapper, not its client settings, secret or roles. `aurea doctor` reports a
missing or outdated mapper without repairing it or testing a live engine token.
After running bootstrap, the new audience appears when the engine obtains a fresh
token. If Dashboard overrides `CREDENTIAL_GRANTS_AUDIENCE`, configure that custom
audience separately.

These names belong to different configuration layers, not runtime aliases. There
are no compatibility fallbacks. Use an engine image supporting the service-local
names. `AUREA_ENGINE_CREDENTIALS_GRANTS_MASTER_KEY_ID` is optional and defaults to
`engine-key-v1`; retain a previously configured custom identifier. Optional tuning
also uses the same mapping and does not require extra `.env` entries:

| Bootstrap `.env` | Engine environment | Default |
| --- | --- | --- |
| `AUREA_ENGINE_CREDENTIALS_GRANTS_CONNECT_TIMEOUT_MS` | `CREDENTIALS_GRANTS_CONNECT_TIMEOUT_MS` | `5000` |
| `AUREA_ENGINE_CREDENTIALS_GRANTS_RESPONSE_TIMEOUT_MS` | `CREDENTIALS_GRANTS_RESPONSE_TIMEOUT_MS` | `10000` |
| `AUREA_ENGINE_CREDENTIALS_GRANTS_MAX_RESPONSE_BYTES` | `CREDENTIALS_GRANTS_MAX_RESPONSE_BYTES` | `65536` |

Reinitialization preserves existing optional grant settings. Doctor compares the
prefixed deployment values against the corresponding short Compose/container
names; it never treats one layer's names as aliases in the other layer.

After configuration changes, explicitly run `aurea target refresh` and
`aurea env validate`, then recreate **engine and process-engine containers on every replica** through the normal
deployment workflow. A container restart alone does not apply changed Compose
environment variables. Target refresh regenerates the root `compose.yaml` from
the selected bundle; do not maintain a separate hand-edited copy.

No new Dashboard address configuration is needed for standard v5: the engine
image already supplies `AUREA_DASHBOARD_BASE_URL=http://aurea-dashboards:8080`.
Only nonstandard deployments need a Compose override. Dashboard does not need a
self-URL for direct HTTP(S) grant resolution.

Process-engine generates/encrypts persistent P-256 resource keys and administers
grant create/get/revoke with the current administrator **user JWT**; it can now
decrypt connection private keys for validation, but **never calls resolve or
receives Credentials passwords**. Protect its deployment/process/debug access
accordingly. Engine resolves using its technical JWT and signed request; no new
engine HTTP API is needed. Local detach does not revoke a Dashboard grant.
Revocation blocks future retrieval, not a disclosed password or an existing session;
external credential rotation/session termination is a separate incident action.
For active v5 engine services, Doctor checks effective Compose settings, shell
and Compose overrides, locally cached image defaults, and (when runtime checks
are enabled) the environment of every running replica **of both services**. It
compares process-engine's key/key ID against engine, and the target client against
ENGINE_CLIENT_ID/engine KEYCLOAK_CLIENT_ID; Compose overrides and stale/different
replicas are reported, not silently reconciled. Missing keys are warnings
because unrelated engine functions can start; nonempty invalid keys
and propagation mismatches are failures. Image/container inspection is read-only:
missing cache/services leave dependent checks unverified, never trigger downloads,
generation, target refresh or service recreation. A missing URL mapping in Compose
is not an error when the image supplies it. These checks do not prove decryption
of existing database records; JVM key-property overrides are explicitly marked
unverified rather than treated as proof of the selected key. A running key missing
from the durable deployment configuration is drift, not a suggestion to generate
a replacement: restore the original key before recreating containers.

### Targeted environment repairs

For a configuration that is missing Features variables, use the non-destructive repair command:

```bash
aurea env repair features
aurea env validate
aurea install
```

The command takes a database service parameter and adds only its missing values. Supported services are `admin`, `dashboards`, `engine`, `features`, `keycloak` and `modeler`:

```bash
aurea env repair admin
aurea env repair dashboards
aurea env repair engine
aurea env repair features
aurea env repair keycloak
aurea env repair modeler
```

It keeps existing `.env` entries unchanged. After PostgreSQL administrative access is available, `aurea install` creates missing databases and roles idempotently.

For Admin, Dashboards, Engine and Modeler with separate runtime and Liquibase logins, provisioning leaves runtime read access to `public.databasechangelog` and `public.databasechangeloglock` and revokes `INSERT`, `UPDATE` and `DELETE`. On a fresh database these tables inherit default privileges when Liquibase creates them, so `aurea install` revokes those writes after migrations finish.

With the `bpmn` profile, Features connects to `ENGINE_DATABASE_URL` with its own `FEATURES_DATABASE_USERNAME` / `FEATURES_DATABASE_PASSWORD`. Its login is separate from Engine owner/runtime, has `NOBYPASSRLS`, `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, and no persistent DDL or general data-write privileges. Features has no separate database or Liquibase account. Existing `FEATURES_DATABASE_URL` and `FEATURES_LIQUIBASE_*` entries are ignored. If you replace `.env` through `init`, these obsolete entries remain in the automatic backup.

Administrative account provisioning (`aurea install`, `aurea db create features --sql`, or `aurea db render-rls-provisioning-sql`) creates the login and grants:

```sql
GRANT pg_read_all_data TO "features" WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
```

The actual role name comes from `FEATURES_DATABASE_USERNAME`. PostgreSQL 16+ is required. `pg_read_all_data` automatically provides read access to current and future tables, views and sequences, including dropped/recreated objects, without table allowlists or default-privilege grants. It does **not** grant writes or bypass RLS. Existing RLS policies still apply; missing Engine policies are a separate Engine task, not a provisioning prerequisite. This predefined role is **cluster-wide**, including other databases to which Features has `CONNECT` (including access inherited from `PUBLIC`). Review database connectivity accordingly.

After Engine migrations, Engine owner separately grants precise `EXECUTE` permissions on the `aurea.*` platform API, `SELECT/UPDATE/DELETE` on `aurea.outbox_event` and `SELECT` on `aurea.outbox_organization`.

This is the default provisioning policy, not a ban on application-specific writes. Dynamic features may receive explicit `INSERT`, `UPDATE`, `DELETE` grants on their tables and required sequence privileges (for example, a contract registry in schema `soop`). The installer does not manage or revoke these application grants, and verification accepts them. It still rejects `pg_write_all_data` membership, administrative attributes, persistent DDL/ownership and `TRUNCATE`/`REFERENCES`/`TRIGGER` privileges. Platform outbox restrictions remain unchanged. Verification cannot infer application intent or distinguish individually granted DML from an equivalent collection of bulk table grants; application grant scope remains the responsibility of its provisioning/DBA, without a bootstrap table allowlist.

For existing installations, without restarting services:

```bash
aurea db grant-features
aurea doctor
```

`grant-features` checks effective membership using `pg_has_role(..., 'pg_read_all_data', 'USAGE')` and skips role provisioning when it is already inherited. Otherwise it uses the configured managed administrator or separate authorized `AUREA_POSTGRES_MAINTENANCE_URL` / `AUREA_POSTGRES_MAINTENANCE_USERNAME` / `AUREA_POSTGRES_MAINTENANCE_PASSWORD` account. Without authorized maintenance access, it prints the minimal membership SQL for DBA execution and asks you to rerun these commands. It never grants this membership as Engine owner, escalates Engine owner, or changes passwords. API/outbox grants remain a separate Engine-owner step after migrations. Doctor distinguishes missing PostgreSQL role inheritance from incomplete platform SQL API and invalid/excessive privileges.

To quote existing `.env` values that contain whitespace without replacing the file, use:

```bash
aurea env repair quote-whitespace
```

`.env` is durable environment/container configuration. Supported Compose bundles use native Keycloak organizations and do not require `SECURITY_TENANT_ID`.

During installation, the managed flow does not create an organization. With the new installation welcome screen, the initial administrator can choose Create organization or System settings after signing in. The welcome screen remains the default entry point without an active organization. Older releases use the Keycloak organization required action.

After installation, log in to Aurea as `admin` with the generated password printed by `aurea install`, then change it after the first login. By default this password is not saved to any file. If the `admin` user already exists and no longer requires `UPDATE_PASSWORD`, installation does not reset the password. The technical Keycloak master admin in `.env` (`KEYCLOAK_ADMIN_USERNAME` / `KEYCLOAK_ADMIN_PASSWORD`) is only for Keycloak bootstrap and is not the same as the Aurea initial application admin.

Recommended Python dependencies are listed in `requirements.txt`. The `aurea-get` bootstrap installs them automatically into `/opt/aurea/.venv`. For local repository work, use:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

The CLI uses `rich` for readable status output, spinners, colors and section formatting. If `rich` is missing, commands fall back to ANSI/plain text output.

`aurea init` requires the Python package `questionary` for interactive prompts. To install only this dependency in the local virtual environment:

```bash
.venv/bin/python -m pip install questionary
```

On some Debian/Ubuntu systems you may also be able to use:

```bash
sudo apt install python3-questionary
```

Other commands such as `aurea doctor`, `aurea backup create`, `aurea env validate`, `aurea env repair`, `aurea db bootstrap`, `aurea db configure-fdw`, `aurea db configure-message-queue`, `aurea keycloak bootstrap`, `aurea keycloak seed`, `aurea up`, `aurea down`, `aurea status`, `aurea target`, and `aurea self` do not require `questionary`. `aurea doctor` reports a warning if `questionary` is missing, because only `aurea init` depends on it.

The bootstrap repository should be writable by the user running `aurea`. Do not use `sudo` for normal commands such as `aurea init`, `aurea target use`, `aurea target use-latest`, or `aurea up`. If the repository was cloned into `/opt` with `sudo`, fix ownership instead:

```bash
sudo chown -R "$USER:$USER" /opt/aurea-bootstrap
```

Advanced configuration can choose a PostgreSQL mode:

- `Managed PostgreSQL` runs the Compose-managed PostgreSQL service.
- `External PostgreSQL managed by Aurea` uses a PostgreSQL server provided by the user, while Aurea creates or updates the required databases and roles through maintenance credentials.
- `Prepared PostgreSQL / databases and roles already exist` uses service database connections that were prepared outside the installer.

The standard flow uses managed Compose PostgreSQL, so the generated host is `aurea-postgresql`. External and prepared PostgreSQL setups default to `host.docker.internal`, which means the Docker host as seen from containers. On Linux Docker Engine, this may require mapping `host.docker.internal:host-gateway` in Compose or a local override. `localhost`, `127.0.0.1`, and `::1` are rejected because they would point back to each application container, not to the database host.

Use `aurea config public-url set https://aurea.example.com` after configuring an external Apache/nginx reverse proxy. The command updates `AUREA_PUBLIC_URL` and `KEYCLOAK_SERVER_PATH`, keeps `AUREA_PROXY_HTTP_PORT` unchanged, and does not change secrets, database settings, or profiles. Run `aurea up` after changing the URL.

`AUREA_PUBLIC_URL` is the public HTTP(S) origin for the standard Aurea reverse proxy, without a path, query or fragment; explicit ports and trailing slashes are supported. With MCP enabled, rerun `aurea keycloak bootstrap` after changing it, then `aurea up`, so the audience mapper and runtime agree on the new canonical resource. `AUREA_PROXY_HTTP_PORT` controls the host port published by the internal proxy and defaults to `8780`. `KEYCLOAK_SERVER_PATH` is generated from the public URL as `${AUREA_PUBLIC_URL}/auth`.

In advanced configuration, `Application name` is written to `PWA_NAME`. `PROJECT_NAME` is generated as a slug from it and is used as a namespace in places such as observability metadata. Examples:

```text
Aurea -> aurea
Aurea Demo -> aurea-demo
Aurea Test 01 -> aurea-test-01
```

`aurea init` writes `PWA_NAME` to `.env` with safe quoting when needed, and Compose passes it to `aurea-gateway` for the `/config/pwa` manifest endpoint. `KEYCLOAK_REALM` remains in `.env` and is always set to `aurea` by the standard init flow.

The default databases are `admin`, `dashboards`, `engine`, `keycloak` and `modeler`. Each has a login with the same default name. Features has its own `features` login in `engine`. The prefix/suffix naming strategy applies to database names and logins.

Managed PostgreSQL mode generates:

```env
COMPOSE_PROFILES=database
AUREA_POSTGRESQL_ADMIN_PASSWORD=...
```

`AUREA_POSTGRESQL_ADMIN_PASSWORD` is stored in `.env` and is not printed to the console.
When re-running `aurea init`, this password is preserved if it already exists. For managed PostgreSQL, it must remain consistent with an already initialized PostgreSQL named volume because the official PostgreSQL image applies `POSTGRES_PASSWORD` only during first initialization of an empty data directory.
For disposable test resets, see [Resetting a test installation](#resetting-a-test-installation).

The standard flow enables BPMN services, so `bpmn` is added to `COMPOSE_PROFILES`; with managed PostgreSQL this becomes `database,bpmn`. Advanced configuration can disable BPMN or preserve an existing profile selection.

`aurea init` also generates `KEYCLOAK_ADMIN_USERNAME=admin` and a random `KEYCLOAK_ADMIN_PASSWORD`. The password is preserved on re-init and is not printed to the console. Keycloak uses these variables only when its database and master realm are initialized for the first time. If the Keycloak database was initialized before these variables existed, Keycloak may not create the bootstrap admin.

The Keycloak Compose service sets `KC_DB=postgres`, which selects the database provider. The Keycloak database name is configured separately through `KC_DB_URL_DATABASE`. `aurea-bootstrap` sets both legacy `KEYCLOAK_ADMIN*` variables and newer `KC_BOOTSTRAP_ADMIN_*` variables so the currently used Keycloak 25 image and newer Keycloak images can create the initial master realm admin.


## Document recognition

Local recognition is off by default. For targets that include `AUREA_OCR_IMAGE` in `images.env`, run `aurea init`, choose `Open advanced configuration` and answer yes to `Enable local document recognition (OCR)?`. The installer adds the `ocr` profile and sets `AUREA_OCR_ENDPOINT=http://aurea-ocr:8080/v1/ocr`, replacing any previous external address. BPMN is optional.

On an existing installation, select a target that includes OCR. After updating Bootstrap, run `aurea target refresh` to regenerate an older Compose file. Append `ocr` to the existing `COMPOSE_PROFILES` in `.env` and run `aurea up --pull ocr dashboards`. The Aurea CLI supplies the local URL when the endpoint is absent or empty. Clear any old external address first. Direct Docker Compose users should keep the endpoint set by the installer.

The CPU service has limits of 2 vCPU and 1536 MiB. The models are included in the image. Other containers on `aurea-cloud-network` can call the OCR service without authentication. No OCR port is published on the host.

To stop local OCR, run `aurea down ocr` before removing the profile. Remove the local endpoint and run `aurea up dashboards`. To use an external provider instead, leave the profile off and set `AUREA_OCR_ENDPOINT` to a trusted URL such as `https://ocr.example.org/v1/ocr`. Dashboards sends page images to that URL. The provider must also serve `GET /v1/languages`.

## Local language model

The optional `llm` profile runs Qwen3 4B Instruct 2507 on CPU in `aurea-llm`. It is independent of `ocr` and `bpmn`. Dashboards can ask the model for missing fields with descriptions. Suggestions remain separate from the extracted values. Check the quoted text and the party it refers to before accepting a value.

On a target that includes `AUREA_LLM_IMAGE`, enable the local language model in the advanced configuration of `aurea init`. This replaces any custom model endpoint and alias with the local settings. For an existing installation, run `aurea target refresh` after updating Bootstrap, append `llm` to `COMPOSE_PROFILES` in `.env`, clear any external LLM settings and run `aurea up --pull llm dashboards`. The CLI supplies `AUREA_LLM_ENDPOINT=http://aurea-llm:8080/v1`. Set it explicitly if using Compose directly.

- The service has limits of 4 vCPU and 4 GiB RAM. It handles one request at a time with a 4096-token context and unloads the model after five idle minutes.
- The first start downloads the [pinned 2.5 GB GGUF file](https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/tree/a06e946bb6b655725eafa393f4a9745d460374c9) from Hugging Face into the `aurea-llm-models` volume. For offline use, place `Qwen3-4B-Instruct-2507-Q4_K_M.gguf` at the root of that volume in advance. The service checks SHA-256 before loading the file. A slow download may outlast the installer's readiness check. Check `aurea logs llm` before retrying.
- The API has no published host port or authentication. Only trusted containers should share `aurea-cloud-network`. Dashboards sends the full text of the relevant page, field descriptions and the definition ID to the configured endpoint.

To disable the service, run `aurea down llm`, remove `llm` from the profiles, clear `AUREA_LLM_ENDPOINT` and run `aurea up dashboards`. To connect a different trusted server, leave the profile off and set its API base URL in `AUREA_LLM_ENDPOINT` and its model alias in `AUREA_LLM_MODEL`. The server must support Chat Completions with JSON Schema and return that alias. The default alias is `qwen3-4b-instruct-2507`.

## Backup

Use `aurea backup create` to create a local backup archive of the active Aurea installation. By default, the archive contains:

- selected local configuration files: `.env`, `.aurea-initial-access.env`, `.override-compose.yaml`, `docker-compose.override.yaml`, `compose.override.yaml`, and `override-compose.yaml` when they exist;
- PostgreSQL custom-format dumps stored as `db/<service>.dump`;
- selected Docker named volumes: `aurea-rabbitmq-data` and `aurea-release-manager-home`.

The command intentionally does not include generated or repository-managed files such as `current-release`, `compose.yaml`, `templates/`, `releases/`, `channels/`, or `compose-bundles/`. The active target metadata is stored in `manifest.json` inside the archive instead. The PostgreSQL named volume is not archived by this command because database contents are backed up using logical dumps. Cache and development-only volumes such as image cache and Mailpit data are skipped.

```bash
aurea backup create
aurea backup restore /backup/aurea/aurea-backup-YYYYMMDD-HHMMSS.tar.gz
aurea backup create --no-volumes
aurea backup create --config-only
aurea backup create --database-only
aurea backup create --database keycloak
aurea backup create --database admin --database dashboards
aurea backup create --volumes-only
aurea backup create --output-dir /backup/aurea --name before-upgrade
aurea backup create --exclude-large-objects
```

Backup archives are written to `.aurea/backups` by default and are created with restrictive file permissions where possible. If the calculated archive path already exists, the command fails instead of replacing the existing backup. Final archive publication also uses a no-overwrite path, so a concurrently created file with the same name is not replaced. Archives may contain database data and secrets from `.env`, so store and transfer them securely.

Each archive contains `manifest.json` with the active target, selected sections, warnings, database dump format/options and a restore-oriented inventory of included configuration files, database dumps and volume archives. The `aurea_release` field records the selected numbered release, or `null` for channels and unknown releases. This is the selected target, not a verified running image or database schema version. Take a pre-update backup before selecting the new target. `checksums.sha256` is written for the staged payload and is calculated in a streaming manner, so large dumps do not need to be loaded into memory at once.

The command uses the shared Aurea CLI status UI. In an interactive terminal it shows a live step board with a progress bar, spinner, per-step duration and short status messages. The live board keeps spinner refresh separate from terminal progress reporting so long-running steps keep their animation without flooding compatible terminals with progress escape sequences. Terminals that understand OSC 9;4/ConEmu progress escape sequences, such as Windows Terminal-compatible clients, can show command progress in the tab or taskbar; set `AUREA_TERMINAL_PROGRESS=0` to disable this integration. Tabby has its own percentage-scanning progress detection, so its tab indicator may not reliably follow Rich live-rendered progress. Database sizes are estimated best-effort before dumps by asking PostgreSQL for `pg_database_size(current_database())`; unavailable estimates do not block the backup. The progress bar is step-based, not byte-perfect inside a single `pg_dump`, because `pg_dump` custom-format output does not expose reliable byte-level stream progress.

Database backups use one `pg_dump --format=custom` per selected database. By default dumps retain PostgreSQL owners, grants, revocations, default privileges, RLS policies and large objects. The v5 archive layout and `backup_format: 1` are unchanged. The manifest records configured source role names without passwords in `database_roles` or, for Engine with projects, the existing `engine_project_schema_backup` field. PostgreSQL roles, role memberships and passwords belong to the target installation.

`--database SERVICE` narrows backup creation to selected databases and may be repeated. Supported names are `admin`, `dashboards`, `engine`, `keycloak` and `modeler`. Use `aurea backup create --database engine` to back up the shared Engine/Features database once.

Backup excludes the `cron` schema (`pg_cron` jobs). Restore also filters out database-level objects, extensions, FDW servers, user mappings, foreign tables and their metadata. Prepare this infrastructure separately on the target.

The first attempt uses the service's Liquibase/owner credentials from `.env`. If `pg_dump` cannot read a table or large object, the command can retry with the managed PostgreSQL admin or the external maintenance account on the same host and port. The manifest records `database-dump-used-admin-connection:<service>`. Without sufficient access the backup fails.

As an explicit emergency/compatibility option, `--exclude-large-objects` adds `pg_dump --no-large-objects` and stores database dumps without PostgreSQL large objects. This can be useful when large object privileges cannot be fixed immediately, but the resulting database backup may be incomplete if the application uses large objects for real data. The omission is recorded in `manifest.json` as `database-large-objects-excluded:<service>`.

`aurea backup create` does not stop containers. If Docker Compose services are running, the command prints a warning and records it in the archive manifest. Online database dumps are internally consistent per database, but cross-service consistency is not guaranteed. Named volume backups may be inconsistent if their owning services write during backup. For production-grade backups, run the command in a maintenance window or stop application services first.

### Engine databases with project schemas

When Engine contains `p_*` project schemas, the configured maintenance connection must read all objects and bypass RLS for the foreign-key check and dump. The single `db/engine.dump` includes the projects, their data and their Liquibase histories. The project schemas must belong to the dedicated migration login.

Use a maintenance window: do not run project deployments, role/grant changes or other schema-changing operations during the backup. `--exclude-large-objects` is not supported for Engine databases containing project schemas. Project schemas containing foreign tables or extension objects require a DBA-managed backup/restore.

Project restore requires a PostgreSQL superuser maintenance connection on the Engine server. The four target roles (Engine owner, runtime, Features and project migrations) must be distinct and already exist. Restore refuses project dumps without project role metadata, unexpected project owners on the target and target projects missing from the dump. Have the DBA review extra schemas before retrying.

Project schemas are dropped and recreated with their owners and schema/default ACLs. Restore rolls back if the migration role has `CREATE` on a protected schema. If infrastructure depends on objects that restore drops with `CASCADE`, use a DBA-managed restore.

### Restore

Use `aurea backup restore ARCHIVE` to verify and restore an archive created by `aurea backup create`. Restore does not stop or start the environment or switch targets automatically. Stop and start the environment explicitly around restore. `--dry-run` prints the restore plan and pre-flight checks without modifying the installation, databases or volumes. The plan shows the backup and active targets and marks missing release metadata as unknown. The existing target guard reports mismatches and requires `--allow-target-mismatch` to proceed with a different target; this does not establish schema compatibility.

Recommended flow for an environment with external PostgreSQL:

```bash
aurea down
aurea backup restore /backup/aurea/aurea-backup-YYYYMMDD-HHMMSS.tar.gz
aurea doctor
aurea up
```

Recommended flow for compose-managed PostgreSQL:

```bash
aurea down
aurea up aurea-postgresql
aurea backup restore /backup/aurea/aurea-backup-YYYYMMDD-HHMMSS.tar.gz
aurea doctor
aurea up
```

`aurea-postgresql` is treated as an allowed infrastructure service during database restore. Application services and writable volume owners should still be stopped.

Available options:

```bash
aurea backup restore ARCHIVE --dry-run
aurea backup restore ARCHIVE --yes
aurea backup restore ARCHIVE --config-only
aurea backup restore ARCHIVE --database-only
aurea backup restore ARCHIVE --database keycloak
aurea backup restore ARCHIVE --database keycloak --database engine
aurea backup restore ARCHIVE --volumes-only
aurea backup restore ARCHIVE --volume aurea-rabbitmq-data
aurea backup restore ARCHIVE --no-volumes
aurea backup restore ARCHIVE --force-running
aurea backup restore ARCHIVE --allow-target-mismatch
```

Before making changes, restore extracts the archive to a temporary directory, validates safe paths, rejects links and unsupported tar entries, reads `manifest.json`, verifies `checksums.sha256`, and checks that the requested sections exist in the archive inventory. By default it also checks that the currently active target matches the target stored in the backup manifest. If the target differs, switch it explicitly with `aurea target use <target>` before restore, or use `--allow-target-mismatch` only for a deliberate compatibility/migration scenario.

`--database SERVICE` and `--volume NAME` narrow restore to specific inventory entries and may be repeated. When either selector is used without `--config-only`, `--database-only` or `--volumes-only`, restore limits the selected sections to the requested database and/or volume sections, so `aurea backup restore ARCHIVE --database keycloak` restores only the Keycloak database dump. Database names match the backup list above. Supported volumes are `aurea-rabbitmq-data` and `aurea-release-manager-home`.

Older archives can contain separate `notification` or `features` dumps. Restore reports and skips these entries, leaving the archive unchanged. A retired dump cannot be selected or redirected into the Engine database. Use the original Bootstrap version for a full historical restore.

By default restore fails if application Docker Compose services are running or if their state cannot be verified. For database restore with compose-managed PostgreSQL, the `aurea-postgresql` service may remain running and should be started explicitly after `aurea down`. `--dry-run` reports running-service issues without blocking. Use `--force-running` only when deliberately restoring on a live environment and accepting the risk of partial or inconsistent service state.

Configuration restore copies only the same allow-listed local configuration files that `aurea backup create` stores. Before overwriting configuration files, restore writes a small safety snapshot under `.aurea/restore-safety/`.

#### Restoring databases

Use trusted archives only: restore executes SQL from the dump. Prepare the databases and roles first, including role attributes and memberships such as Features' `pg_read_all_data` and `NOBYPASSRLS`. On an empty target install the required extensions (including Engine's `unaccent`). If Admin or Dashboards uses Keycloak FDW, restore Keycloak first and run `aurea db configure-fdw` before restoring the dependent databases. The CLI leaves these prerequisites under operator control.

**Each database has one transaction.** The CLI filters the archive inventory from `pg_restore --list`, then uses `pg_restore --single-transaction --use-list` to generate SQL without separate commits for large objects. It inserts cleanup and final checks into that transaction and runs it through `psql` with `ON_ERROR_STOP`. A SQL error rolls back changes to the current database, preserving its previous tables and files. Earlier databases may already have committed; later steps are skipped. Configuration and volumes have separate restore steps. Reserve temporary space for the extracted archive and the largest expanded SQL script on the Bootstrap host, and for one custom dump in the client container.

Restore replaces application objects in `public`, `runtime` when present, and schemas containing ordinary application objects. Existing non-project schemas keep their installed owners. Restore leaves `public` and FDW schema permissions under local control and reapplies archived grants on other application schemas. PostgreSQL creates missing application schemas with their archived owners and grants. Restore resets the service owner's per-schema defaults before replaying archived ACLs so target defaults cannot silently regrant access to restricted tables. Review the source permissions before backup: the dump also preserves misconfigured grants.

Use `--database-only` or `--database SERVICE` when the target has different credentials: a full restore replaces local configuration first. The CLI maps recorded owner, runtime, Features and project migration names to the corresponding target `.env` names in PostgreSQL ownership, grants, default privileges and policy role lists. Data, function bodies and policy expressions stay unchanged. Review hard-coded names in custom SQL separately. Additional owners and grantees must exist under their original names. The CLI does not create or rename roles or change role memberships.

Ordinary restore uses the service owner. If the dump contains other object owners or cleanup needs to remove another service role's large objects, restore uses the managed admin or configured external maintenance login on the same server when available. That login needs permission to remove existing application objects and files and to restore the recorded owners, data and grants. On external PostgreSQL, use an account with the necessary role memberships and RLS access, or arrange a DBA restore. Insufficient permissions cause rollback.

Cleanup unlinks large objects belonging to configured service accounts before replaying the original OIDs. Large objects belonging to other accounts remain in place; an unresolved OID collision aborts restore. An explicit `--exclude-large-objects` backup cannot recover files and leaves existing large objects in place.

**Older v5 archives.** Project dumps already carry ACLs and use the same project safeguards. Ordinary custom dumps made with `--no-privileges` still carry owners. Restore uses the archived `.env` for name mapping when available. Without a source role inventory, use the original names. If restore cannot match an owner to a configured service role, it stops before cleanup of that database. Ask the DBA to review ownership in that case.

For dumps without ACLs, the CLI warns and rebuilds standard runtime table/sequence access and defaults, revokes runtime access to Liquibase tables, and revokes `PUBLIC` execution of `aurea` functions. With BPMN enabled, Features receives the public API and outbox grants. Restore also grants file access for Modeler (including audit history) and Dashboards (wiki attachments, cached images and report branding). Review custom grants, revocations and other large-object access with the DBA: missing ACLs cannot be recovered exactly.

#### Restoring volumes

Volume restore clears the selected named volume contents through the owning Compose service image and then extracts the archived tar stream into the service mount path. The selected services must not be running unless `--force-running` is used.

## Managed PostgreSQL

The Compose profile `database` starts the `aurea-postgresql` service.
With Compose bundle v5, it uses the image from `AUREA_POSTGRESQL_IMAGE` in the selected target's `images.env`.

PostgreSQL data is stored in the named Docker volume:

```text
aurea-postgresql-data
```

For PostgreSQL 18, this volume is mounted to `/var/lib/postgresql`, not to `/var/lib/postgresql/data`.
Changing the PostgreSQL image or mount point after the volume has been initialized may require removing the test volume or migrating data.
Changing `AUREA_POSTGRESQL_ADMIN_PASSWORD` in `.env` after this named volume has been initialized does not change the password of the existing `postgres` user inside PostgreSQL.
For disposable test resets, see [Resetting a test installation](#resetting-a-test-installation).

The PostgreSQL service does not publish port `5432` on the host by default. Aurea containers connect to it through Compose DNS as `aurea-postgresql`.

`aurea-postgresql` is the PostgreSQL server. `aurea-postgresql-client` is a technical `psql` client service whose image is specified by `AUREA_POSTGRESQL_CLIENT_IMAGE` in the selected target's `images.env`. New releases and development channels use the same PostgreSQL image for both services, with independent image references. `aurea db bootstrap` and `aurea db configure-fdw` use this client service to run SQL for managed PostgreSQL and external PostgreSQL managed by Aurea.

For managed PostgreSQL, initialize configuration and choose the installation target, then run the managed installation flow:

```bash
aurea init
aurea install
```

For E2E automation, `aurea install` can set a known initial Aurea application admin password. A CLI option takes precedence over the environment variable:

```bash
AUREA_INITIAL_ADMIN_PASSWORD='change-me-for-e2e' aurea install
aurea install --initial-admin-password 'change-me-for-e2e'
```

When a password is provided this way, the installer creates or updates the Aurea application user `admin`, sets the provided password, removes the Keycloak `UPDATE_PASSWORD` required action, and does not print the password in the final install summary.

`aurea install` can also write the initial Aurea application admin credentials to a JSON file while preserving the normal console output. This remains useful for fallback/debug flows that use a generated password:

```bash
aurea config public-url set https://aurea.example.com
aurea install --write-initial-admin-credentials .aurea/e2e/initial-admin.json
```

The file is created only when the option is provided, is written with permissions `0600`, and contains `username`, `password`, `password_changed`, `password_source`, `public_url` and `generated_at`. If the `admin` user already exists and the installer did not change the password, `password` is `null` and `password_changed` is `false`. If the password was provided by `--initial-admin-password` or `AUREA_INITIAL_ADMIN_PASSWORD`, the file records `password_source: "provided"`, `password_changed: true`, and `password: null` so the provided secret is not persisted. This credentials file is separate from the standard install log.

`aurea install` runs the managed PostgreSQL flow in order:

```bash
aurea target refresh
aurea doctor
aurea up --pull aurea-postgresql
aurea db bootstrap
aurea up --pull aurea-keycloak aurea-proxy
aurea keycloak bootstrap
aurea keycloak seed
aurea db configure-fdw
aurea up --pull
```

`aurea install` uses the active target prepared by `aurea init`, `aurea target use-latest`, or `aurea target use <target>`, prints that target, refreshes it first, then runs preflight checks and the managed PostgreSQL steps. As an installation flow, it starts containers with `aurea up --pull` so required images are fetched before startup. This keeps application containers from starting before their databases exist. Before configuring Keycloak, installation starts Keycloak and the proxy with `docker compose up --wait --wait-timeout 240`, so the Keycloak healthcheck must pass before bootstrap continues. The bootstrap availability probe also waits up to 240 seconds for the public Keycloak endpoint. `aurea db bootstrap` reads `.env`, waits up to 90 seconds if the managed PostgreSQL container is still `health: starting`, connects to the managed PostgreSQL server as `postgres`, and creates or updates application roles and databases idempotently. It does not require local `psql`; it runs `psql` through the `aurea-postgresql-client` service.

The final Compose readiness check during `aurea install` waits up to 900 seconds (15 minutes). In bundle v5, the Engine healthcheck has a 240-second start period, and the shared Spring healthcheck (including Features) has a 120-second start period. Standalone `aurea up` behavior is unchanged.

On Podman (including 5.4), installation does not use Compose's `--wait`:
the Docker-compatible API can return an empty health status that Compose rejects
immediately. Installation starts services in dependency order with `--no-deps`,
explicitly verifying dependency conditions before starting their consumers.
Readiness retains the 240-second Keycloak and 900-second final limits. When a
running container has a configured healthcheck but no runtime health result
(including `starting` with an explicitly empty probe history and no failures),
installation executes that exact `CMD`/`CMD-SHELL` check with `docker exec` and a
timeout. It reports direct verification rather than inventing a runtime `healthy`
status. A required check missing from the container, an unhealthy/stopped
container, execution failure or readiness timeout blocks further installation.
No `podman healthcheck run` is used, because its on-failure actions can restart or
stop services. Readiness probes do not pull images, repair configuration or remove
orphans; explicit installation image pulls remain unchanged. Doctor does not use
this installation-only startup path. Docker Engine and standalone `aurea up`
retain their existing behavior.

Active service selection comes from effective `compose config` output; profile
lists containing spaces and the `*` wildcard retain Compose's semantics, including
the tools profile when explicitly enabled.

Known limitations of the Podman startup path: per-service `--no-deps` startup does
not reproduce `depends_on.restart: true` for custom overrides. A timed-out exec
client also does not guarantee that its probe process has stopped inside the
container; healthcheck commands should not run indefinitely.

`aurea keycloak bootstrap` configures the Aurea realm from `.env`. It creates or updates the realm settings, realm roles and composites, the public OIDC client, client scopes, protocol mappers, confidential service clients with secrets from `.env`, and service-account role mappings for services that use client credentials. It does not start Keycloak automatically.

Bootstrap and initial-admin seed share an invocation-scoped transport. By default (`auto`), when `KEYCLOAK_SERVER_PATH` equals `${AUREA_PUBLIC_URL}/auth`, they connect over loopback HTTP to the internal proxy's `AUREA_PROXY_HTTP_PORT` (default `8780`), using `/auth`. `aurea install` starts Keycloak and this proxy before both stages. Public DNS and a trusted public TLS certificate are not required **for these administrative stages**. `.env`, canonical OIDC URLs, issuer and service TLS settings remain unchanged. Other Keycloak commands still use their existing public transport.

The local transport sends `Host`, `X-Forwarded-Host`, `X-Forwarded-Proto` and `X-Forwarded-Port` from the canonical Keycloak URL. The bundled proxy preserves these values; with `KC_PROXY_HEADERS=xforwarded` and a full `KC_HOSTNAME`, Keycloak retains the public issuer and generates canonical URLs, including dynamic backchannel URLs. Bootstrap builds token/Admin REST paths on the selected transport instead of following discovery URLs or `Location` headers. All bootstrap/seed redirects are rejected, and loopback requests bypass environment HTTP proxies. No automatic public fallback is performed if the internal proxy fails.

Legacy/custom configurations without this standard public `/auth` mapping retain `KEYCLOAK_SERVER_PATH` as the transport. To explicitly use the previous public transport when the local proxy is unavailable:

```bash
aurea install --keycloak-transport public
aurea keycloak bootstrap --transport public
aurea keycloak seed --transport public
```

`--keycloak-transport local` / `--transport local` explicitly selects the loopback proxy (requires a canonical HTTP(S) `/auth` URL); `auto` is the default. Standalone bootstrap/seed do not start containers: start Keycloak and the internal proxy first. Loopback HTTP assumes the CLI runs on the Docker host, with a trusted local proxy; for a remote Docker daemon or a customized proxy/header policy, select `public`. This is not a change to browser access: public HTTPS must still work for users and runtime services that rely on it.

For temporary bootstrap or diagnostics while waiting for an internal CA certificate, explicitly disable certificate and hostname verification for one invocation only:

```bash
AUREA_KEYCLOAK_BOOTSTRAP_INSECURE_TLS=1 aurea install
# Or configure only the realm:
AUREA_KEYCLOAK_BOOTSTRAP_INSECURE_TLS=1 aurea keycloak bootstrap
# Or diagnose the existing configuration without certificate verification:
AUREA_KEYCLOAK_BOOTSTRAP_INSECURE_TLS=1 aurea doctor
```

Only the exact value `1` enables this insecure mode; it prints a warning and works independently of `ENVIRONMENT`, including `prod` or when unset. Without this explicit value, TLS verification remains enabled. It affects only HTTPS transport for Keycloak bootstrap, initial-access seed (including standalone `aurea keycloak seed`) and all Keycloak requests made by `aurea doctor` (availability, administrator authentication and Admin API reads); it is unnecessary for local HTTP. Doctor reports TLS trust as unverified with a warning, not as a successful certificate check, and remains diagnostic-only: the switch does not trigger repairs, downloads or service startup. Select `--keycloak-transport public` / `--transport public` if this emergency workaround is needed for bootstrap/seed against the public endpoint. Other commands and services retain their normal TLS verification. HTTPS and Keycloak authentication remain enabled, but server identity is not verified, so credentials are vulnerable to interception. Do not persist the switch in `.env` (it is not read from there), shell profiles, or deployment configuration. Existing installations can be retried without clearing databases.

Once the CA is available, install the issuing root/intermediate CA certificates into the host trust store (on Debian/Ubuntu: place each PEM `.crt` under `/usr/local/share/ca-certificates/`, then run `sudo update-ca-certificates`) and ensure Apache serves the required intermediate chain. Unset the switch if previously exported and rerun without it. Other HTTPS services may require their own CA trust configuration.

MCP is enabled by default. `aurea init` generates and preserves optional
`AUREA_MCP_ENABLED=true` without another questionnaire answer. Accepted boolean
forms are `true/false`, `yes/no`, `y/n`, `on/off`, and `1/0`.
The public MCP URL is always `${AUREA_PUBLIC_URL}/mcp`; all paths, scopes, audiences,
provider IDs and supported OAuth profiles are product constants.

With MCP enabled, bootstrap provisions:
`aurea:mcp:read`, `aurea:mcp:configure`, `aurea:mcp:admin` and `aurea:mcp:act`
with canonical `${AUREA_PUBLIC_URL}/mcp` and `aurea-dashboards`
audiences and the existing active-organization/group/replacement mappers,
plus standard access-token subject and realm-role mappers,
the dashboards Standard Token Exchange V2 requester, the resource-only
`aurea-feature-provider-api` client, and optional `aurea:feature-provider:read` and
`aurea:feature-provider:act` scopes with that downstream audience, attached only to
the dashboards requester, never to MCP consumers. V2 uses the requester's existing
identity/realm-role scopes, active-organization mapper and requested group/replacement
scopes for both exchanges; no additional legacy token-exchange policy is needed.
Application `act` has the same complete context mappers as Application `read`.
Neither new scope is a realm default. Bootstrap does not register external MCP
consumers or grant MCP scope to the Aurea frontend `public` client.

Fresh `aurea install` includes this provisioning. On an existing installation, run
the updated `aurea keycloak bootstrap` as part of the release upgrade; `aurea up`
alone does not reconcile Keycloak. Repeated bootstrap preserves consumer grants,
including individually approved `act`, and does not grant `act` to existing clients.

To disable MCP, set `AUREA_MCP_ENABLED=false`, then run `aurea keycloak bootstrap`
and `aurea up`. Dashboards removes `/mcp` and its protected-resource metadata;
bootstrap closes anonymous ChatGPT onboarding by removing its trusted-host and
MCP requested-scope allowances. The existing custom policy remains to protect
registration-token updates of previously registered clients. Existing clients and
scopes may remain; REST/UI and authenticated DCR are unaffected. A fresh disabled
installation skips MCP-specific clients, scopes and DCR provisioning. Re-enable
with the same commands; reconciliation is idempotent.
`aurea mcp client create --preset opencode` refuses while disabled.
OpenCode and ChatGPT via Secure MCP Tunnel are native/server-side callers and
require no MCP browser CORS settings. The tunnel is external infrastructure;
Aurea takes no tunnel IDs, control-plane keys/URLs or source addresses.

To explicitly register OpenCode for development/testing after bootstrap:

```sh
aurea mcp client create --preset opencode
```

This idempotently creates/updates the single trusted `aurea-mcp-opencode` OAuth client
using the existing `.env` Keycloak admin connection. The client is
public, uses Authorization Code with required PKCE S256 and refresh tokens, and
has no secret, direct/password grant, implicit flow or service account. The verified
OpenCode v2 loopback redirect is `http://127.0.0.1:19876/mcp/oauth/callback`.
Default client scopes are `basic`, `profile`, `email` (not `roles`). Without
`--scope`, the preset selects `aurea:mcp:read`, `aurea:mcp:configure`,
`aurea:mcp:admin`, `aurea:mcp:act`, and `aurea:mcp:deploy` as optional client scopes. An explicit
`--scope` replaces this set, rather than adding to it; rerunning the command
removes capabilities omitted from the selected set. Each capability scope
supplies subject, realm roles, organization, groups, replacements, and its own
canonical resource audience.
Explicit client creation also migrates old OpenCode direct mappers. Bootstrap
does not manage consumer registrations. Manual registration is also supported; use a
dedicated client, never the frontend `public` client. Other MCP consumers require
their own client IDs, redirects and client credentials/type where applicable.

To limit the client to Application MCP read only:

```sh
aurea mcp client create --preset opencode --scope "aurea:mcp:read"
```

To limit this client to read and Feature Actions:

```sh
aurea mcp client create --preset opencode --scope "aurea:mcp:read aurea:mcp:act"
```

`act` is independent of read/configure/admin/deploy and is included in the trusted
OpenCode preset, but **not** anonymous DCR. Rerun the client creation command without
`--scope` to add it to an existing OpenCode client; bootstrap alone does not change
consumer grants. Since `--scope` replaces the capability set,
include any existing configure/admin/deploy grants you intend to keep. Registration
checks both the Application scope and the provider act audience/requester binding
before modifying the client. Log out and reauthenticate affected MCP entries after
changing grants. Provider scopes are not valid selections for `--scope`.

The default without `--scope` includes all five listed capabilities. With
`--scope "aurea:mcp:deploy"`,
only the Process server is printed; with Application scopes only, only the
Application server is printed. **One trusted OpenCode OAuth client, two MCP server
entries, two independent OAuth sessions/tokens**: never request Application scopes
and deploy in the same authorization flow. Each resource server continues to
validate its own exact audience and scopes. For example, the default OpenCode v2 JSON is:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "aurea": {
        "type": "remote",
        "url": "https://example/mcp",
        "oauth": {
          "client_id": "aurea-mcp-opencode",
          "scope": "aurea:mcp:read aurea:mcp:configure aurea:mcp:admin aurea:mcp:act",
          "callback_port": 19876,
          "redirect_uri": "http://127.0.0.1:19876/mcp/oauth/callback"
        }
      },
      "aurea-process": {
        "type": "remote",
        "url": "https://example/mcp/process",
        "oauth": {
          "client_id": "aurea-mcp-opencode",
          "scope": "aurea:mcp:deploy",
          "callback_port": 19876,
          "redirect_uri": "http://127.0.0.1:19876/mcp/oauth/callback"
        }
      }
    }
  }
}
```

Authenticate each entry separately with `opencode mcp auth aurea` and
`opencode mcp auth aurea-process`. After changing capabilities or migrating
clients, clear old credentials using `opencode mcp logout <server>` before re-authenticating.

`aurea mcp client create --preset opencode --redirect-uri <uri>` overrides the
callback with one exact HTTPS or HTTP loopback URI. Credentials, fragments and
wildcards are rejected. Rerunning the command updates the same client; the selected
URI replaces its redirect list. There are no ChatGPT/Copilot presets yet.

`aurea keycloak bootstrap` provisions anonymous MCP DCR after the new Keycloak
provider image is deployed. Trusted Hosts uses only `chatgpt.com`, with
`host-sending-registration-request-must-match=false` and `client-uris-must-match=true`.
No installation-specific source-IP setting or wildcard is needed. Secure MCP Tunnel /
the reverse proxy is the transport trust boundary; Keycloak sees its local address,
which is not a stable OpenAI identity. Registered client URI hosts remain checked.
The anonymous-only `aurea-mcp-read-default` policy attaches only `aurea:mcp:read`
as a client default regardless of registration-level `scope`, never realm-wide.
It preserves other client scopes and rolls back registration if the MCP scope is
missing. Manual and authenticated
DCR clients are unaffected. Caller-supplied client protocol mappers are rejected;
claims come only from server-controlled client scopes. Existing proxy/X-Forwarded-For trust remains unchanged.
Other built-in anonymous policies are left untouched and are not required by MCP bootstrap.
The policy allows exactly public `none` and confidential `client_secret_post`, both
with Authorization Code and PKCE S256. Confidential secrets generated by Keycloak
are preserved. Other authentication methods and additional grant mechanisms are
rejected; registration-token updates cannot escape this profile. Host restrictions
live only in Trusted Hosts configuration, not in the Java provider. The provider
separately requires exact HTTPS redirects (no wildcard, credentials, fragment or
non-HTTPS port); host validation alone does not enforce these URI forms.
Existing ChatGPT clients may retain `roles`, `profile`, and `email`, but MCP no
longer depends on them. New confidential DCR clients use `client_secret_post`.
See dashboards `docs/mcp-oauth.md` for the live inspection and compatibility boundary.
Native `organization` migration remains separate.

The command validates the Aurea-owned scopes, access-token mappers/audiences,
canonical MCP resource, enabled confidential V2 requester with its scope bindings
and organization mapper, and downstream resource-only client before mutation.
If anything required is absent or inconsistent, run the suggested
`aurea keycloak bootstrap`; consumer registration never silently provisions or
repairs server infrastructure.

Successful registration prints the client ID, the selected resource URLs and scopes,
ready-to-copy OpenCode v2 JSON (including `oauth.redirect_uri`), and one authentication
command per selected MCP entry. The generated URLs use the actual configured
`AUREA_PUBLIC_URL`, not a hostname placeholder.
It prints no secrets and writes no consumer config file.

`aurea keycloak seed` reads `.env`. It authenticates with the technical Keycloak master admin from `.env`, then idempotently creates the initial Aurea application admin `admin`, assigns the `administrator` realm role, and registers the native organization required actions. It does not create an organization. The administrator explicitly creates the first organization from the application welcome screen (or the Keycloak organization creation form on older releases). For a freshly created user, the command generates a short readable password and then requests `UPDATE_PASSWORD`. If `admin` already exists and still requires `UPDATE_PASSWORD`, the command generates and sets a new password. If `admin` already exists without `UPDATE_PASSWORD`, the password is not reset and no fake password is printed.

`aurea db configure-fdw` configures the `postgres_fdw` foreign schema used by application databases to read Keycloak data. Run it after `aurea db bootstrap`, after `aurea up aurea-keycloak`, and after `aurea keycloak bootstrap`, because Keycloak must initialize its own tables in the `keycloak` database before they can be imported as foreign tables. The command checks whether the Keycloak schema looks ready before configuring the Admin and Dashboards databases.

Before Admin migration 038, deploy the Keycloak provider that creates `public.org_profile_attribute` and `public.org_protected_attribute`. Run `aurea db configure-fdw` to import both into the Admin database only. Verify both relations are readable by the Admin service before restarting it.

FDW is Bootstrap-owned infrastructure, including `keycloak.user_manager_organization_view` in both application databases and SELECT/USAGE grants for their runtime roles. Run `aurea db configure-fdw` before Admin/Dashboards Liquibase migrations on both fresh installs and upgrades. It takes no required arguments, reads the installation `.env`, and requires PostgreSQL maintenance credentials (or DBA provisioning without maintenance access). Repeated runs import only missing foreign tables and reconcile mappings/grants without replacing existing foreign tables or dependent application views. Application migrations do not create or repair FDW.

`aurea doctor` checks the native `public.user_manager_organization_view` in Keycloak separately from the foreign tables in Admin/Dashboards, including SELECT/schema USAGE for configured runtime and Liquibase logins. These are direct PostgreSQL checks and do not require healthy Admin/Dashboards HTTP endpoints. Missing FDW suggests `aurea db configure-fdw`, then retrying the application migration. A missing Keycloak source view requires deploying/migrating the Keycloak manager provider first; FDW reconfiguration cannot create it. Doctor never applies these repairs automatically.

Bundle v5 declares `pull_policy: never` on `aurea-postgresql-client`. Doctor reads effective configuration (including inactive `tools` and overrides), verifies that the client has this policy, an image and no build, then uses the original Compose files with `run --no-deps`. It never rewrites Compose, normalizes CPU values or uses `run --pull`. This avoids the Compose 2.29.1 JSON roundtrip issue without changing resource limits. An unsafe override blocks checks; missing cached client images are reported without pulling or building them.

On an existing checkout, explicitly run `aurea target refresh` to regenerate Compose from the updated bundle before rerunning doctor; `aurea install` already refreshes its target. Doctor never performs the refresh itself. If a standalone database command needs an uncached client, explicitly run `aurea pull postgresql_client` first. Install does this in its database preparation stage. These explicit client downloads resolve the effective image (including overrides) and use the Docker/Podman-compatible `docker pull` image command, because Compose may skip its own pull when service policy is `never`. Other services retain their existing pull behavior.

With PostgreSQL maintenance access, `aurea db configure-fdw` (also run by `aurea install`) reconciles `use_remote_estimate 'true'` on the named foreign server `keycloak` in both Admin and Dashboards. Ordinary `aurea up` does not perform this reconciliation. New servers include the option; existing servers use `ADD` when it is absent and `SET` when present, including when already true, so repeated runs are safe. An existing `keycloak` server using a wrapper other than `postgres_fdw` is rejected before the generated FDW SQL makes changes. DBA-generated FDW provisioning SQL uses the same reconciliation; the manual install templates include the create-time default.

This server default applies to all queries using that server, not just a particular Admin or Dashboards query. Other foreign servers are unchanged by this option reconciliation. Explicit foreign-table options remain unchanged and take precedence; tables on `keycloak` with an explicit false value produce a PostgreSQL warning naming the table. These warnings are visible when running the SQL directly with `psql`; the current CLI runner suppresses successful `psql` stderr. Remote estimates add remote planning work and round trips and do not guarantee a particular query plan or a performance improvement.

For external PostgreSQL without maintenance access, generate SQL for the Features login from the local `.env` with BPMN enabled:

```bash
aurea db render-provisioning-sql --service features > aurea-features-provisioning.sql
```

Execute the file as a PostgreSQL administrator. The default service, `features`, creates or updates the login and grants inherited read access. Engine runs the database migrations. During installation, Bootstrap waits for them and grants access to the platform SQL API before starting Features.

The shorter equivalent supports every installation database and the Features login:

```bash
aurea db create features --sql > features.sql
aurea db create admin --sql > admin.sql
aurea db create dashboards --sql > dashboards.sql
aurea db create engine --sql > engine.sql
aurea db create keycloak --sql > keycloak.sql
aurea db create modeler --sql > modeler.sql
```

Without `--sql`, `aurea db create SERVICE` uses the configured maintenance connection.

Engine images supporting startup configuration persist the RabbitMQ address from the environment before starting the queues. If the stored address already matches `.env`, `aurea install` skips the database update and restart. For older Engine images, the installer can initialize a factory or missing configuration and restart Engine only when needed. If that restart fails after the configuration was saved, restart `aurea-engine` manually before continuing. A mismatched custom configuration is preserved and reported as a warning rather than overwritten by the installer.

`aurea db configure-message-queue` is an explicit database repair for the built-in broker. It preserves other settings in a readable configuration and verifies the stored address without restarting services. Run it in a maintenance window when needed and restart Engine to activate a changed database address. If the container environment changed, recreate the container. Credentials requiring UTF-8 URI decoding must be applied by a supporting Engine at startup, not by the legacy SQL repair. To manage the broker solely in the database on a supporting Engine, omit the Engine RabbitMQ variables in the local Compose override.

For historical tenant and Engine data migrations, use the bootstrap tag specified in [Upgrade Notes](https://docs.aurea.software/release-notes/upgrade-notes).

Use `aurea logs` with an Aurea service key to inspect container logs. Without a line count it follows the service live; with a line count it prints only the latest entries. Add `--follow` to print the initial entries and continue following new logs:

```bash
aurea logs engine
aurea logs engine 200
aurea logs engine 200 --follow
```

The `up` and `down` commands accept Aurea service keys and Compose service names. The group aliases `dashboard` and `modeler` select both their frontend and backend services:

```bash
aurea up dashboard
aurea up modeler
aurea down dashboard
```

If `aurea install` stops during finalization with a stale Engine Liquibase lock warning, first check whether Engine is still actively running migrations:

```bash
docker compose logs aurea-engine --tail 200
```

If the logs show Engine is only waiting for `databasechangeloglock` after a previous interrupted startup, release the lock manually:

```bash
aurea db release-liquibase-lock engine
```

Use `--force` only for scripted recovery after the same check:

```bash
aurea db release-liquibase-lock engine --force
```

Do not release the lock while a real migration is still running.

Prepared PostgreSQL mode does not create databases, roles, or FDW objects. Use managed PostgreSQL or external PostgreSQL managed by Aurea to let the installer bootstrap them, or prepare and validate those objects manually before using prepared PostgreSQL.

### Project database migration login

For BPMN targets with shared Engine/Features PostgreSQL, `aurea init` generates `ENGINE_PROJECT_MIGRATION_USERNAME` and `ENGINE_PROJECT_MIGRATION_PASSWORD`. Database bootstrap provisions this dedicated login with `CONNECT` and `CREATE` on the Engine database. Do not reuse the Engine owner, runtime or Features account. The Process Engine verifies that the migration login cannot access protected application relations or create objects in protected schemas. PostgreSQL cannot restrict database-level `CREATE` to a schema-name prefix; the login owns the project schemas it creates, so only trusted changelogs may be installed.

For existing installations, `aurea doctor` detects missing credentials, login failures or missing database `CREATE`. With maintenance access, provision just the project migration login:

```bash
aurea db create project-migrations
```

Without maintenance access, generate SQL for the DBA:

```bash
aurea db create project-migrations --sql > project-migrations.sql
```

Treat the SQL file as a secret because it contains the role password. The command also prepares the existing Engine public schema ownership/ACL as in normal database bootstrap; it does not recreate databases or reset other role passwords. Rerun `aurea doctor`. If Process Engine is already running, recreate its container using `aurea up aurea-process-engine` to load the credentials. Normal target updates do not provision database accounts.

## Monitoring

Monitoring is provided by `aurea-release-manager`. It exposes authenticated administrator endpoints for host and effective-Compose container metrics, RabbitMQ queues and topology through the internal Management API, queue-history samples every 30 seconds (retained for 30 days), and asynchronous `aurea doctor` execution. History uses the existing persistent `aurea-release-manager-home` volume. RabbitMQ's management port stays private to the Compose network and is not published on the host.

## RabbitMQ

The active Compose bundles include `aurea-rabbitmq` as the internal message broker.
Aurea services connect to it through the Compose network as `aurea-rabbitmq:5672`.

RabbitMQ data is stored in the named Docker volume:

```text
aurea-rabbitmq-data
```

The broker uses these values:

```env
AUREA_RABBITMQ_USERNAME=aurea       # optional; Compose default: aurea
AUREA_RABBITMQ_PASSWORD=<secret>    # required
AUREA_RABBITMQ_VHOST=aurea          # optional; Compose default: aurea
```

The username and vhost do not need to be present in `.env` when their defaults are desired. The password must be present. `RABBITMQ_DEFAULT_*` values are used by RabbitMQ only during first initialization of an empty `aurea-rabbitmq-data` volume; changing `.env` later does not change an existing broker user or vhost automatically.

`aurea doctor` compares the effective broker environment and consumer service settings with `.env`. It also checks additional services from Compose or overrides for common `RABBITMQ_*` and `SPRING_RABBITMQ_*` settings. Values that differ from the broker defaults are reported by service and variable name, without printing passwords. Engine's persisted `MESSAGE_QUEUE` configuration is checked separately; repair it with:

```bash
aurea db configure-message-queue
```

The management plugin is included in the selected image, but the management port is not published on the host by default.

## Mailpit SMTP

The bundled Mailpit is a local development/test mail sink, not a production SMTP server.
For Keycloak use host `aurea-mailpit`, port `1025`, with SSL, STARTTLS and
authentication disabled. Keycloak 26.8.2 no longer falls back to plaintext when
STARTTLS is enabled but unavailable.

If upgrading an environment previously configured with Mailpit STARTTLS, change
these settings in the Keycloak realm Email settings before refreshing Compose.
Remove only the temporary Mailpit TLS overrides, preserving any unrelated LDAP
or custom truststore configuration. Then run:

```sh
aurea target refresh
aurea up keycloak mailpit
```

Bootstrap does not change external SMTP settings. Keep TLS enabled for real SMTP
servers. Existing local Mailpit certificates are not removed automatically.

## Internal Reverse Proxy

The v5 Compose bundle includes `aurea-proxy`, an nginx-based internal reverse proxy and the standard entrypoint for core Aurea services. It publishes Aurea on one host port:

```env
AUREA_PROXY_HTTP_PORT=8780
AUREA_PUBLIC_URL=http://hostname:8780
```

The proxy does not terminate TLS and does not manage certificates. If HTTPS is needed, put an external Apache/nginx in front of it, for example:

```text
https://aurea.example.com -> http://127.0.0.1:8780
```

The standard proxy routes `/auth` to Keycloak, core API/config/PWA/OpenAPI paths and WebDAV on `/api/webdav` to the gateway, `/api/release-manager/` to Release Manager, `/mailpit/` to Mailpit, `/modeler` to the modeler frontend, and `/` to the dashboard frontend. Supported bundles publish only the standard proxy port. Imgproxy is available to services on the internal container network and is not exposed by the standard proxy. If a custom integration requires external access, explicitly configure a local Compose override and a separate, appropriately restricted reverse proxy route.

Bundle v5 limits `aurea-proxy` to 0.5 CPU and 128M of memory, with reservations of 0.1 CPU and 32M. `aurea-release-manager` has a memory limit of 384M and a reservation of 192M.

At container startup, `/docker-entrypoint.d/15-aurea-proxy-resolver.sh` reads the first `nameserver` from the container's `/etc/resolv.conf` and writes `/tmp/aurea-resolver.conf`. This works with both Docker and Podman without runtime detection. Variable-based upstreams keep nginx DNS resolution dynamic (`valid=30s`, `ipv6=off`). For unusual environments, set `AUREA_PROXY_DNS_RESOLVER` in `.env` to a single IPv4 or bare IPv6 address; a non-empty override takes precedence. A missing resolver or unsafe value aborts startup. The bind-mounted script must retain its repository executable mode (`0755`); nginx's standard entrypoint skips non-executable `.sh` files.

After updating the checkout, regenerate `compose.yaml` with `aurea target refresh` for the active v5 target and recreate `aurea-proxy`. Its `nginx -t` healthcheck checks configuration validity; HTTP availability requires a separate probe.

### WebDAV behind an external Apache proxy

See [WebDAV and the Apache example in Aurea Book](https://docs.aurea.software/installation/application-url-tls-reverse-proxy#webdav)
for the external reverse proxy configuration and manual verification.

On an installed environment, `aurea doctor` sends `OPTIONS` and `PROPFIND`
(`Depth: 0`) to `/api/webdav/` on `AUREA_PUBLIC_URL` and to the loopback
`aurea-proxy` port (`AUREA_PROXY_HTTP_PORT`, default `8780`). It checks DAV
headers and flags a public-path issue when the local probe fares better. These
checks are noncritical, send no credentials, and do not follow redirects or test
write methods. They do not inspect the external proxy's configuration or
verify that it forwards authorization.

## Resetting a test installation

This deletes database data. Do not use on production or on any environment with valuable data.

For a disposable test environment only, remove containers, named volumes and generated environment files with:

```bash
docker compose down -v --remove-orphans
rm -f .env .env.*.bak
aurea init
aurea install
```

The `-v` flag removes named volumes, including PostgreSQL data stored in `aurea-postgresql-data`. After this reset, managed PostgreSQL and Keycloak initialize from scratch on the next bootstrap/start flow.

## aurea doctor

The default report lists every successful check with concise values where useful, shows all errors and warnings with repair hints, and keeps relevant unverified checks visible. Routine INFO notes and detailed explanations are available with `aurea doctor --verbose`. Counts reflect collected results, including INFO results omitted from the default display. Before first installation, expected runtime deferrals are grouped only when the installation stage and registry manifest access have been verified; image-based checks are reported as deferred only when local Engine/Process-engine images are explicitly absent. Other inspection failures remain warnings. Deferred checks are not counted as successful checks. Rerun doctor after installation to verify runtime configuration. Warnings require review but do not by themselves return a nonzero exit code; failures do. The machine-readable plain-text summary, redaction and exit codes are unchanged.

Explicit PostgreSQL `database`, `user` and `role` fields are public identifiers and remain visible even when their value happens to match a configured secret. They are rendered as separate structured fields, independently of secret values. Passwords/tokens, credential-bearing URLs and unstructured errors remain redacted; showing an identifier never globally whitelists that value elsewhere in the output.

Checks local prerequisites, Docker access, repository shape, selected target markers, generated `compose.yaml`, local `.env`, required scripts and obvious localhost port conflicts.
Doctor validates required environment variables from `.env` against the active `compose.yaml` and recognized override variants: `compose.override.*`, `docker-compose.override.*`, `override-compose.*` and `.override-compose.*`.
Doctor warns if the repository is not writable by the current user, which often means it was cloned with `sudo` and needs ownership correction with `chown`.
Doctor also verifies base-service Keycloak client IDs and client secrets. Base client IDs are fixed (`aurea-admin`, `aurea-dashboards`, `aurea-engine`, `aurea-features`, `aurea-modeler` and `aurea-tasks` for the process engine); they should not be replaced through `.env` or an override. Client secrets are compared with the corresponding Keycloak clients when Keycloak is available. Custom extension services are reported separately and are not forced to use the base mapping.

When required variables are missing, doctor prints a targeted repair command. For example, missing `FEATURES_*` values can be added without replacing `.env`:

```bash
aurea env repair features
```

When `.env` contains unquoted whitespace, repair it without replacing the file:

```bash
aurea env repair quote-whitespace
```

Doctor also checks whether `service-account-aurea-engine` has the `view-tenants` realm role required for Engine-to-Admin tenant group reads. If this role is missing, repair Keycloak service account mappings with:

```bash
aurea keycloak bootstrap
```

```bash
aurea env validate
```

Validates local `.env` against the currently generated `compose.yaml`.
Variables without defaults are required.
Variables with Compose defaults such as `${VAR:-default}` or `${VAR-default}` are treated as optional.
It also performs basic typo checks for `AUREA_PROXY_HTTP_PORT`, `AUREA_PUBLIC_URL`, `KEYCLOAK_SERVER_PATH`, and generated secret formats.

```bash
aurea target show
aurea target use <target>
aurea target use-latest
aurea target refresh
```

Target commands are implemented by the Python CLI.

Examples:

```bash
aurea target use <version>
aurea target refresh
```

Use a version available under `releases/`. Channels are optional; select a channel by name or `channels/<name>` only if it exists. Advanced initialization offers the `dev` channel only when its target files are available.

`aurea target use` selects the target and renders `compose.yaml` without changing running services. `aurea target refresh` re-renders `compose.yaml` for the currently active target without changing the target or running services. `aurea install` runs this automatically at the start. Use the command manually after changing a compose bundle, repository files, or an active `images.env` file and before running lower-level commands directly.

```bash
aurea up
aurea pull
aurea down
aurea status
```

Runtime commands are implemented by the Python CLI.

Use `aurea pull` to pull configured images without starting containers. It accepts the same short names and groups as `aurea up`, for example `aurea pull postgresql_client`, `aurea pull modeler` or `aurea pull aurea-postgresql`, and `--plain-output` for CI-style logs. Use `aurea up --pull` when you want to pull and then start services.

### Applying a prepared update

On an existing installation, take a backup and check for [required intermediate releases](#required-intermediate-releases) before selecting the new target. Then pull once and apply to update the running services:

```bash
./aurea target use <version>
./aurea pull --safe-progress
./aurea target apply --exclude-release-manager --exclude-proxy
```

Full `aurea pull` includes the PostgreSQL client even with the `tools` profile inactive. Partial service pulls remain partial. Git and Docker use their existing, independent credentials. `--safe-progress` emits operator-readable progress and classified failures to stdout without forwarding arbitrary native or credential-helper output. `target apply` uses the same safe output and reports service readiness.

Apply validates `.env`, verifies that the generated `compose.yaml` matches the selected target, checks the active services’ local images and rejects dependencies on excluded services before startup. Docker Compose receives `up --pull never --no-build --wait`; on Podman, Bootstrap waits for the configured healthchecks after dependency-ordered local startup. The GUI excludes the proxy and Release Manager. `--wait-timeout SECONDS` sets the readiness limit (default 900). Apply does not connect to application databases. Fresh `install` still waits for migrations before provisioning grants and initializing other components.

If the generated `compose.yaml` still identifies a different bundle after a checkout, run `aurea target refresh` for the selected v5 target before pulling. Keep the target's healthchecks in local overrides. Apply does not provision new database roles; complete the release-specific prerequisites first.

For automation, `./aurea target fingerprint` prints a single SHA-256 on success. It hashes the selected target, manifest, `images.env`, bundle template and effective service-to-image/platform/pull-policy mapping (active profiles plus the tools client). Platform selection includes `DOCKER_DEFAULT_PLATFORM` resolved by the Compose provider (`config --environment`), also for the explicit client pull. Neither configuration values nor raw Compose environment output are logged. The fingerprint does not inspect the registry. Release Manager compares it around a successful pull and again before apply, keeping it only in memory. Coordinate manual changes on the host outside these operations.

The runtime regression test can be run with `AUREA_TEST_TARGET_APPLY=1 python3 -m unittest tests.test_target_apply_runtime`. Use a disposable Docker or Podman-compatible socket and an already cached `python:3.12-alpine` (or set `AUREA_TEST_PYTHON_IMAGE`). It exercises an unreachable image, a local `latest` tag with an `always` override, a registry connection counter, excluded containers and failed readiness.

`aurea up` starts selected active services through Docker Compose in detached mode and does not explicitly pull all images first. Passing a service name, for example `aurea up aurea-postgresql` or `aurea up --pull aurea-postgresql`, limits the action to that service. `aurea up` also supports `--exclude-release-manager`, `--exclude-proxy`, or both to start all configured services except those excluded. Normal interactive output is left to Docker Compose; `--plain-output` remains available for CI-style logs.

## PATH Installation

The CLI can be installed as a symlink in `/usr/local/bin`:

```bash
aurea self install
aurea doctor
aurea self uninstall
```

The installer only removes or reuses a symlink that points to the current checkout.
It will not overwrite an unrelated `/usr/local/bin/aurea` file.

## Override Template

`templates/override-compose.yaml` is the main override template for current Aurea Compose bundles.
It is intended primarily for overriding existing Aurea services, for example to add local certificate mounts or host mappings.

The `custom-aurea-extension` block in that template is only a commented example.
If it is uncommented, `aurea doctor` may warn that the override defines a service that does not exist in the base `compose.yaml`.
That warning can be correct for an intentionally added custom service.

## Scope

`aurea init` and `aurea install` cover the standard managed PostgreSQL installation flow. External PostgreSQL bootstrap and FDW configuration are still manual or environment-specific.
Initial application admin creation and organization required-action registration are covered by the managed `aurea install` flow; `aurea keycloak seed` remains available for lower-level recovery and maintenance. The organization itself is created explicitly by the administrator; the installation does not require membership for global administration.
