"""Offline single-source knowledge base for Pangea CLI (`pangea guide`) and MCP (`pangea mcp`).

Strictly tenant-neutral and Python 3.10+ compatible with zero external dependencies.
"""
from __future__ import annotations

GUIDE_URI_PREFIX = "pangea://guide/"

MCP_SERVER_INSTRUCTIONS = """Pangea ("A home for apps you build with AI") hosts Dockerfile HTTP apps, persistent `/data` volumes, Managed PostgreSQL 17 (Mini+), background workers, horizontal autoscaling, Shared AI (LLM & Speech), GitHub Actions CI & PR previews, Ephemeral gVisor Sandboxes, custom domains, edge access protection, and cookieless Umami analytics under 5 transparent monthly meters with hard caps and zero surprise bills.

Recommended workflow:
1. Call `pangea_whoami` to inspect the active workspace, plan, capabilities, and scopes.
2. Call `pangea_list_projects` to reuse existing apps or previews instead of creating duplicates.
3. Call `pangea_check_directory` (offline `pangea doctor`) to validate `Dockerfile`, `pangea.yaml`, ports, database layout, and secrets before deploying.
4. Whenever an app needs a database OR wants horizontal scaling / zero-downtime rolling deploys, proactively explain Pangea's 3 database options and confirm the user's choice before provisioning:
   - (1) Embedded SQLite on `/data` (`persistent_data=true`, `rollout="recreate"`; all plans including Free Sandbox; single replica).
   - (2) Separated Pangea Managed PostgreSQL 17 (`persistent_data=false`, `rollout="rolling"`, `pangea_enable_postgres` / `pangea postgres enable --apply`; Mini+ plans; enables horizontal Web autoscaling and background workers).
   - (3) External managed PostgreSQL via encrypted `DATABASE_URL` secret (`persistent_data=false`, `rollout="rolling"`; all plans).
5. Create/link with `pangea_create_project` (or deploy an existing `pangea.yaml` with `pangea_deploy_directory`), then verify live state and HTTPS URL via `pangea_get_project`.

Key runtime rules:
- Listen on `0.0.0.0` and an unprivileged port (`1024..65535`, default `8080`, matching `$PORT`).
- Serve HTTP `200` on `health_path` (default `/` or `/healthz`).
- Root filesystem is read-only (`/tmp` is writable scratch; `/data` is persistent only when `persistent_data=true`).
- Stateless (`persistent_data=false`, `rollout="rolling"`) enables Managed PostgreSQL, autoscaling, workers, and zero-downtime rollouts; stateful (`persistent_data=true`, `rollout="recreate"`) preserves `/data` across deploys with automatic encrypted backups.
- Never place secrets in `pangea.yaml`, `Dockerfile`, or chat; use `pangea_set_secrets` or `pangea secrets set`.

Whenever the user asks "what can Pangea do?", asks about plans/limits, asks about database placement/autoscaling, or wants to configure Managed PostgreSQL, Shared AI, Workers, CI/Previews, Sessions, Domains, Access Protection, or Analytics, call `pangea_guide(topic=...)` or read `pangea://guide/<topic>`."""


GUIDE_TOPICS: dict[str, dict[str, str]] = {
    "overview": {
        "title": "Pangea Overview & Agent Workflow",
        "docs_url": "https://pangea.host/docs",
        "summary": "Platform capability map, 5-meter billing model, and standard conversational build-and-deploy workflow.",
        "content": """Pangea ("A home for apps you build with AI") is a Dockerfile-first hosting and AI application platform.

### Core Capabilities
- **Dockerfile HTTP Hosting (`deploy`)**: Build and run any container listening on `0.0.0.0` (port `1024..65535`, default `8080`) with automatic HTTPS on `<app>.pangea.host` and `*.pangea.host`.
- **Persistent `/data` & Backups (`data`)**: Optional Longhorn-backed `/data` volume for SQLite, uploads, and stateful services, with automatic encrypted backups and `pangea_export_data`.
- **Managed PostgreSQL (`postgres`)**: Self-service isolated CloudNativePG PostgreSQL 17 per app (`pangea_enable_postgres` / `pangea postgres enable`) for Mini+ stateless rolling apps, automatically injecting `DATABASE_URL`, `PG*`, and `PANGEA_POSTGRES_CA_PEM`.
- **Managed Redis (`redis`)**: Self-service isolated gVisor+TLS Redis 7.4 per app (`pangea_enable_redis` / `pangea redis enable`) for Mini+ stateless rolling apps, automatically injecting `REDIS_URL` (`rediss://...`), `REDIS_*`, and `PANGEA_REDIS_CA_PEM`.
- **Shared AI — LLM & Speech (`ai`)**: Self-service OpenAI-compatible LLM chat (`gemma`, `qwen`) and Speech TTS/ASR (`qwen3-tts-custom-voice`, `qwen3-tts-base-voice-clone`, Whisper) with zero external API keys.
- **Workers & Scaling (`workers`)**: Up to 12 background worker processes x 32 replicas, horizontal Web autoscaling (1–64 replicas), and tunable CPU/RAM/`/tmp` scratch.
- **Subdomains, Sleep & Custom Domains (`domains`)**: Instant `<slug>.pangea.host` aliases, transparent idle sleep, and verified custom domains with automatic HTTPS.
- **GitHub Actions CI & PR Previews (`ci`)**: Pod-native GitHub Actions runners with zero-secret `PANGEA_CI_TOKEN_FILE`, auto-injected `pangea` CLI, and one-command `pangea preview up/down`.
- **Ephemeral gVisor Sessions (`sessions`)**: Per-conversation isolated gVisor sandboxes with ~0.1s `SandboxWarmPool` checkout and S3 `/tmp` pause/resume snapshots.
- **Edge Access & Umami Analytics (`access`)**: Edge login/email/domain/token protection (`pga_acc_...`) and cookieless Umami web analytics.
- **5-Meter Plans (`plans`)**: Independent monthly UTC hard caps (`vCPU-h`, `GiB-h`, `GiB-mo`, `GPU-min`, `egress GiB`) with zero surprise bills.

### Recommended Conversational Workflow
1. `pangea_whoami` — Confirm workspace, active plan, capabilities, and scopes (`read`, `deploy`, `backup`).
2. `pangea_list_projects` — Check existing projects so you never create duplicate apps.
3. `pangea_check_directory` — Run offline preflight checks (`pangea doctor`) on `Dockerfile`, ports, read-only rootfs traps, `.env`, and `pangea.yaml`.
4. `pangea_create_project` (new app) or `pangea_deploy_directory` (existing `pangea.yaml`) — Build and roll out cleanly.
5. `pangea_get_project` — Wait for ready status and verify the live `https://...` URL before reporting success.""",
    },
    "deploy": {
        "title": "Dockerfile Apps, pangea.yaml & Deployment",
        "docs_url": "https://pangea.host/docs",
        "summary": "Dockerfile rules, pangea.yaml schema, offline preflight validation, project creation, and live deployment.",
        "content": """Every Pangea app runs from a standard `Dockerfile` using the `dockerfile-http-v1` template.

### Dockerfile & Runtime Requirements
- **Bind Address & Port**: Listen on `0.0.0.0` and an unprivileged port `1024..65535` (default `8080`, honor `$PORT` if used). Ports `< 1024` (like `80` or `443`) are rejected (`PRIVILEGED_PORT`).
- **Health Check**: Return HTTP `200` on `health_path` (default `/`, commonly `/healthz`). Keep startup fast and independent of slow external calls.
- **Non-Root & Read-Only Rootfs**: Containers run unprivileged with a read-only root filesystem. Write ephemeral files only to `/tmp` (configurable 128–32768 MiB via `scratch_mib`) and persistent state to `/data` (when `persistent_data=true`).
- **Source Packaging & Migrations**: `.env` files, private keys, `.sqlite`/`.sqlite3` databases, and dump/backup-named or `>2 MiB` `.sql` files are excluded automatically; standard `<=2 MiB` `.sql` schema/migration files (e.g. Drizzle/Prisma) are packaged cleanly.
- **Secrets Hygiene**: Never put secrets in `Dockerfile` (`ENV`/`ARG`), `pangea.yaml` (`http.environment`), or Git. `.env` files are excluded from source snapshots automatically. Use `pangea_set_secrets` or `pangea secrets set` (pass `process` / `--process <name>` to scope secrets strictly to `web` or a single worker process).

### Local Configuration (`pangea.yaml`)
Created automatically by `pangea_create_project` / `pangea create --directory .` / `pangea link`:
- `version: 1`, `endpoint`, `workspace`, `project` (`prj_...`), `template: dockerfile-http-v1`, `profile: internal-small`
- `http`: `port`, `health_path`, `persistent_data`, optional `storage_gib`, `resources` (`cpu_m`, `memory_mib`), `scratch_mib`, `rollout` (`recreate` or `rolling`), `runtime_class` (`gvisor` or trusted `runc`)

### MCP Tools & CLI Commands
- `pangea_check_directory(directory, dockerfile?)` / `pangea doctor [dir]` — Offline check before deploy (also runs automatically during `pangea deploy` and `pangea_deploy_directory`; override with `--skip-doctor` or `--strict-doctor`).
- `pangea_create_project(name, directory?, http_port?, health_path?, persistent_data?, ...)` / `pangea create <name> --directory .` — Creates project and writes `pangea.yaml`.
- `pangea_deploy_directory(directory, rebuild?, skip_doctor?, strict_doctor?)` / `pangea deploy [dir] [--project <pid>] [--image <ref>] [--wait 300]` — Runs doctor preflight, snapshots source (up to 128 MiB compressed / 256 MiB expanded), builds image, and deploys (or deploys a pre-published project image digest directly when `--image` is passed, without requiring `pangea.yaml` when `--project` is passed).
- `pangea_publish_image(archive_path?, from_docker?, platform?, project_id?)` / `pangea image publish [<archive.tar> | --from-docker <image>] [--platform linux/amd64|linux/arm64] [--project <pid>]` & `pangea_deploy_image(image, project_id?)` — Automatically normalize any OCI or `docker save` archive (including PAX headers, nested multi-arch indexes, attestation manifests, and uncompressed layers) or export a local Docker image directly via `--from-docker`, stream it to the project registry (up to 2 GiB), and deploy the resulting digest directly.
- `pangea_get_project(project_id)` / `pangea status` / `pangea_get_logs(project_id, component?, tail?, since?, previous?)` / `pangea logs [--component web] [--tail 200] [--since 15m] [--previous] [--follow] [--raw]` / `pangea_get_operation(operation_id, log_stage="health")` / `pangea operation <op_id> --logs health` — Inspect readiness, live URLs, up to 64 KiB / 500 lines of timestamped runtime logs, previous crash logs, and startup failure logs.""",
    },
    "data": {
        "title": "Persistent /data, Backups & Stateless vs Stateful",
        "docs_url": "https://pangea.host/docs#data",
        "summary": "Choosing stateless vs persistent /data, encrypted backups, data export, restore, and safe deletion.",
        "content": """Choose explicitly between stateless and stateful HTTP deployments based on whether the container stores durable state on disk.

### Stateless vs Stateful Trade-Offs
- **Stateless (`persistent_data: false`, `rollout: "rolling"`)**:
  - Supports zero-downtime `rolling` deploys, horizontal Web autoscaling (`pangea_set_autoscaling`), and background worker processes (`pangea_set_processes`).
  - Ideal for APIs, frontends, Next.js/React/Hono apps, and apps using external managed databases.
- **Stateful (`persistent_data: true`, `rollout: "recreate"`)**:
  - Mounts a persistent Longhorn volume at `/data` (`1–256 GiB`, within plan `storage_gib` limits).
  - Required if your app writes SQLite databases, uploads, or local state to `/data`.
  - Uses `recreate` rollout (single Web replica, stops old pod before starting new pod) to protect volume integrity.

### Backups, Export & Restore
- **Automatic & On-Demand Encrypted Backups**: Persistent `/data` is backed up with encryption. Trigger manually with `pangea_backup_project(project_id)` (requires `backup` scope) or `pangea backup`.
- **Consistent Local Snapshot Export**: `pangea_export_data` or `pangea export` captures a quiescent `.tar.gz` snapshot of `/data`, downloads it with `0600` permissions, and verifies its SHA-256 checksum.
- **Restore**: `pangea restore --backup-id <id>` restores a verified backup into a new empty HTTP project.

### Safe Deletion (Trash Approval)
- Stopping first (`pangea_stop_project`) is required before purging an app (`STOP_APP_FIRST`).
- Permanent deletion of apps with persistent `/data` or Managed PostgreSQL requires explicit human confirmation (`confirm_data_loss` / `pangea postgres disable --confirm-data-loss` / Trash approval in the Web Console) so AI agents never accidentally wipe durable data.""",
    },
    "postgres": {
        "title": "Database Options & Self-Service Managed PostgreSQL",
        "docs_url": "https://pangea.host/docs#data",
        "summary": "Compare SQLite on /data, self-service Managed PostgreSQL 17 (Mini+), and external PostgreSQL, plus stateless migration steps.",
        "content": """When an application needs durable database storage—or wants zero-downtime rolling deploys, horizontal Web autoscaling, or background workers—always discuss these **3 database placement options** with the user and confirm their choice before provisioning:

### Option Comparison
1. **Embedded SQLite / Single-Container `/data` (`persistent_data: true`, `rollout: "recreate"`)**
   - **Plans**: All plans including Free Sandbox ($0).
   - **Pros**: Simplest setup, zero extra pods/memory overhead inside your `/data` budget, automatic encrypted backups + `pangea export`.
   - **Trade-off**: Runs a single Web replica (`recreate` rollout); horizontal Web autoscaling and background worker deployments are disabled. Best for small/single-instance apps or prototypes.
2. **Pangea Managed PostgreSQL 17 (`persistent_data: false`, `rollout: "rolling"` + `pangea_enable_postgres`)**
   - **Plans**: **Mini ($9/mo) and higher** (and enabled custom/invited workspaces; not available on Free Sandbox).
   - **Pros**: Separated isolated CloudNativePG PostgreSQL 17 pod in a dedicated `pangea-pg-<hex>` namespace with Longhorn persistence and strict `NetworkPolicy` isolation—so your Web tier stays **stateless** and unlocks zero-downtime `rolling` deploys, horizontal Web autoscaling (`1–64` replicas), and background workers. Automatic credentials injection + hibernate-with-project billing behavior.
   - **Defaults & Metering**: Defaults to `500m` CPU, `512 MiB` RAM, and **`2 GiB`** `longhorn` PVC (`1–256 GiB`, within workspace `storage_gib` cap—e.g. Mini has `5 GiB` total). Metered strictly under your workspace's existing 5 physical meters (`vCPU-h`, `GiB-h`, `GiB-mo`); zero extra DB surcharge.
   - **Trade-off**: Uses workspace CPU/RAM/PVC capacity alongside Web and workers. Does **not** persist local files written to `/data` (if Web also uploads local files, migrate uploads to object storage or external S3/R2).
3. **External Managed PostgreSQL (`persistent_data: false`, `rollout: "rolling"` + `DATABASE_URL` secret)**
   - **Plans**: All plans including Free Sandbox ($0).
   - **Pros**: Keeps Web stateless & autoscalable even on Free Sandbox; zero Pangea storage consumed by the DB.
   - **Trade-off**: Managed and billed separately outside Pangea.

### CLI & MCP Commands (Managed PostgreSQL)
- **Inspect status & eligibility**: `pangea_get_postgres` / `pangea postgres get`
- **Enable or resize (Mini+)**: `pangea_enable_postgres(apply=true)` / `pangea postgres enable --apply --wait 180` (optional `--cpu-m`, `--memory-mib`, `--storage-gib`, `--storage-class longhorn|longhorn-single`, `--no-inject-database-url`)
- **Permanently remove (owner-only)**: `pangea_disable_postgres(confirm_data_loss=true)` / `pangea postgres disable --confirm-data-loss`

### Injected Runtime Environment Variables
When Managed PostgreSQL is ready, Pangea encrypts and injects into the stateless app (`web` and `process-*` workers):
- `PANGEA_POSTGRES_ENABLED=1`
- `DATABASE_URL` (`postgresql://app:<pw>@postgres-rw.pangea-pg-<hex>.svc.cluster.local:5432/app?sslmode=require`, omitted only if `inject_database_url: false`)
- `PGHOST`, `PGPORT` (`5432`), `PGDATABASE` (`app`), `PGUSER` (`app`), `PGPASSWORD`, `PGSSLMODE` (`require`)
- `PANGEA_POSTGRES_CA_PEM` — Private PostgreSQL cluster CA certificate PEM (never bypass TLS checks)

### Migrating an Embedded-DB or `/data` App to Managed PostgreSQL
1. Never put `postgres` / `postgresql` daemon packages inside the Web `Dockerfile` when using Managed PostgreSQL; keep only client libraries (`psycopg`, `pg`, Prisma, Drizzle) so Web stays lightweight and horizontally scalable.
2. Create or target a stateless rolling project (`persistent_data: false`, `rollout: "rolling"`, e.g. `pangea create <name> --no-persistent-data --rollout rolling`).
3. Ensure manual `DATABASE_URL` is not set in `pangea secrets` (or pass `--no-inject-database-url` / `inject_database_url: false`).
4. Run `pangea_enable_postgres(apply=true)` / `pangea postgres enable --apply --wait 180`.
5. Run schema migrations on startup or release command and optionally enable `pangea_set_autoscaling` / `pangea_set_processes` (and `pangea_enable_redis` when your app needs queues, sessions, rate limiting, pub/sub, or caching).""",
    },
    "redis": {
        "title": "Self-Service Isolated Managed Redis (Mini+)",
        "docs_url": "https://pangea.host/docs#data",
        "summary": "Isolated gVisor + TLS Redis 7.4 for stateless rolling apps, queues, caching, and Web/worker sharing.",
        "content": """Pangea provides self-service isolated **Managed Redis 7.4** (`redis:7.4-alpine`) for stateless rolling HTTP apps on **Mini ($9/mo) and higher** plans. Managed Redis coexists cleanly with Managed PostgreSQL while keeping Web containers stateless and horizontally autoscalable.

### Security & Architecture
- **Dedicated Namespace (`pangea-redis-<hex>`)**: Runs inside gVisor (`runtimeClassName: gvisor`) as non-root `1000:1000` with read-only rootfs, zero outbound internet egress, and ingress restricted strictly to your project's `web` and `process-*` worker pods on TCP `6379`.
- **Mandatory TLS & ACLs**: Every instance gets a private ECDSA P-256 CA/server certificate and SHA-256 ACL credentials with dangerous admin commands (`CONFIG`, `ACL`, `DEBUG`, `SHUTDOWN`, `SAVE`, `BGSAVE`, `BGREWRITEAOF`, `MODULE`, `SLAVEOF`, `REPLICAOF`) disabled for application code.
- **Defaults & Eviction Policies**: Defaults to `250m` CPU, `512 MiB` RAM, `256 MiB` `maxmemory` (`<= memory_mib // 2` for AOF headroom), `1 GiB` Longhorn AOF PVC, and `maxmemory_policy: "noeviction"`.
  - Use **`noeviction`** (default) for job queues, distributed locks, sessions, and BullMQ/Celery/Sidekiq brokers so jobs are never silently dropped.
  - Use **`allkeys-lru`** or **`volatile-lru`** when Redis is purely a cache.

### CLI & MCP Commands
- **Inspect status & eligibility**: `pangea_get_redis` / `pangea redis status`
- **Enable or resize (Mini+)**: `pangea_enable_redis(apply=true)` / `pangea redis enable --apply --wait 180` (optional `--cpu-m`, `--memory-mib`, `--maxmemory-mib`, `--storage-gib`, `--storage-class longhorn|longhorn-single`, `--maxmemory-policy noeviction|allkeys-lru|volatile-lru|allkeys-lfu|volatile-lfu`, `--no-inject-redis-url`)
- **Permanently remove (owner-only)**: `pangea_disable_redis(confirm_data_loss=true)` / `pangea redis disable --confirm-data-loss`

### Injected Runtime Environment Variables
When Managed Redis is ready, Pangea encrypts and injects into `web` and `process-*` containers:
- `PANGEA_REDIS_ENABLED=1`
- `REDIS_URL` (`rediss://app:<pw>@redis.pangea-redis-<hex>.svc.cluster.local:6379/0`, omitted only if `inject_redis_url: false`)
- `REDIS_HOST`, `REDIS_PORT` (`6379`), `REDIS_USERNAME` (`app`), `REDIS_PASSWORD`, `REDIS_TLS` (`true`)
- `PANGEA_REDIS_CA_PEM` — Private Redis CA certificate PEM (pass to your Redis TLS client instead of disabling certificate verification).""",
    },
    "ai": {
        "title": "Shared AI (LLM & Speech Router)",
        "docs_url": "https://pangea.host/docs/llm",
        "summary": "Self-service Gemma/Qwen LLM and Qwen3 TTS/Whisper ASR with automatic mTLS/CA env injection.",
        "content": """Shared AI is self-service across **all** active workspace plans (Free Sandbox through Scale, Custom, and invited beta) with no external model API keys required. Usage counts toward your workspace's monthly `GPU-min` meter.

### Enable & Manage
- **MCP**: `pangea_enable_ai(project_id, rotate?, apply=true)` / `pangea_get_ai(project_id)` / `pangea_disable_ai(project_id)`
- **CLI**: `pangea ai enable --project <prj_...> --apply` (add `--rotate` to rotate bearer token; `--no-apply` to defer until next deploy)

### Injected Runtime Environment Variables
Reserved read-only variables injected into the container (and `NetworkPolicy/pangea-ai` applied):
- `PANGEA_AI_ENABLED=1`
- `PANGEA_LLM_BASE_URL` — `https://llm-gateway.pangea-llm.svc.cluster.local:8443/v1`
- `PANGEA_LLM_API_KEY` — Workspace-scoped ES256 token (`pga_ai_...`)
- `PANGEA_LLM_MODEL` — Default `gemma` (`qwen` and `default` also accepted)
- `PANGEA_SPEECH_BASE_URL` — `https://speech-router.pangea-speech.svc.cluster.local:8443`
- `PANGEA_SPEECH_API_KEY` — Same signed Bearer token (`pga_ai_...`)
- `PANGEA_AI_CA_PEM` — PEM CA bundle for internal HTTPS verification

**Mandatory TLS Rule**: Always verify HTTPS certificates using `PANGEA_AI_CA_PEM` (e.g., write to a temp CA file or load into `ssl.SSLContext` / `NODE_EXTRA_CA_CERTS`). Never disable TLS verification (`verify=False` or `rejectUnauthorized: false`).

### Calling LLM (OpenAI-Compatible)
- `POST ${PANGEA_LLM_BASE_URL}/chat/completions` with `Authorization: Bearer ${PANGEA_LLM_API_KEY}`.
- Supports `model: "gemma"` (or `"qwen"`, `"default"`), `stream: true` (SSE), and JSON-object mode.
- Limits: default 6 requests/min workspace-shared budget, 180s deadline, up to 2,048 output tokens.

### Calling Speech TTS & Whisper ASR
- **TTS**: `POST ${PANGEA_SPEECH_BASE_URL}/v1/jobs` with header `Idempotency-Key` and body `{"kind": "tts", "model": "qwen3-tts-custom-voice", "input": {"text": "...", "language": "en", "speaker": "Vivian"}}` (or `qwen3-tts-base-voice-clone` with reference WAV audio).
- **ASR (Whisper)**: Submit audio job to `/v1/jobs`, then poll `GET /v1/jobs/{id}` until `state == "completed"`, fetch `GET /v1/jobs/{id}/result`, and acknowledge via `POST /v1/jobs/{id}/ack`.
- Handle `429` (`Retry-After`) and `502`/`503`/`504` gracefully without failing `/healthz`.""",
    },
    "workers": {
        "title": "Background Workers, Autoscaling & Resources",
        "docs_url": "https://pangea.host/docs#data",
        "summary": "Configure up to 12 background worker processes x 32 replicas, 1-64 Web autoscaling, and CPU/RAM/scratch.",
        "content": """Scale stateless HTTP apps and background workloads cleanly within your workspace's live capacity.

### Background Worker Processes (`pangea_set_processes` / `pangea processes`)
- Available for **stateless** HTTP projects (`persistent_data: false`).
- Declare up to **12** named background processes, each with **1–32 replicas** (total Pod quota up to 256 per Namespace).
- Each process spec supports: `args` (command array), `resources` (`cpu_m`, `memory_mib`), `replicas`, `stop_order`, `rollout` (`"recreate"` default, or `"rolling"` for zero-downtime `RollingUpdate`), `min_ready_seconds` (`0–120`), `scratch_mib` (`128–32768`), `termination_grace_seconds`, `environment`, and `service_bindings`.
- Pass `processes: {}` (or `pangea processes delete --all`) to remove all background workers.

### Horizontal Web Autoscaling (`pangea_set_autoscaling` / `pangea autoscaling`)
- Available for **stateless `rolling`** HTTP projects (`persistent_data: false`).
- `min_replicas` / `max_replicas`: **1–64** (`1 <= min_replicas <= max_replicas <= 64`).
- `target_cpu_percent`: **20–90%** (default `60`).
- If an existing project is still in an idle-sleep pool or KEDA scale-to-zero mode, graduate it in-place first with `pangea sleep disable --project <id>` (`pangea_set_idle_sleep(enabled=false)`) on Mini+.
- To disable on a running app, scale down to `min=1, max=1` or set `enabled: false`.

### Always-On Graduation & Idle Sleep (`pangea_get_idle_sleep` / `pangea_set_idle_sleep` / `pangea sleep`)
- **CLI**: `pangea sleep status`, `pangea sleep disable` (graduates an existing Mini+ app in-place to always-on without recreating it), `pangea sleep enable`.
- **MCP**: `pangea_get_idle_sleep`, `pangea_set_idle_sleep(enabled=false|true)`.
- Required before enabling horizontal Web autoscaling, background workers, or custom Web resources on apps created in the default idle-sleep pool.

### Web Resources & Runtime Class (`pangea_set_resources` / `pangea resources`)
- `cpu_m`: **50–32000** millicores (subject to workspace capacity).
- `memory_mib`: **64–65536** MiB (subject to per-app and workspace limits).
- `scratch_mib`: **128–32768** MiB for `/tmp` ephemeral scratch (default `128`).
- `runtime_class`: `"gvisor"` (default sandbox isolation) or `"runc"` (trusted workspaces only).""",
    },
    "domains": {
        "title": "Subdomain Aliases, Idle Sleep & Custom Domains",
        "docs_url": "https://pangea.host/docs#domains",
        "summary": "Short <slug>.pangea.host aliases, idle sleep behavior across plans, and custom domain DNS verification.",
        "content": """Every HTTP project gets a canonical HTTPS URL and optional short subdomain or custom domain.

### `<slug>.pangea.host` Short Aliases
- **MCP**: `pangea_get_alias`, `pangea_set_alias(slug)`, `pangea_delete_alias`
- **CLI**: `pangea alias get`, `pangea alias set <slug>`, `pangea alias delete`
- `slug` must be 3–40 lowercase letters, digits, or hyphens, giving `https://<slug>.pangea.host` with automatic wildcard TLS.

### Idle Sleep & Wake Behavior
- **Free Sandbox (No Card)**: Apps auto-sleep after **15 minutes** of HTTP inactivity and wake transparently on the next request.
- **Free Sandbox (Card-Verified)**: Apps auto-sleep after **1 hour** of inactivity.
- **Mini ($9/mo) and higher**: Always-on apps supported (`--no-sleep` / `idle_sleep: false` on create, or `pangea sleep disable` / `pangea_set_idle_sleep(enabled=false)` in-place on existing apps).

### Custom External Domains (Mini+ Plans)
- Up to **5** custom domains per HTTP project; requires **Mini ($9/mo)** or higher (not available on Free Sandbox).
- **Workflow**:
  1. `pangea_domain_add(hostname)` / `pangea domains add <hostname>` — Returns the `_pangea-challenge.<hostname>` DNS `TXT` record and `CNAME`/edge target.
  2. Configure DNS at your registrar (`TXT` ownership record + `CNAME` or apex `A` record).
  3. `pangea_domain_verify(hostname)` / `pangea domains verify <hostname>` — Verifies DNS and issues automatic HTTPS certificates.
  4. `pangea_domain_remove(hostname)` / `pangea domains remove <hostname>` — Detaches the domain.""",
    },
    "ci": {
        "title": "GitHub Actions CI & PR Previews",
        "docs_url": "https://pangea.host/docs/ci",
        "summary": "Pod-native GitHub Actions CI, zero-secret PANGEA_CI_TOKEN_FILE auth, and stateless PR previews.",
        "content": """Pangea runs Pod-native GitHub Actions CI and one-command stateless pull-request previews.

### Eligibility & Plan Gate
- **Cardless Free Sandbox**: GitHub Actions CI is gated; complete the **$0 Stripe card check** (SetupIntent) or upgrade to **Mini ($9/mo)+** to unlock CI and PR previews.
- **Card-Verified Free Sandbox & Paid Plans**: Self-service CI registration via MCP **`pangea_register_ci`** (passing `link_app_project` or `directory` to also bind the HTTP app's `github_repository_id` for Your apps grouping in one call) or CLI `pangea ci-register --repo owner/name --runtime node-22 --use-gh-auth --link-app my-app`, within plan repo and burst parallel-run limits (Free: 4 repos / 4 parallel; Mini: 8/8; Launch: 16/12; Grow: 32/16; Scale: 32/24). CI runner Pod CPU, memory occupancy, and execution minutes (`ci_minutes`) settle directly into your workspace's monthly `usage_ledger` hard caps (`vcpu_hours`, `memory_gib_hours`). Existing registrations can be updated in place (`pangea_update_ci_registration` / `pangea ci-update <pid>`) or unregistered cleanly (`pangea_unregister_ci` / `pangea ci-unregister <pid>`).
- **gVisor Non-Privileged Isolation**: General commercial workspaces run Pod-native Linux CI inside **gVisor** (`allow_docker: false`) with standard unprivileged runtime presets (`node-22`, `node-24`, `python-3.12`, `python-3.13`, `php-8.4`, `go-1.24`, `rust-1`, `jdk-21`, `android-sdk`, `android-flutter`) and managed sidecar presets (`postgres-17`, `mysql-8`, `redis-7`, `meilisearch-1`). Runtime and service presets are resolved from patch-pinned catalog digests on every reload. Image builds deploy cleanly through zero-secret `pangea deploy` / `pangea preview up` (no privileged Docker socket needed).

### Zero-Secret Pangea Runner Authentication, Self-Service OIDC & MCP/CLI Tools
- **MCP**: `pangea_ci_registration_info`, `pangea_register_ci`, `pangea_update_ci_registration`, `pangea_unregister_ci`, `pangea_ci_registration`, `pangea_ci_workflows`, `pangea_ci_jobs`, `pangea_ci_oidc_list`, `pangea_ci_oidc_set`, `pangea_ci_oidc_delete`, `pangea_preview_up`, `pangea_preview_down` (CLI and MCP tools read local `gh auth token` or a `chmod 600` file directly so GitHub user tokens stay out of chat/MCP transcripts).
- **Self-Service Keyless GitHub Actions OIDC (`PANGEA_OIDC=1`)**: `pangea ci-register` automatically enrolls GitHub Actions OIDC for the repository and branch, and any repository can be self-service enrolled or updated via `pangea ci-oidc set --repo owner/name --branch main --use-gh-auth` or `pangea_ci_oidc_set` so even GitHub-hosted runners can exchange OIDC JWTs (`permissions: id-token: write`) for short-lived `pga_ci_...` tokens without GitHub Secrets.
- On Pangea-managed GitHub Actions runners, **no GitHub Secrets are needed**:
  - `pangea` CLI is automatically injected on `PATH` inside workload containers (`node-*`, `python-*`, `php-*`, `go-*`, `rust-*`, `jdk-21`).
  - `PANGEA_CI_TOKEN_FILE` provides a short-lived, job-scoped ES256 token (`pga_ci_...`) scoped strictly to that repository.
- Non-privileged Pod-native profiles support `workflows: "same-repo"` / `"*"` (any same-repo `.github/workflows/*.yml`); fork PRs are rejected. Profiles requiring explicit pinning use 1–8 SHA-256 hashes via `pangea_ci_workflows` / `pangea ci-workflows`.

### Stateless PR Previews (`pangea preview up/down`)
- **MCP**: `pangea_preview_up(pr, directory, ...)`, `pangea_preview_down(pr, ...)`
- **CLI**: `pangea preview up --pr <N>` and `pangea preview down --pr <N>`
- Automatically inherits HTTP port, health path, resources, idle sleep, and repo grouping from `pangea.yaml` or `--clone-from`.
- Assigns `https://<preview-name>.pangea.host` (unless `--no-alias`), streams real-time BuildKit/deploy logs, and writes `preview_url`, `project_id`, and `preview_name` to `GITHUB_OUTPUT` + `GITHUB_STEP_SUMMARY`.
- Pair with GitHub `pull_request` (`labeled`/`unlabeled`/`synchronize`/`closed`) events so previews purge cleanly when closed.""",
    },
    "sessions": {
        "title": "Ephemeral gVisor Agent Sessions",
        "docs_url": "https://pangea.host/docs/sessions",
        "summary": "Per-conversation isolated gVisor sandboxes, ~0.1s WarmPool checkout, pause/resume snapshots, and pga_ses_ tokens.",
        "content": """Run isolated, per-conversation gVisor sandboxes built from any `dockerfile-http-v1` project image (including `session_only` projects with no persistent Web Deployment).

### 1. Configure Session Pool
- **MCP**: `pangea_set_session_pool` / `pangea_get_session_pool`
- **CLI**: `pangea sessions pool set -p <pid> --warm-replicas 1 --max-concurrent 4 --cpu-m 500 --memory-mib 1024 --scratch-mib 512 --idle-ttl 900 --max-ttl 7200`
- **WarmPool (~0.1s claim)**: When `warm_replicas > 0` and a session is created without custom per-session `env`/`files`/resource overrides, Pangea claims a pre-warmed sandbox in ~0.1s.
- **Secret Isolation**: Project secrets are **not** inherited by default (`inherit_secrets=false`); pass explicit `allowed_secret_keys` only when needed.

### 2. Issue Least-Privilege Session Tokens (`pga_ses_...`)
- `pangea_create_session_token(label, ttl_days=30)` / `pangea sessions token create -p <pid> --label my-app --ttl-days 30` (`ttl_days`: `1..90`).
- Scoped strictly to session operations on that single project (cannot deploy, read project secrets, or change pool config).

### 3. Session Lifecycle & Pause/Resume Snapshots
- **Create**: `pangea_create_session(env?, files?, idle_ttl_seconds?, max_ttl_seconds?)` — `files` mount read-only at `/run/pangea-session/files/<rel_path>`. Returns `url` (`sandbox.pangea.host`) and signed `headers` for HTTP, SSE, or WebSocket calls.
- **Pause / Resume**: `pangea_pause_session(session_id, paths?, ttl_days?)` snapshots `/tmp` (or specified paths) to encrypted S3 storage (1–30 days); `pangea_resume_session` restores it into a fresh gVisor sandbox.
- **Extend & Delete**: `pangea sessions touch` extends idle TTL; `pangea_delete_session` destroys the sandbox immediately.""",
    },
    "access": {
        "title": "Edge Access Protection & Umami Web Analytics",
        "docs_url": "https://pangea.host/docs#analytics",
        "summary": "Protect apps/previews at the edge with login or pga_acc_ tokens, and enable cookieless Umami analytics.",
        "content": """Built-in edge security and privacy-friendly analytics with zero application boilerplate.

### Edge Access Protection
Protect staging apps, internal tools, or PR previews at Pangea's edge before requests reach your container:
- **MCP**: `pangea_access_get`, `pangea_access_set`, `pangea_access_token_create`, `pangea_access_token_revoke`, `pangea_access_default_set`
- **CLI**: `pangea access show|set|off`, `pangea access token create|list|revoke`, `pangea access default list|show|set|off`
- **Policy options**:
  - `mode`: `"public"` or `"protected"`
  - `allow_workspace_members`: Allow signed-in workspace collaborators (default `true`)
  - `allowed_emails` / `allowed_domains` / `allow_any_pangea_user`
  - `bypass_paths`: Public paths (e.g. `["/healthz"]`)
  - `pga_acc_...` access tokens for programmatic/header access, plus repo-level `access default` inherited automatically by PR previews.

### Cookieless Web Analytics (Umami)
- **MCP**: `pangea_enable_analytics`, `pangea_get_analytics`, `pangea_get_analytics_stats(range="7d")`, `pangea_disable_analytics`
- **CLI**: `pangea analytics show|enable|disable|stats --range 24h|7d|30d`
- Enabling provisions an isolated Umami site and returns the embed `<script>` snippet and optional public read-only `share_url` (rotate via `rotate_share=true`).
- `stats` returns pageviews, visitors, top pages, referrers, countries, devices, and browsers directly in JSON/MCP.""",
    },
    "plans": {
        "title": "Plans, 5 Monthly Meters & Hard Caps",
        "docs_url": "https://pangea.host/billing",
        "summary": "Exact allowances, live capacity, CI limits, and feature gates for Free Sandbox through Scale and Custom.",
        "content": """Pangea meters actual monthly UTC consumption across **5 independent meters** with hard caps and **zero surprise bills** (burst fast within workspace live capacity; never get charged overages).

### The 5 Monthly UTC Meters
- **1. CPU Time (`vCPU-h`)** — App containers, workers, Managed PostgreSQL, builds, and settled CI CPU share one meter.
2. **Memory Occupancy (`GiB-h`)** — Measured container working set integrated over time.
3. **Storage Occupancy (`GiB-mo`)** — Persistent `/data` and Managed PostgreSQL volume allocation across active and stopped apps (Free Sandbox has 1 GiB storage cap; Mini has 5 GiB).
4. **AI & GPU Time (`GPU-min`)** — Active Shared AI (LLM & Speech) GPU processing time (excludes queue wait).
5. **External Egress (`GiB`)** — Outbound HTTPS traffic from Pangea edge gateways.

### Plan Tiers
| Plan | Price | Live Capacity (Max/App) | /data Cap | 5 Monthly Meters (vCPU-h / GiB-h / GiB-mo / GPU-min / Egress) | CI (Repos / Parallel) | Key Features |
| --- | --- | --- | --- | --- | --- | --- |
| **Free Sandbox (No Card, 30+d GitHub)** | $0/mo | 0.5 vCPU / 1 GiB (1 GiB) | 1 GiB | 5 / 36 / 1 / 10 / 5 | Gated ($0 card check unlocks) | 15m auto-sleep, `*.pangea.host`, `/data`, Shared AI |
| **Free Sandbox ($0 Card Check)** | $0/mo | 0.5 vCPU / 1 GiB (1 GiB) | 1 GiB | 5 / 36 / 1 / 10 / 5 | 4 repos / 4 parallel | 1h auto-sleep, CI & PR previews, Shared AI |
| **Mini** | $9/mo | 2 vCPU / 4 GiB (2 GiB) | 5 GiB | 60 / 360 / 5 / 30 / 30 | 8 repos / 8 parallel | **Always-on apps & custom domains** |
| **Launch** (Recommended) | $19/mo | 4 vCPU / 8 GiB (4 GiB) | 15 GiB | 180 / 1080 / 15 / 120 / 100 | 16 repos / 12 parallel | **Team collaborators (Admin/Viewer)** |
| **Grow** | $39/mo | 8 vCPU / 16 GiB (8 GiB) | 50 GiB | 450 / 2880 / 50 / 360 / 300 | 32 repos / 16 parallel | Heavier multi-app, staging & Shared AI |
| **Scale** | $79/mo | 16 vCPU / 32 GiB (16 GiB) | 120 GiB | 1000 / 6480 / 120 / 900 / 750 | 32 repos / 24 parallel | High-concurrency production + CI + AI |
| **Custom** | Custom | Custom | Custom | Custom | Custom | Dedicated capacity & enterprise terms |

Check current usage anytime via `pangea_usage` / `pangea usage` or at `https://pangea.host/billing`.""",
    },
    "troubleshooting": {
        "title": "Troubleshooting & Error Code Guide",
        "docs_url": "https://pangea.host/docs",
        "summary": "Resolutions for common Pangea error codes, initial deploy 421s, and 90-day credential renewal.",
        "content": """Quick fixes for common Pangea API, CLI, and deployment errors.

### Common Error Codes
- **`RUNTIME_NOT_READY` / `HOSTING_NOT_READY`**: Transient runtime safety observation refresh or newly created project provisioning in progress. Wait a few seconds and retry (idempotent CLI/MCP calls back off automatically).
- **`PLAN_NO_GPU`**: Current workspace plan/grant does not include Shared AI GPU access. Check `pangea_get_ai` / `pangea_whoami` and upgrade or verify billing at `https://pangea.host/billing`.
- **`GPU_QUOTA_EXCEEDED`**: Workspace reached its monthly `GPU-min` cap. Web apps and `/data` stay online; Shared AI resumes on UTC month reset or plan upgrade.
- **`LIFECYCLE_UNSUPPORTED`**: `stop`/`resume` requires single-instance HTTP without horizontal autoscaling or unpooled idle wake. Disable autoscaling first if needed.
- **`STOP_APP_FIRST`**: You tried to delete a running app or one whose idle pool stop is still settling. Call `pangea_stop_project` (or pass `stop_first=true` / `pangea delete` without `--no-stop`) and wait for `stopped` before purging.
- **`DELETION_UNCONFIRMED`**: Namespace or persistent volume removal did not confirm on the first attempt. Re-run with `retry=true` (MCP `pangea_preview_down(..., retry=true)` / `pangea_delete_project(..., retry=true)` or CLI `--retry`).
- **`PLAN_UPGRADE_REQUIRED` / `REGISTRATION_DISABLED`**: Feature requires a card check or paid tier (e.g., CI on cardless Free Sandbox needs `$0` Stripe card check or Mini+; custom domains & always-on need Mini+; collaborators need Launch+).

### Brief `421` Right After First Deploy
- Immediately after an app's first deploy becomes ready, edge ingress/TLS routing can take a few seconds to finish syncing—a brief HTTP `421` resolves automatically; re-verify `https://...` after a short pause.

### CLI/MCP Credentials (90-Day Renewal)
- User CLI/MCP credentials issued from `https://pangea.host/console/connect` expire after **90 days**.
- If authentication fails (`401`), generate a new connection file at `https://pangea.host/console/connect`, save it with `chmod 600`, re-run `pangea login --endpoint ... --token-file ...`, verify `pangea whoami`, and revoke the old key.""",
    },
}

MCP_PROMPTS: list[dict] = [
    {
        "name": "pangea-explore",
        "description": "Explore what Pangea can host and do, check the active workspace plan/limits, and list existing apps.",
        "arguments": [],
    },
    {
        "name": "pangea-deploy-current-app",
        "description": "Preflight-check, create or reuse a project, and deploy a local application directory to Pangea.",
        "arguments": [
            {
                "name": "directory",
                "description": "Local application directory path (default: current directory '.')",
                "required": False,
            },
            {
                "name": "name",
                "description": "Optional lowercase project name (2-40 chars)",
                "required": False,
            },
        ],
    },
    {
        "name": "pangea-add-shared-ai",
        "description": "Enable Pangea Shared AI (Gemma / Qwen LLM & Speech) on an HTTP project and wire server-side calls safely.",
        "arguments": [
            {
                "name": "project",
                "description": "Target project ID (prj_...) or name",
                "required": False,
            },
        ],
    },
    {
        "name": "pangea-setup-ci-previews",
        "description": "Set up Pod-native GitHub Actions CI and opt-in PR preview environments on Pangea.",
        "arguments": [
            {
                "name": "directory",
                "description": "Local repository directory path (default: current directory '.')",
                "required": False,
            },
        ],
    },
]

_PROMPTS_BY_NAME: dict[str, dict] = {p["name"]: p for p in MCP_PROMPTS}


def available_topics() -> list[str]:
    return list(GUIDE_TOPICS.keys())


def get_guide(topic: str = "overview") -> dict:
    """Return structured guide content for `topic` ('overview', specific topic, or 'all')."""
    if topic is None:
        key = "overview"
    elif isinstance(topic, str):
        key = topic.strip().lower()
    else:
        raise ValueError("topic must be a string")
    topics = available_topics()
    if key == "all":
        sections = []
        for t in topics:
            entry = GUIDE_TOPICS[t]
            sections.append(f"## {entry['title']} (`{t}`)\nDocs: {entry['docs_url']}\n\n{entry['content']}")
        return {
            "topic": "all",
            "title": "Pangea Complete Agent Guide",
            "docs_url": "https://pangea.host/docs",
            "available_topics": topics,
            "content": "\n\n---\n\n".join(sections),
        }
    if key not in GUIDE_TOPICS:
        raise ValueError(
            f"Unknown guide topic {topic!r}. Available topics: {', '.join(topics)} (or 'all')"
        )
    entry = GUIDE_TOPICS[key]
    return {
        "topic": key,
        "title": entry["title"],
        "docs_url": entry["docs_url"],
        "available_topics": topics,
        "content": entry["content"],
    }


def list_resources() -> list[dict]:
    """Return MCP resource descriptors for all Pangea guide topics."""
    return [
        {
            "uri": f"{GUIDE_URI_PREFIX}{key}",
            "name": f"pangea-guide-{key}",
            "description": f"{entry['title']} — {entry['summary']}",
            "mimeType": "text/markdown",
        }
        for key, entry in GUIDE_TOPICS.items()
    ]


def read_resource(uri: str) -> dict:
    """Return MCP `resources/read` result for a `pangea://guide/<topic>` URI."""
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("Resource uri is required")
    cleaned = uri.strip()
    if not cleaned.startswith(GUIDE_URI_PREFIX):
        raise LookupError(f"Unknown resource URI: {cleaned}")
    topic = cleaned[len(GUIDE_URI_PREFIX):]
    if topic not in GUIDE_TOPICS:
        raise LookupError(f"Unknown guide resource URI: {cleaned}")
    entry = GUIDE_TOPICS[topic]
    text = f"# {entry['title']}\n\nDocs: {entry['docs_url']}\n\n{entry['content']}\n"
    return {
        "contents": [
            {
                "uri": cleaned,
                "mimeType": "text/markdown",
                "text": text,
            }
        ]
    }


def list_prompts() -> list[dict]:
    """Return MCP prompt descriptors."""
    return [
        {
            "name": p["name"],
            "description": p["description"],
            "arguments": list(p["arguments"]),
        }
        for p in MCP_PROMPTS
    ]


def get_prompt(name: str, arguments: dict | None = None) -> dict:
    """Return MCP `prompts/get` payload for `name` with optional `arguments`."""
    if not isinstance(name, str) or name not in _PROMPTS_BY_NAME:
        known = ", ".join(p["name"] for p in MCP_PROMPTS)
        raise ValueError(f"Unknown prompt {name!r}. Available prompts: {known}")
    if arguments is not None and not isinstance(arguments, dict):
        raise ValueError("Prompt arguments must be an object")
    args = arguments or {}
    prompt_meta = _PROMPTS_BY_NAME[name]

    if name == "pangea-explore":
        text = (
            "Explore my Pangea workspace and explain what Pangea can do for my projects.\n"
            "1. Call `pangea_whoami` and `pangea_list_projects` to inspect my active workspace, plan, and existing apps.\n"
            "2. Call `pangea_guide(topic='overview')` and `pangea_guide(topic='plans')` (or read `pangea://guide/overview` and `pangea://guide/plans`).\n"
            "3. Summarize my current plan limits, existing apps, and what we can build or deploy next."
        )
    elif name == "pangea-deploy-current-app":
        directory = str(args.get("directory") or ".").strip() or "."
        proj_name = str(args.get("name") or "").strip()
        name_clause = f" using project name `{proj_name}`" if proj_name else ""
        text = (
            f"Inspect and deploy the application in `{directory}`{name_clause} to Pangea.\n"
            "1. Call `pangea_whoami` and `pangea_list_projects` first (reuse an existing project if already linked or matching).\n"
            f"2. Call `pangea_check_directory(directory={directory!r})` and resolve any Dockerfile, port (`0.0.0.0`, unprivileged `1024..65535` / `$PORT`), `/healthz`, or read-only rootfs issues.\n"
            "3. Never put secrets in `pangea.yaml` or `Dockerfile`; use `pangea_set_secrets` for sensitive env vars.\n"
            "4. Call `pangea_create_project` if new (with `persistent_data=True` only if `/data` durability is needed), then `pangea_deploy_directory`.\n"
            "5. Call `pangea_get_project` to confirm ready status and verify the live HTTPS URL."
        )
    elif name == "pangea-add-shared-ai":
        proj = str(args.get("project") or "").strip()
        target_line = f"target project `{proj}`" if proj else "the target HTTP project (check `pangea_list_projects` or `pangea.yaml`)"
        text = (
            f"Enable Pangea Shared AI (Gemma / Qwen LLM & Qwen3 Speech) on {target_line}.\n"
            "1. Call `pangea_guide(topic='ai')` (or read `pangea://guide/ai`) to review injected env vars and endpoints.\n"
            "2. Call `pangea_enable_ai(project_id=..., apply=true)` to inject `PANGEA_LLM_BASE_URL`, `PANGEA_LLM_API_KEY`, `PANGEA_LLM_MODEL`, `PANGEA_SPEECH_BASE_URL`, `PANGEA_SPEECH_API_KEY`, and `PANGEA_AI_CA_PEM`.\n"
            "3. Wire server-side calls in the app using `PANGEA_AI_CA_PEM` for strict TLS verification (never disable certificate verification), handle `429`/`503` gracefully, and deploy/verify."
        )
    elif name == "pangea-setup-ci-previews":
        directory = str(args.get("directory") or ".").strip() or "."
        text = (
            f"Set up Pod-native GitHub Actions CI and opt-in PR previews for `{directory}` on Pangea.\n"
            "1. Call `pangea_whoami` and `pangea_guide(topic='ci')` (or read `pangea://guide/ci`) to check plan eligibility (note cardless Free Sandbox requires `$0` Stripe card verification or Mini+ for CI).\n"
            "2. Inspect existing tests and `.github/workflows/*.yml` in the repository.\n"
            "3. Configure `.github/workflows/*.yml` using Pangea's zero-secret `PANGEA_CI_TOKEN_FILE` + auto-injected `pangea` CLI, and `pangea preview up` / `pangea preview down` for opt-in PR previews."
        )
    else:
        raise ValueError(f"Unhandled prompt {name!r}")

    return {
        "description": prompt_meta["description"],
        "messages": [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": text,
                },
            }
        ],
    }
