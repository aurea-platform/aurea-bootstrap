# Aurea Bootstrap

Repository responsible for deployment structure, release metadata, deployment channels and operational scripts for Aurea environments.

[Aurea website](https://aurea.software/) · [Installation](https://get.aurea.software/) · [Documentation](https://docs.aurea.software/) · [Community](https://github.com/orgs/aurea-platform/discussions)

## License

The bootstrap materials are provided under the [Aurea Bootstrap License](LICENSE),
which permits adapting the deployment scripts and configuration for authorized
Aurea installations, including deployments carried out for customers. Aurea itself is licensed separately under the applicable
[Aurea Terms of Service](https://aurea.software/terms/) or an individually agreed
contract. Read the applicable terms before installing or using Aurea.
Third-party components remain subject to their own licenses; see
[third-party notices and source code](THIRD-PARTY-NOTICES.md).

## Purpose

`aurea-bootstrap` is the central repository for:

- deployment structure of Aurea
- versioned Compose bundles
- immutable release directories
- optional floating deployment channels
- release metadata and release notes
- operational scripts used on target environments

This repository is the source of truth for how a given Aurea target is assembled and started.

## Runtime compatibility

This checkout supports **Compose bundle v5** for every release and channel that uses it. The first numbered v5 release is `2026.10.1`. For v4 and earlier, use the historical Bootstrap Git tag available in your distribution. Read [Upgrading historical installations](docs/aurea-cli.md#upgrading-historical-installations) before changing an existing installation.

The installer and operational commands support Docker Engine + Docker Compose and Podman through its Docker-compatible CLI/API and Compose integration, including Podman 5.4.0. See the [CLI guide](docs/aurea-cli.md) for runtime-specific prerequisites and compatibility details.

## Local CLI


Examples:

```bash
./aurea doctor
./aurea env validate
./aurea target show
./aurea target use-latest
./aurea up
./aurea down
./aurea status
```

Recommended Python dependencies for the local CLI are listed in `requirements.txt`. The `aurea-get` bootstrap installs them automatically into `/opt/aurea/.venv`. For local repository work, use:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

`aurea install` and `aurea doctor` use `rich` for interactive status rendering when it is available. In plain terminals, CI logs, redirected output, or environments without `rich`, they keep copyable plain text output.

See [`docs/aurea-cli.md`](docs/aurea-cli.md) for details.

### Doctor never repairs or prepares the environment

`aurea doctor` inspects the **current environment, read-only**. It must never
pull/build images (including implicit pulls), install dependencies, start/restart
application services, run migrations/bootstrap/provisioning, change database
objects or grants, or edit persistent configuration. Missing prerequisites are
reported as problems with dependent checks unverified, not installed automatically.
Repair commands are suggestions for the operator to run separately. Read-only
queries and metadata checks are allowed; a temporary diagnostic client may use
only an already cached image, without starting dependencies or changing persistent
data. These requirements also apply to all helpers and fallback paths.

With BPMN enabled, Features uses a separate restricted login in the Engine database. Administrative provisioning grants inherited `pg_read_all_data`: automatic reads of current/future tables, views and sequences, without writes or bypassing RLS. The role is cluster-wide and also covers other databases where the login has `CONNECT`. Precise platform API/outbox grants remain separate, after Engine migrations. For existing installations, run `aurea db grant-features`, then `aurea doctor`; missing membership is granted only by maintenance/DBA, never Engine owner, without resetting passwords. See the CLI guide for DBA SQL and scope details.

Dynamic features may separately receive explicit application-table DML and sequence grants. Bootstrap preserves and accepts these grants; the default read role does not provide them. Administrative/DDL restrictions and the ban on `pg_write_all_data` membership still apply.

---

## Main concepts

### 1. Local `.env`

Each environment keeps its own local `.env` file.

This file is **not versioned in Git** and should contain only:

- secrets
- passwords
- client secrets
- URLs
- local environment-specific configuration

Examples:

- database credentials
- Keycloak client secrets
- OTEL endpoint configuration
- environment name
- project name
- `COMPOSE_PROFILES`

The `.env` file must **not** contain release image versions.

`aurea init` prepares a default production configuration for the latest deployable release. The standard flow uses the default application naming and sets `AUREA_PUBLIC_URL` to the detected host with the internal proxy port. Open advanced configuration to set `Application name`, choose target, environment, BPMN, PostgreSQL mode, database naming, and internal proxy port and public URL manually.

Initial application login:

- username: `admin`
- password: generated during `aurea install` and printed in the console only

During installation, Aurea does not create an organization. With the new installation welcome screen, sign in as the initial administrator and choose Create organization or System settings. The welcome screen remains the default entry point while the administrator has no active organization. On older releases, the first login uses the Keycloak organization creation form.

Change the generated password after the first login. The password is not saved to any file. If the `admin` user already exists and no longer requires `UPDATE_PASSWORD`, installation does not reset the password. The Keycloak master admin stored in `.env` is a technical bootstrap account and is not the same account as the Aurea initial application admin.

---

### 2. Immutable releases

Immutable releases live under:

```text
releases/<version>/
```

Each release contains:

- `images.env`
- `manifest.yaml`
- `notes_pl.md`
- `notes_en.md`

A release is:

- numbered
- reproducible
- suitable for release notes and audit trail

**Manifest change policy:** every change to a manifest, its schema, or the way a generator produces it requires explicit confirmation from the repository owner. Keep manifests minimal; image references belong in `images.env`, not additional manifest fields.

Example:

```text
releases/2026.11.4/
```

---

### 3. Optional floating channels

Some distribution repositories also provide floating channels under:

```text
channels/<name>/
```

Each channel contains:

- `images.env`
- `manifest.yaml`

A channel is:

- mutable
- intended for development / rolling environments
- not treated as a formal release
- not expected to have full release notes history

Example:

```text
channels/dev/
channels/experimental/
```

Channels are optional. If the selected distribution contains no channels, use a numbered release. The advanced installation flow offers `dev` only when its target files are available.

---

### 4. `images.env`

Each release or channel contains its own `images.env` file.

Examples:

```text
releases/<version>/images.env
channels/<name>/images.env
```

This file is the **lock file for image references** used by the target.

Image references are specific to the selected distribution and target. Current numbered releases pin image versions, including independently versioned infrastructure and Release Manager. Earlier v5 releases retain their original inventories, which can include floating infrastructure tags. Targets that include local OCR pin its image in `images.env`. No image setting is needed in `.env`.

Example:

```env
AUREA_DASHBOARDS_IMAGE=registry.example.com/aurea/aurea-dashboards:2026.11.4
AUREA_MODELER_IMAGE=registry.example.com/aurea/aurea-modeler-backend:2026.11.4
```

---

### 5. `manifest.yaml`

Each release or channel contains a lightweight manifest.

Release example:

```yaml
schema_version: 1
release: 2026.11.4
released_at: 2026-11-30T14:15:48Z
source_mode: latest-green-builds
compose_bundle: v5
notes:
  pl: notes_pl.md
  en: notes_en.md
```

Channel example:

```yaml
schema_version: 1
kind: channel
channel: dev
updated_at: 2026-11-30T00:00:00Z
source_mode: floating-master-latest
compose_bundle: v5
notes_mode: none
```

The manifest is intentionally lightweight.
It should contain only metadata that is **not duplicated in `images.env`**.

---

### 6. Compose bundle

Compose topology is versioned separately from image versions.

Current structure:

```text
compose-bundles/
  v5/
    compose.yaml
```

A release or channel points to a specific compose bundle using:

```yaml
compose_bundle: v5
```

This allows deployment topology to evolve without copying Compose files into every release or channel directory.

---

### 7. `current-release`

Active target on a given environment is selected through a local symlink:

```text
current-release -> releases/<version>
```

or:

```text
current-release -> channels/<name>
```

Despite its historical name, `current-release` may point to either:

- an immutable release
- or a floating channel

This symlink is local to the environment.

### 8. Active Compose file

Selecting a target also generates a local Compose file:

```text
compose.yaml
```

This allows plain docker compose ... commands to work without passing -f.

---

## Repository structure

```text
aurea-bootstrap/
  compose-bundles/
    <bundle>/
      compose.yaml
  releases/
    2026.11.4/
      images.env
      manifest.yaml
      notes_pl.md
      notes_en.md
  channels/             # optional
    dev/
      images.env
      manifest.yaml
  current-release -> releases/2026.11.4
  compose.yaml
  aurea
  installer/
```

---

## Docker Compose model

A single Compose file is used per bundle:

```text
compose-bundles/<bundle>/compose.yaml
```

### Profiles

Compose Profiles are used to enable optional parts of the platform.

- services without `profiles` belong to **core**
- services with `profiles: ["bpmn"]` belong to **bpmn**
- the **ocr** profile starts [local document recognition](docs/aurea-cli.md#document-recognition) for Dashboards, independently of BPMN. It is off by default.
- the **llm** profile starts a [local language model](docs/aurea-cli.md#local-language-model) for optional field suggestions. It is off by default. The first start downloads 2.5 GB of model weights.

Examples:

- no `COMPOSE_PROFILES` → core only
- `COMPOSE_PROFILES=bpmn` → core + bpmn
- `COMPOSE_PROFILES=database,bpmn,ocr` → core + managed PostgreSQL + BPMN + OCR
- `COMPOSE_PROFILES=database,ocr,llm` → core + managed PostgreSQL + OCR + local language model

`aurea target show <version>` reports whether this installer can use the release. Historical manifests remain readable even when the bundle has been retired. `aurea target use-latest` skips those releases and releases marked `deployable: false`. Public distributions contain only their published releases and may omit historical tags and channels.

Profiles are read from local `.env`.

---

## Operational CLI

Use the `aurea` command for target selection and runtime operations.

```bash
./aurea target use <version>
./aurea target use-latest
./aurea target show
./aurea target refresh
```

Replace `<version>` with a release available in `releases/`. If the distribution provides a channel, it can also be selected by name or by its `channels/<name>` path.

Target selection validates that the target directory, `manifest.yaml`, `images.env`, and referenced `compose_bundle` exist.

Bootstrap and Release Manager share the check for [required intermediate releases](docs/aurea-cli.md#required-intermediate-releases). `current-release` selects the target. When a check is needed, Bootstrap reads the image tags of existing Admin, Gateway and Discovery containers. The list of required releases is currently empty.

```bash
./aurea up
./aurea up --pull
./aurea up --exclude-release-manager
./aurea up --exclude-proxy
./aurea pull
./aurea target fingerprint
./aurea target apply --exclude-release-manager --exclude-proxy
./aurea status
./aurea down
./aurea logs engine
./aurea logs engine 200 --follow
./aurea up dashboard
./aurea up modeler
./aurea down dashboard
```

Runtime commands use the active target, generated `compose.yaml`, local `.env`, `COMPOSE_ENV_FILES`, `COMPOSE_PROFILES`, and optional `docker-compose.override.yaml`.

---

## Typical workflow on environment

### Select a release

```bash
./aurea target use-latest
```

For a specific version, use `aurea target use <version>` with a version available in the repository.

### Check selected target

```bash
./aurea target show
```

### Validate Compose model

```bash
docker compose \
  --env-file .env \
  --env-file current-release/images.env \
  -f compose.yaml \
  config
```

### Start services

```bash
./aurea up
```

### Check status

```bash
./aurea status
```

### Stop services

```bash
./aurea down
```

---

## Notes

- `.env` is local and not versioned
- `images.env` belongs to a target (release or channel)
- `manifest.yaml` is intentionally lightweight
- release notes are maintained for immutable releases
- compose topology is versioned separately through `compose_bundle`
