"""Zero-dependency stdio Model Context Protocol (MCP) server for Pangea CLI.

Uses the same authenticated Client and Bearer token as `pangea` CLI. Write tools
are advertised and accepted only when `/v1/me` confirms `deploy` (or `backup`) scope.
"""
import json
from pathlib import Path
import re
import sys
import time
import urllib.parse
import uuid

from . import agent_guide
from .cli_capability import require_http_capability
from .source import snapshot
from .templates import DEFAULT, HTTP, TEMPLATES

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PROJECT_ID_RE = re.compile(r"^prj_[0-9a-f]{32}$")
PROJECT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
OPERATION_ID_RE = re.compile(r"^op_[0-9a-f]{32}$")
COMPONENT_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
SECRET_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
PROVISION_WAIT_ATTEMPTS = 15
PROVISION_POLL_SECONDS = 1.0


def _sleep(seconds: float):
    time.sleep(seconds)


def _require_project_id(args):
    pid = args.get("project_id")
    if not isinstance(pid, str) or not PROJECT_ID_RE.fullmatch(pid):
        raise ValueError("Invalid project_id; expected prj_<32hex>")
    return pid


def _require_deploy_scope(client):
    me = client.call("/v1/me")
    scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else []
    if "deploy" not in scopes:
        raise ValueError("Permission denied: token does not have deploy scope")
    return me


def _require_session_scope(client):
    me = client.call("/v1/me")
    scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else []
    if "deploy" not in scopes and "sessions" not in scopes:
        raise ValueError("Permission denied: token requires deploy or sessions scope")
    return me


def _resolve_session_mcp_project(client, args: dict) -> str:
    proj = args.get("project")
    raw_dir = args.get("directory")
    if isinstance(proj, str) and PROJECT_ID_RE.fullmatch(proj.strip()) and str(getattr(client, "token", "") or "").startswith("pga_ses_"):
        return proj.strip()
    if proj is None and raw_dir is None and str(getattr(client, "token", "") or "").startswith("pga_ses_"):
        me = client.call("/v1/me")
        if isinstance(me, dict) and isinstance(me.get("project"), str) and PROJECT_ID_RE.fullmatch(me["project"]):
            return me["project"]
    pid, _ = _resolve_mcp_project(client, args)
    return pid


def _require_export_scope(client):
    me = client.call("/v1/me")
    scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else []
    if "deploy" not in scopes and "backup" not in scopes:
        raise ValueError("Permission denied: token requires deploy or backup scope to export /data")
    return me


def _resolve_mcp_project(client, args: dict) -> tuple[str, dict]:
    from .cli import resolve_target_project
    proj = args.get("project")
    proj_id = args.get("project_id")
    if proj is not None and proj_id is not None and str(proj).strip() != str(proj_id).strip():
        raise ValueError("Specify either project or project_id, not conflicting values")
    selected = proj if proj is not None else proj_id
    raw_dir = args.get("directory")
    if selected is not None and (not isinstance(selected, str) or not selected.strip()):
        raise ValueError("project must be a non-empty project ID (prj_...) or name when provided")
    if raw_dir is not None and (not isinstance(raw_dir, str) or not raw_dir.strip()):
        raise ValueError("directory must be a non-empty local path when provided")
    return resolve_target_project(
        client,
        project_arg=selected.strip() if isinstance(selected, str) else None,
        directory=Path(raw_dir) if isinstance(raw_dir, str) else None,
    )


def _tool_definitions(scopes):
    tools = [
        {
            "name": "pangea_guide",
            "description": (
                "Read Pangea's offline capability, workflow, Shared AI, Workers, Domains, CI, Sessions, "
                "Access, Analytics, Plans, and Troubleshooting guides (no API call required)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": [*agent_guide.available_topics(), "all"],
                        "default": "overview",
                        "description": "Guide topic (default: 'overview'; pass 'all' for the complete guide)",
                    }
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_whoami",
            "description": "Inspect the current Pangea workspace, role, scope mode, and permitted capabilities.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "pangea_list_projects",
            "description": "List all accessible apps, PR previews, and CI projects in the current workspace scope.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "pangea_get_project",
            "description": "Read detailed runtime state, health, URLs, deploy lock status, and active operation for a project.",
            "inputSchema": {
                "type": "object",
                "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_logs",
            "description": "Read recent application or process logs (default component: web) for an accessible project. Automatically retries cold observations and surfaces previous crash logs when the current container has restarted empty.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                    "component": {"type": "string", "description": "Component name (e.g. web, db, access, or worker name)"},
                    "tail": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Return only the last N lines (1-500)"},
                    "since": {"type": "string", "description": "Filter logs since duration (e.g. 15m, 2h, 1d) or RFC3339 timestamp"},
                    "previous": {"type": "boolean", "description": "Read logs from the previous crashed or restarted container"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_list_operations",
            "description": "List recent deploy, stop, resume, or backup operations for a project.",
            "inputSchema": {
                "type": "object",
                "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_operation",
            "description": "Inspect an operation (op_...) and optionally read its events or build/migration/health logs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "operation_id": {"type": "string", "description": "Operation ID (op_...)"},
                    "include_events": {"type": "boolean"},
                    "log_stage": {"type": "string", "enum": ["build", "migration", "health"]},
                },
                "required": ["operation_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_list_secrets",
            "description": "List encrypted runtime secret names, timestamps, SHA-256 prefixes, and revision for an HTTP project (never plaintext values).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                    "process": {"type": "string", "description": "Optional process scope ('web' or configured worker process name)"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_ai",
            "description": "Inspect self-service Shared AI (LLM & Speech Router) status, eligibility, default model, and injected env var names for an HTTP project.",
            "inputSchema": {
                "type": "object",
                "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_enable_ai",
            "description": (
                "Enable Shared AI (LLM & Speech Router) for an HTTP project. Injects PANGEA_LLM_BASE_URL, PANGEA_LLM_API_KEY, "
                "PANGEA_LLM_MODEL (default 'gemma'; 'qwen' also selectable), PANGEA_SPEECH_BASE_URL, PANGEA_SPEECH_API_KEY, "
                "and PANGEA_AI_CA_PEM into the app runtime (and applies NetworkPolicy/pangea-ai) without external API keys. "
                "For Speech TTS, POST ${PANGEA_SPEECH_BASE_URL}/v1/jobs with Idempotency-Key and "
                "{kind:'tts', model:'qwen3-tts-custom-voice', input:{text, language, speaker}}."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                    "rotate": {"type": "boolean", "description": "Rotate the project's Shared AI bearer token"},
                    "apply": {"type": "boolean", "description": "Immediately roll out changes on a live deployed app (default: true)"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_disable_ai",
            "description": "Disable Shared AI access for an HTTP project and remove managed PANGEA_LLM_*/PANGEA_SPEECH_* credentials.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                    "apply": {"type": "boolean", "description": "Immediately roll out removal on a live deployed app (default: true)"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_check_directory",
            "description": "Run offline preflight validation (`pangea doctor`) on a local directory to catch Dockerfile, port, read-only rootfs, SQLite, or secret packaging issues before deploying.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Local application directory path"},
                    "dockerfile": {"type": "string", "description": "Optional relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)"},
                },
                "required": ["directory"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_ci_registration_info",
            "description": "Inspect workspace GitHub Actions CI eligibility, repository/concurrency limits, and GitHub App installation URL (no GitHub PAT required).",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "pangea_ci_registration",
            "description": "Read the CI registration receipt and active job profiles for an enrolled CI project.",
            "inputSchema": {
                "type": "object",
                "properties": {"project_id": {"type": "string", "description": "CI project ID (prj_...)"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_ci_jobs",
            "description": "List recent GitHub Actions CI jobs or inspect one specific job (job_...) for a CI project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "CI project ID (prj_...)"},
                    "job_id": {"type": "string", "description": "Optional specific CI job ID (job_...)"},
                },
                "required": ["project_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_alias",
            "description": "Read the current custom <slug>.pangea.host public subdomain alias and canonical URL for an HTTP project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_autoscaling",
            "description": "Read HTTP horizontal autoscaling bounds (min/max replicas, target CPU%), eligibility, and Kubernetes sync status for a project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_postgres",
            "description": "Read self-service Managed PostgreSQL (CloudNativePG PostgreSQL 17) status, eligibility, allocated CPU/RAM/PVC spec, internal host, injected env names, and Kubernetes sync state.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_redis",
            "description": "Inspect self-service Managed Redis status, eligibility, resource spec, TLS connection host/port, injected env var names, and sync state.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_idle_sleep",
            "description": "Read a project's current idle-sleep / always-on hosting mode, eligibility, and transition sync state.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_get_processes",
            "description": "Read configured background processes, limits (up to 12 processes x 32 replicas), eligibility, and Kubernetes sync status for a project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_list_domains",
            "description": "List custom domains attached to an HTTP project along with DNS TXT ownership challenge and CNAME setup details.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_usage",
            "description": "Read workspace capacity limits and monthly cumulative usage across CPU, memory, storage, GPU/AI time, and external egress.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "period": {"type": "string", "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$", "description": "Optional UTC month YYYY-MM (defaults to current month)"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pangea_ci_oidc_list",
            "description": "List Keyless GitHub Actions OIDC repository enrollments accessible to this workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string", "description": "Optional workspace ID filter (ws_...)"},
                    "repository_id": {"type": "integer", "description": "Optional numeric GitHub repository ID to fetch one enrollment"},
                },
                "additionalProperties": False,
            },
        },
    ]
    if "deploy" in scopes:
        tools.extend([
            {
                "name": "pangea_create_project",
                "description": "Create a new Dockerfile HTTP project on Pangea and optionally write pangea.yaml into a local directory.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Project name (lowercase letters, digits, hyphens, 2-40 chars)"},
                        "directory": {"type": "string", "description": "Optional local directory where pangea.yaml will be created"},
                        "http_port": {"type": "integer", "minimum": 1024, "maximum": 65535, "description": "Container HTTP port (default: 8080)"},
                        "health_path": {"type": "string", "description": "HTTP readiness probe path (default: '/')"},
                        "persistent_data": {"type": "boolean", "description": "Enable persistent /data volume (default: false)"},
                        "storage_gib": {"type": "integer", "minimum": 1, "maximum": 256, "description": "Persistent /data size in GiB (requires persistent_data=true)"},
                        "storage_class": {
                            "type": "string",
                            "enum": ["longhorn", "longhorn-single", "local-path"],
                            "description": "Optional PVC storage class when persistent_data=true (default: longhorn; longhorn-single or local-path for bare-metal NVMe performance)",
                        },
                        "cpu_m": {"type": "integer", "description": "Explicit CPU limit in millicores (must be paired with memory_mib; shared plans default to 250m CPU / 512 MiB when omitted)"},
                        "memory_mib": {"type": "integer", "description": "Explicit memory limit in MiB (must be paired with cpu_m; shared plans default to 250m CPU / 512 MiB when omitted)"},
                        "scratch_mib": {"type": "integer", "minimum": 128, "maximum": 32768, "description": "Optional Web /tmp emptyDir sizeLimit in MiB (128-32768, default: 128)"},
                        "idle_sleep": {
                            "type": "boolean",
                            "description": "New HTTP apps automatically sleep after 1 hour of inactivity and wake automatically via the instant Starting Page on incoming requests (default: true). Set false only for always-on apps.",
                        },
                        "session_only": {
                            "type": "boolean",
                            "description": "Create a session-only project for ephemeral sandboxes without deploying a web HTTP pod (default: false).",
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_secrets",
                "description": "Create or update encrypted runtime environment secrets for an HTTP project (shared pangea-app-secrets, or process-scoped pangea-app-secrets-<process> when process is specified).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                        "secrets": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": "Map of SECRET_NAME to string secret value",
                        },
                        "process": {
                            "type": "string",
                            "description": "Optional target process ('web' or configured background worker process name) to isolate secrets from other processes",
                        },
                        "apply": {
                            "type": "boolean",
                            "description": "Immediately roll out updated secrets on an already-deployed running app without rebuilding",
                        },
                    },
                    "required": ["project_id", "secrets"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_delete_secrets",
                "description": "Delete one or more encrypted runtime secrets from an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "List of secret variable names to unset",
                        },
                        "process": {
                            "type": "string",
                            "description": "Optional target process ('web' or configured background worker process name) whose scoped secrets should be deleted",
                        },
                        "apply": {
                            "type": "boolean",
                            "description": "Immediately roll out secret removal on an already-deployed running app without rebuilding",
                        },
                    },
                    "required": ["project_id", "names"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_list_secret_sets",
                "description": "List workspace-scoped encrypted secret sets, key counts, revisions, and attached projects (never returns plaintext).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_get_secret_set",
                "description": "Inspect one workspace secret set (entry key names, sha256 prefixes, CI policies, and attached projects).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Secret set name (lowercase letters, digits, hyphens)"},
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_secret_set",
                "description": "Create or update a workspace-scoped encrypted secret set (entries, CI repository allowlist, PR preview flag) and optionally roll out to ready attached apps.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Secret set name (2-63 lowercase letters, digits, or hyphens)"},
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                        "secrets": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Map of SECRET_NAME to string value"},
                        "unset": {"type": "array", "items": {"type": "string"}, "description": "Secret variable names to remove"},
                        "replace": {"type": "boolean", "description": "Replace all existing entries in this set instead of merging"},
                        "description": {"type": "string", "description": "Optional single-line description"},
                        "allow_ci_repositories": {"type": "array", "items": {"type": "integer"}, "description": "GitHub numeric repository IDs permitted to inherit this set in CI"},
                        "allow_pr_previews": {"type": "boolean", "description": "Whether pull_request CI runs from allowed repositories may inherit this set"},
                        "apply": {"type": "boolean", "description": "Immediately roll out changes to ready attached projects"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_apply_secret_set",
                "description": "Roll out a workspace secret set's current encrypted values to all ready attached projects without rebuilding.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Secret set name"},
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_delete_secret_set",
                "description": "Delete a workspace secret set (pass force=true to detach from projects first).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Secret set name"},
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                        "force": {"type": "boolean", "description": "Detach from attached projects before deleting"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_project_secret_sets",
                "description": "Attach or replace the ordered list of workspace secret sets inherited by an HTTP project (and optionally apply immediately).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                        "secret_sets": {"type": "array", "items": {"type": "string"}, "description": "Ordered list of workspace secret set names (empty list detaches all)"},
                        "apply": {"type": "boolean", "description": "Immediately roll out updated secrets on a ready app"},
                    },
                    "required": ["project_id", "secret_sets"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_stop_project",
                "description": "Explicitly stop a running HTTP app or preview environment (subject to deploy lock).",
                "inputSchema": {
                    "type": "object",
                    "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_resume_project",
                "description": "Resume an explicitly stopped HTTP app or preview environment.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_deploy_directory",
                "description": "Package and deploy a local directory containing a linked pangea.yaml (runs offline pangea doctor preflight automatically unless skip_doctor=true).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "directory": {"type": "string", "description": "Local path containing pangea.yaml"},
                        "dockerfile": {"type": "string", "description": "Optional relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)"},
                        "rebuild": {"type": "boolean", "description": "Force fresh build"},
                        "skip_doctor": {"type": "boolean", "description": "Skip automatic offline pangea doctor preflight before uploading source (default: false)"},
                        "strict_doctor": {"type": "boolean", "description": "Abort deploy when offline pangea doctor reports warnings (default: false)"},
                    },
                    "required": ["directory"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_delete_project",
                "description": "Stop and permanently purge a stateless HTTP app or PR preview environment, or explicitly retry a stalled deletion with retry=true (owner deploy credential required; apps with persistent /data, Redis, or backups are refused).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Project ID (prj_...)"},
                        "stop_first": {"type": "boolean", "description": "Automatically stop a running project before purging (default: true)"},
                        "retry": {"type": "boolean", "description": "Explicitly retry a stalled deletion in attention/blocked state or purge an attention-state stateless project with no active operations (owner deploy credential required; default: false)"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for stop and deletion confirmation (default: 60)"},
                    },
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_rename_project",
                "description": "Rename an existing project without changing its ID, URLs, custom domains, or running containers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "new_name": {"type": "string", "description": "New project name (2-40 lowercase letters, digits, or hyphens starting with a letter)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or current name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["new_name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_project_repository",
                "description": "Set or clear the linked GitHub repository ID on an existing app project (workspace owner only).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "github_repository_id": {
                            "type": ["integer", "null"],
                            "minimum": 1,
                            "description": "Numeric GitHub repository ID (> 0) to link, or null to unlink",
                        },
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["github_repository_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_get_resources",
                "description": "Inspect current Web CPU, memory, and /tmp scratch allocations plus workspace capacity reservation and sync state for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_resources",
                "description": "Update Web CPU (50-32000m), memory (64-65536 MiB), /tmp scratch storage (128-32768 MiB), and/or Pod runtime_class ('gvisor' or trusted 'runc') in-place for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cpu_m": {"type": "integer", "minimum": 50, "maximum": 32000, "description": "Web CPU limit/request in millicores (50-32000)"},
                        "memory_mib": {"type": "integer", "minimum": 64, "maximum": 65536, "description": "Web memory limit/request in MiB (64-65536)"},
                        "scratch_mib": {"type": "integer", "minimum": 128, "maximum": 32768, "description": "Web /tmp emptyDir sizeLimit in MiB (128-32768)"},
                        "runtime_class": {"type": "string", "enum": ["gvisor", "runc"], "description": "Optional Pod runtime class ('gvisor' default, or 'runc' for trusted workspaces)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120, "description": "Seconds to wait for Kubernetes reconciliation (default: 30)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_autoscaling",
                "description": "Enable, update (1-64 replicas, 20-90% CPU), or disable horizontal autoscaling for a stateless rolling HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean", "description": "True to enable or update autoscaling (default), false to disable (on a running app, scale down to min=1, max=1 first)"},
                        "min_replicas": {"type": "integer", "minimum": 1, "maximum": 64, "description": "Minimum replicas (1-64; required when enabled=true)"},
                        "max_replicas": {"type": "integer", "minimum": 1, "maximum": 64, "description": "Maximum replicas (min_replicas..64; required when enabled=true)"},
                        "target_cpu_percent": {"type": "integer", "minimum": 20, "maximum": 90, "description": "Target CPU utilization percent (20-90, default: 60)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120, "description": "Seconds to wait for Kubernetes reconciliation (default: 30)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_enable_postgres",
                "description": "Enable or update isolated self-service Managed PostgreSQL 17 (Mini+, stateless rolling HTTP apps). Injects DATABASE_URL, PGHOST, PGUSER, PGPASSWORD, PGSSLMODE=require, and PANGEA_POSTGRES_CA_PEM.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cpu_m": {"type": "integer", "minimum": 250, "maximum": 8000, "description": "PostgreSQL CPU in millicores (250-8000, default: 500)"},
                        "memory_mib": {"type": "integer", "minimum": 256, "maximum": 16384, "description": "PostgreSQL memory in MiB (256-16384, default: 512)"},
                        "storage_gib": {"type": "integer", "minimum": 1, "maximum": 256, "description": "PostgreSQL Longhorn PVC size in GiB (1-256, default: 2)"},
                        "storage_class": {"type": "string", "enum": ["longhorn", "longhorn-single"], "description": "Storage class (default: longhorn replicated; longhorn-single for scratch/disposable)"},
                        "inject_database_url": {"type": "boolean", "description": "Inject reserved DATABASE_URL env var automatically (default: true)"},
                        "apply": {"type": "boolean", "description": "Immediately roll running workloads to inject credentials (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for cluster and credential readiness (default: 120)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_disable_postgres",
                "description": "Permanently destroy a project's Managed PostgreSQL cluster and volume (workspace owner-only; requires confirm_data_loss=true).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "confirm_data_loss": {"type": "boolean", "description": "Must be true to confirm permanent destruction of the Managed PostgreSQL database and volume"},
                        "apply": {"type": "boolean", "description": "Immediately roll running workloads after clearing credentials (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for cleanup (default: 120)"},
                    },
                    "required": ["confirm_data_loss"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_enable_redis",
                "description": "Enable or resize an isolated gVisor+TLS Managed Redis instance (Mini+ plans) for a stateless rolling HTTP project and automatically inject REDIS_URL/PANGEA_REDIS_CA_PEM.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cpu_m": {"type": "integer", "minimum": 250, "maximum": 4000, "description": "CPU limit in millicores (250-4000, default: 250)"},
                        "memory_mib": {"type": "integer", "minimum": 256, "maximum": 8192, "description": "Container memory in MiB (256-8192, default: 512)"},
                        "maxmemory_mib": {"type": "integer", "minimum": 64, "maximum": 4096, "description": "Redis maxmemory in MiB (64..memory_mib//2, default: memory_mib//2)"},
                        "storage_gib": {"type": "integer", "minimum": 1, "maximum": 256, "description": "Persistent AOF PVC size in GiB (1-256, default: 1)"},
                        "storage_class": {"type": "string", "enum": ["longhorn", "longhorn-single"], "description": "Storage class on initial creation (default: longhorn)"},
                        "maxmemory_policy": {"type": "string", "enum": ["noeviction", "allkeys-lru", "volatile-lru", "allkeys-lfu", "volatile-lfu"], "description": "Redis eviction policy (default: noeviction; use allkeys-lru for pure caches)"},
                        "inject_redis_url": {"type": "boolean", "description": "Inject reserved REDIS_URL (`rediss://...`, default: true). Pass false to keep manual REDIS_URL secret."},
                        "apply": {"type": "boolean", "description": "Immediately roll running workloads to inject credentials (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for Redis and credential readiness (default: 120)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_disable_redis",
                "description": "Permanently destroy a project's Managed Redis instance and AOF volume (workspace owner-only; requires confirm_data_loss=true).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "confirm_data_loss": {"type": "boolean", "description": "Must be true to confirm permanent destruction of the Managed Redis AOF data and volume"},
                        "apply": {"type": "boolean", "description": "Immediately roll running workloads after clearing credentials (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for cleanup (default: 120)"},
                    },
                    "required": ["confirm_data_loss"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_processes",
                "description": "Declare, update, scale, or clear background worker processes (up to 12 processes, up to 32 replicas each) for a stateless HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "processes": {
                            "type": "object",
                            "description": "Map of process name -> spec (args, resources, optional replicas 1-32, stop_order, rollout 'recreate'|'rolling', min_ready_seconds 0-120, scratch_mib 128-32768, termination_grace_seconds, environment, service_bindings). Pass {} to remove all background processes.",
                        },
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120, "description": "Seconds to wait for Kubernetes reconciliation (default: 30)"},
                    },
                    "required": ["processes"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_preview_up",
                "description": "Idempotently create or update a stateless PR preview environment from a local directory (inheriting HTTP settings, sleep pool, and GitHub repo link from clone_from or pangea.yaml).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pr": {"type": "integer", "minimum": 1, "description": "Pull request number"},
                        "directory": {"type": "string", "description": "Local application source directory"},
                        "name": {"type": "string", "description": "Optional explicit preview project name"},
                        "base_name": {"type": "string", "description": "Optional base name for {base}-pr-{pr}"},
                        "name_template": {"type": "string", "description": "Optional project name template (default: '{base}-pr-{pr}')"},
                        "clone_from": {"type": "string", "description": "Optional base project ID (prj_...) to inherit HTTP, sleep pool, and repo link from"},
                        "dockerfile": {"type": "string", "description": "Optional relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)"},
                        "http_port": {"type": "integer", "minimum": 1024, "maximum": 65535},
                        "health_path": {"type": "string"},
                        "rollout": {"type": "string", "enum": ["recreate", "rolling"]},
                        "cpu_m": {"type": "integer"},
                        "memory_mib": {"type": "integer"},
                        "scratch_mib": {"type": "integer", "minimum": 128, "maximum": 32768, "description": "Optional Web /tmp emptyDir sizeLimit override in MiB (128-32768)"},
                        "service_bindings": {"type": "array", "items": {"type": "string"}, "description": "Optional enrolled HTTP service binding names"},
                        "idle_pool": {"type": "string", "description": "Optional shared HTTP sleep pool name"},
                        "domains": {"type": "array", "items": {"type": "string"}, "description": "Optional delegated preview hostname templates (e.g. ['pr-{pr}.preview.example.com'])"},
                        "alias": {"type": "string", "description": "Optional <slug>.pangea.host alias template (default: <preview-name>)"},
                        "disable_alias": {"type": "boolean", "description": "Disable automatic <preview-name>.pangea.host alias assignment"},
                        "github_repository_id": {"type": "integer"},
                        "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional non-secret environment overrides (supports {base}, {pr})"},
                        "secrets": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional encrypted runtime secrets to sync before deploying"},
                        "secret_sets": {"type": "array", "items": {"type": "string"}, "description": "Optional workspace secret set names to attach (overrides pangea.yaml)"},
                        "rebuild": {"type": "boolean"},
                        "ttl_stopped_seconds": {"type": "integer", "minimum": 60, "maximum": 31536000},
                        "allow_lab": {"type": "boolean", "description": "Acknowledge disposable-lab capability when targeting a lab workspace"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for deploy completion (default: 60)"},
                    },
                    "required": ["pr", "directory"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_preview_down",
                "description": "Idempotently stop and permanently purge (or stop-only) a PR preview environment.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pr": {"type": "integer", "minimum": 1, "description": "Pull request number"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "name": {"type": "string", "description": "Optional explicit preview project name"},
                        "base_name": {"type": "string", "description": "Optional base name for {base}-pr-{pr}"},
                        "name_template": {"type": "string", "description": "Optional project name template (default: '{base}-pr-{pr}')"},
                        "clone_from": {"type": "string", "description": "Optional base project ID (prj_...) used to derive {base}"},
                        "stop_only": {"type": "boolean", "description": "Stop without permanently purging"},
                        "retry": {"type": "boolean", "description": "Explicitly retry a stalled deletion in attention/blocked state or purge an attention-state preview (owner deploy credential required; default: false)"},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Seconds to wait for stop/deletion confirmation (default: 60)"},
                    },
                    "required": ["pr"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_register_ci",
                "description": (
                    "Register Pod-native GitHub Actions CI for a repository using local `gh auth token` (or a private 0600 token file) without exposing GitHub tokens in chat/MCP logs. "
                    "Pass link_app_project or directory to also bind the HTTP app's github_repository_id in one step so Web, Managed DB/Redis, and CI group in Your apps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "GitHub repository <owner>/<name>"},
                        "runtime": {
                            "type": "string",
                            "default": "node-22",
                            "description": "Pod-native runtime preset (node-22, node-24, python-3.12, python-3.13, php-8.4, go-1.24, rust-1, jdk-21, android-sdk, android-flutter)",
                        },
                        "services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional ephemeral service sidecars (postgres-17, mysql-8, redis-7, meilisearch-1)",
                        },
                        "name": {"type": "string", "description": "Optional CI enrollment name slug (defaults to sanitized repo name)"},
                        "branch": {"type": "string", "description": "Optional target branch (defaults to repo default branch)"},
                        "workflows": {"type": "string", "enum": ["same-repo", "*"], "default": "same-repo", "description": "Allowed workflow policy on non-privileged CI"},
                        "job_name": {"type": "string", "default": "test", "description": "CI job profile key (default: test)"},
                        "cpu_m": {"type": "integer", "minimum": 100, "maximum": 32000, "default": 4000},
                        "memory_mib": {"type": "integer", "minimum": 128, "maximum": 65536, "default": 4096},
                        "scratch_mib": {"type": "integer", "minimum": 256, "maximum": 65536, "default": 8192},
                        "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 14400, "default": 1800},
                        "link_app_project": {"type": "string", "description": "Optional HTTP app project ID (prj_...) or name to auto-bind github_repository_id for Your apps grouping"},
                        "directory": {"type": "string", "description": "Optional local project directory containing pangea.yaml to auto-bind github_repository_id"},
                        "use_gh_auth": {"type": "boolean", "default": True, "description": "Read transient GitHub admin token locally via `gh auth token` (default: true)"},
                        "github_token_file": {"type": "string", "description": "Optional path to a chmod-600 file containing a temporary GitHub admin token (set use_gh_auth=false when passing this)"},
                    },
                    "required": ["repo"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_update_ci_registration",
                "description": "Update an existing self-service CI registration in place (runtime, services, branch, workflows, job resources, or name) without unregistering.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Existing CI project ID (prj_...)"},
                        "repo": {"type": "string", "description": "Optional GitHub repository <owner>/<name> (defaults to existing registration)"},
                        "name": {"type": "string", "description": "Optional CI enrollment name slug (defaults to existing registration)"},
                        "runtime": {"type": "string", "default": "node-22", "description": "Updated Pod-native runtime preset"},
                        "services": {"type": "array", "items": {"type": "string"}, "description": "Updated ephemeral service sidecars"},
                        "branch": {"type": "string", "description": "Optional target branch"},
                        "workflows": {"type": "string", "enum": ["same-repo", "*"], "default": "same-repo"},
                        "job_name": {"type": "string", "default": "test"},
                        "cpu_m": {"type": "integer", "minimum": 100, "maximum": 32000, "default": 4000},
                        "memory_mib": {"type": "integer", "minimum": 128, "maximum": 65536, "default": 4096},
                        "scratch_mib": {"type": "integer", "minimum": 256, "maximum": 65536, "default": 8192},
                        "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 14400, "default": 1800},
                        "use_gh_auth": {"type": "boolean", "default": True},
                        "github_token_file": {"type": "string"},
                    },
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_unregister_ci",
                "description": "Unregister and delete a self-service CI project so its repository or name can be cleanly re-registered.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"project_id": {"type": "string", "description": "Existing CI project ID (prj_...)"}},
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_ci_workflows",
                "description": "Read or update allowed GitHub Actions workflow policy for a CI project (same-repo '*' for non-privileged Pod-native CI, or 1..8 SHA-256 hashes / local workflow YAML files).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "CI Project ID (prj_...)"},
                        "allow_same_repo": {"type": "boolean", "description": "Allow any same-repo .github/workflows/*.yml on non-privileged Pod-native CI"},
                        "sha256": {"type": "array", "items": {"type": "string"}, "description": "Explicit allowed workflow SHA-256 hex digests (1..8)"},
                        "from_files": {"type": "array", "items": {"type": "string"}, "description": "Local .github/workflows/*.yml paths to hash automatically"},
                        "workflow": {"type": "string", "description": "Optional target workflow path (.github/workflows/<name>.yml)"},
                        "workflows": {"description": "Direct workflow policy ('*' or mapping of .github/workflows/*.yml to hashes)"},
                        "job_profile": {"type": "string", "description": "Optional target CI job profile when multiple profiles exist"},
                    },
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_update_ci_workflows",
                "description": "Update allowed GitHub Actions workflow policy for a CI project (same-repo '*' for non-privileged Pod-native CI, or 1..8 SHA-256 hashes / local workflow YAML files).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "CI Project ID (prj_...)"},
                        "allow_same_repo": {"type": "boolean", "description": "Allow any same-repo .github/workflows/*.yml on non-privileged Pod-native CI"},
                        "sha256": {"type": "array", "items": {"type": "string"}, "description": "Explicit allowed workflow SHA-256 hex digests (1..8)"},
                        "from_files": {"type": "array", "items": {"type": "string"}, "description": "Local .github/workflows/*.yml paths to hash automatically"},
                        "workflow": {"type": "string", "description": "Optional target workflow path (.github/workflows/<name>.yml)"},
                        "workflows": {"description": "Direct workflow policy ('*' or mapping of .github/workflows/*.yml to hashes)"},
                        "job_profile": {"type": "string", "description": "Optional target CI job profile when multiple profiles exist"},
                    },
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_idle_sleep",
                "description": "Enable idle-sleep or disable idle-sleep (graduate an existing project in-place to always-on hosting on Mini+ so autoscaling, background processes, and custom resources can be used).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean", "description": "Pass false to graduate to always-on hosting, or true to enable idle-sleep."},
                        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 300, "description": "Optional seconds to wait for transition completion (default: 60)."},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["enabled"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_set_alias",
                "description": "Assign or update a custom <slug>.pangea.host public subdomain alias for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string", "description": "Lowercase subdomain slug (3-40 chars, e.g. 'my-app' for https://my-app.pangea.host)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["slug"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_delete_alias",
                "description": "Remove the custom <slug>.pangea.host public subdomain alias from an HTTP project (retaining its canonical URL).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_domain_add",
                "description": "Register a custom domain (up to 5 per HTTP project) and generate the _pangea-challenge.<hostname> TXT ownership record and CNAME target.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "hostname": {"type": "string", "description": "Lowercase domain name (e.g. 'app.yourdomain.com', not *.pangea.host)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["hostname"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_domain_verify",
                "description": "Verify DNS TXT (_pangea-challenge.<hostname>) and edge routing records to activate HTTPS delivery on a registered custom domain.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "hostname": {"type": "string", "description": "Lowercase domain name previously added to the project"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["hostname"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_domain_remove",
                "description": "Detach and remove a custom domain from an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "hostname": {"type": "string", "description": "Lowercase domain name to remove"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["hostname"],
                    "additionalProperties": False,
                },
            },
        ])
    if "deploy" in scopes or "backup" in scopes:
        tools.append({
            "name": "pangea_export_data",
            "description": "Capture a consistent quiescent .tar.gz snapshot of persistent /data, download it locally with 0600 permissions, and verify its SHA-256 checksum.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project ID (prj_...) or project name (omit when directory has pangea.yaml)"},
                    "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    "output_path": {"type": "string", "description": "Optional local destination filename/path for the .tar.gz archive"},
                },
                "additionalProperties": False,
            },
        })
    if "backup" in scopes:
        tools.append({
            "name": "pangea_backup_project",
            "description": "Trigger an encrypted /data backup for a persistent HTTP project.",
            "inputSchema": {
                "type": "object",
                "properties": {"project_id": {"type": "string", "description": "Project ID (prj_...)"}},
                "required": ["project_id"],
                "additionalProperties": False,
            },
        })
    if "read" in scopes or "sessions" in scopes:
        tools.extend([
            {
                "name": "pangea_get_session_pool",
                "description": "Inspect the ephemeral session pool configuration and warm-pool readiness for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_list_sessions",
                "description": "List active (or all) ephemeral agent sessions for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_inactive": {"type": "boolean", "description": "Include expired/terminated/failed sessions (default: false)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
        ])
    if "deploy" in scopes or "sessions" in scopes:
        tools.extend([
            {
                "name": "pangea_create_session",
                "description": "Start an ephemeral isolated Sandbox session (warm-pool claim when no env/files/resources overrides; cold start when injecting per-session env or files) and return its access URL + Scoped-Token v2 headers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional per-session env vars (triggers cold start)"},
                        "files": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional relative path -> UTF-8 text map mounted read-only at /run/pangea-session/files (triggers cold start)"},
                        "idle_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "max_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "cpu_m": {"type": "integer", "minimum": 50, "maximum": 8000},
                        "memory_mib": {"type": "integer", "minimum": 64, "maximum": 16384},
                        "wait": {"type": "boolean", "description": "Wait until sandbox becomes ready (default: true)"},
                        "idempotency_key": {"type": "string", "description": "Optional idempotency key"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_delete_session",
                "description": "Terminate an active ephemeral session and delete its Sandbox and Secret.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID (ses_...)"},
                        "wait": {"type": "boolean", "description": "Wait for cleanup confirmation (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_pause_session",
                "description": "Snapshot selected /tmp paths of a builtin-exec ephemeral session to S3 and release its Pod without consuming runtime capacity.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID (ses_...)"},
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 16,
                            "description": "Optional POSIX paths under /tmp to snapshot (default: ['/tmp'])",
                        },
                        "ttl_days": {"type": "integer", "minimum": 1, "maximum": 30, "description": "Snapshot retention TTL in days (default: 14)"},
                        "wait": {"type": "boolean", "description": "Wait until snapshot completes and pod terminates (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_resume_session",
                "description": "Restore a paused ephemeral session into a fresh Sandbox Pod and unpack its S3 snapshot.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "description": "Session ID (ses_...)"},
                        "idle_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "max_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "wait": {"type": "boolean", "description": "Wait until sandbox is ready and unpacked (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
            },
        ])
    if "deploy" in scopes:
        tools.extend([
            {
                "name": "pangea_set_session_pool",
                "description": "Enable, configure, or disable a project's ephemeral SandboxWarmPool and per-session defaults.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "warm_replicas": {"type": "integer", "minimum": 0, "maximum": 16},
                        "max_concurrent": {"type": "integer", "minimum": 1, "maximum": 32},
                        "cpu_m": {"type": "integer", "minimum": 50, "maximum": 8000},
                        "memory_mib": {"type": "integer", "minimum": 64, "maximum": 16384},
                        "scratch_mib": {"type": "integer", "minimum": 128, "maximum": 32768},
                        "default_idle_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "max_ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 86400},
                        "inherit_secrets": {"type": "boolean"},
                        "allowed_secret_keys": {"type": "array", "items": {"type": "string"}},
                        "exec_mode": {"type": "string", "enum": ["http", "builtin"]},
                        "egress_proxies": {"type": "object", "additionalProperties": {"type": "object"}},
                        "wait": {"type": "boolean", "description": "Wait for Kubernetes template/warm-pool sync (default: true)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_create_session_token",
                "description": "Issue a project-scoped session launcher token (pga_ses_...) with least privilege for client apps.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "minLength": 1, "maxLength": 80},
                        "ttl_days": {"type": "integer", "minimum": 1, "maximum": 90},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or project name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "required": ["label"],
                    "additionalProperties": False,
                },
            },
        ])
    if "read" in scopes:
        tools.extend([
            {
                "name": "pangea_access_get",
                "description": "Read a project's effective access protection policy.",
                "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "directory": {"type": "string"}}, "additionalProperties": False},
            },
            {
                "name": "pangea_waf_get",
                "description": "Read a project's effective edge WAF policy.",
                "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "directory": {"type": "string"}}, "additionalProperties": False},
            },
            {
                "name": "pangea_get_analytics",
                "description": "Read cookieless web analytics configuration, share URL, and script embed snippet for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_get_analytics_stats",
                "description": "Fetch aggregated cookieless web analytics stats (pageviews, visitors, top pages, referrers, countries, devices, browsers) for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "range": {"type": "string", "enum": ["24h", "7d", "30d"], "description": "Time window (default: 7d)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_get_app_login",
                "description": "Read self-service Pangea Sign-In (OIDC app login) status, client_id, callback URI, and enabled providers for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
        ])
    if "deploy" in scopes:
        _list_str = {"type": "array", "items": {"type": "string"}}
        _pol_props = {
            "mode": {"type": "string", "enum": ["public", "protected"]},
            "allow_workspace_members": {"type": "boolean"},
            "allowed_emails": _list_str,
            "allowed_domains": _list_str,
            "allow_any_pangea_user": {"type": "boolean"},
            "bypass_paths": _list_str,
        }
        tools.extend([
            {
                "name": "pangea_access_set",
                "description": "Configure edge access protection for a project.",
                "inputSchema": {"type": "object", "properties": {**_pol_props, "inherit_preview_default": {"type": "boolean"}, "project": {"type": "string"}, "directory": {"type": "string"}}, "required": ["mode"], "additionalProperties": False},
            },
            {
                "name": "pangea_access_token_create",
                "description": "Create an access token (pga_acc_...) for a project or repo preview default.",
                "inputSchema": {"type": "object", "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 80}, "expires_in_seconds": {"type": "integer", "minimum": 60, "maximum": 31536000}, "project": {"type": "string"}, "directory": {"type": "string"}, "github_repository_id": {"type": "integer"}, "workspace": {"type": "string"}}, "required": ["label"], "additionalProperties": False},
            },
            {
                "name": "pangea_access_token_revoke",
                "description": "Revoke an access protection token (acc_...).",
                "inputSchema": {"type": "object", "properties": {"token_id": {"type": "string"}, "project": {"type": "string"}, "directory": {"type": "string"}, "github_repository_id": {"type": "integer"}, "workspace": {"type": "string"}}, "required": ["token_id"], "additionalProperties": False},
            },
            {
                "name": "pangea_access_default_set",
                "description": "Set repository preview default edge access protection policy.",
                "inputSchema": {"type": "object", "properties": {"github_repository_id": {"type": "integer"}, "workspace": {"type": "string"}, **_pol_props}, "required": ["github_repository_id"], "additionalProperties": False},
            },
            {
                "name": "pangea_waf_set",
                "description": "Configure edge WAF policy presets (mode, sensitivity, protected_paths, bypass_paths) for a project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["protect", "monitor", "off"]},
                        "sensitivity": {"type": "string", "enum": ["baseline", "standard", "strict"]},
                        "protected_paths": _list_str,
                        "bypass_paths": _list_str,
                        "project": {"type": "string"},
                        "directory": {"type": "string"},
                    },
                    "required": ["mode"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_waf_reset",
                "description": "Reset a project's edge WAF policy to platform defaults (protect / baseline).",
                "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "directory": {"type": "string"}}, "additionalProperties": False},
            },
            {
                "name": "pangea_enable_analytics",
                "description": "Enable cookieless web analytics (Umami) for an HTTP project and return its embed script snippet and share URL.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "domain": {"type": "string", "description": "Optional primary hostname override"},
                        "rotate_share": {"type": "boolean", "description": "Rotate the public read-only Umami share link ID"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_disable_analytics",
                "description": "Disable cookieless web analytics (Umami) for an HTTP project and delete its Umami site binding.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_enable_app_login",
                "description": "Enable self-service Pangea Sign-In (OIDC app login) for a published HTTP project using its verified published origin.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "providers": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["google", "github"]},
                            "minItems": 1,
                            "maxItems": 2,
                            "description": "Optional sign-in providers (['google'] or ['google', 'github'])",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_sync_app_login",
                "description": "Sync self-service Pangea Sign-In callback URL and providers to the project's current verified published origin.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "providers": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["google", "github"]},
                            "minItems": 1,
                            "maxItems": 2,
                            "description": "Optional sign-in providers (['google'] or ['google', 'github'])",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_disable_app_login",
                "description": "Disable self-service Pangea Sign-In for an HTTP project.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_ci_oidc_set",
                "description": "Self-service enroll or update a GitHub repository for Keyless GitHub Actions OIDC (PANGEA_OIDC=1) without manual secrets. Reads local GitHub admin proof via `gh auth token` when `use_gh_auth` is true without exposing it in chat.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "GitHub repository <owner>/<name> (inferred from directory origin git remote when omitted)"},
                        "repository_id": {"type": "integer", "description": "Numeric GitHub repository ID (auto-resolved from GitHub when use_gh_auth or github_token_file is provided)"},
                        "directory": {"type": "string", "description": "Optional local git repository directory to infer owner/name"},
                        "workspace": {"type": "string", "description": "Optional target workspace ID (ws_...)"},
                        "project_id": {"type": "string", "description": "Optional HTTP project ID (prj_...) or name to link to this repository"},
                        "allowed_branches": {"type": "array", "items": {"type": "string"}, "description": "Allowed push/workflow_dispatch branch names (e.g. ['main'])"},
                        "allow_pr": {"type": "boolean", "description": "Allow pull_request OIDC token exchange (default: true)"},
                        "enabled": {"type": "boolean", "description": "Whether OIDC token exchange is enabled (default: true)"},
                        "use_gh_auth": {"type": "boolean", "description": "Use local `gh auth token` as GitHub admin proof (default: true on initial enrollment)"},
                        "github_token_file": {"type": "string", "description": "Optional chmod-0600 file containing a GitHub admin token"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_ci_oidc_delete",
                "description": "Delete a Keyless GitHub Actions OIDC enrollment for a repository.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repository_id": {"type": "integer", "description": "Numeric GitHub repository ID"},
                    },
                    "required": ["repository_id"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_publish_image",
                "description": "Normalize (if needed) and stream a local OCI/docker-save archive (.tar) or local Docker image tag (from_docker) to the project's Pangea registry via POST /v1/projects/{pid}/images.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "archive_path": {"type": "string", "description": "Local path to an OCI or docker-save archive (.tar); automatically normalized for Pangea"},
                        "from_docker": {"type": "string", "description": "Local Docker image tag/reference to export via docker save and publish directly"},
                        "platform": {"type": "string", "enum": ["linux/amd64", "linux/arm64"], "description": "Target platform when selecting from a multi-arch archive (default: linux/amd64)"},
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "request_key": {"type": "string", "description": "Optional 16–100 char idempotency key"},
                        "resume": {"type": "boolean", "description": "Derive deterministic idempotency key from archive digests"},
                        "wait_seconds": {"type": "integer", "description": "Seconds to poll receipt completion (default: 300)"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pangea_deploy_image",
                "description": "Deploy a published Pangea registry image digest (<registry>/pangea/<ws>/<pid>@sha256:<hex>) directly to an HTTP project without uploading source.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image": {"type": "string", "description": "Published Pangea image digest reference"},
                        "project_id": {"type": "string", "description": "Optional project ID (prj_...)"},
                        "project": {"type": "string", "description": "Optional project ID (prj_...) or name"},
                        "directory": {"type": "string", "description": "Optional local directory containing pangea.yaml"},
                        "wait_seconds": {"type": "integer", "description": "Optional seconds to wait for rollout (0..1800, default: 0)"},
                        "request_key": {"type": "string", "description": "Optional 16–100 char idempotency key"},
                    },
                    "required": ["image"],
                    "additionalProperties": False,
                },
            },
        ])
    from .mcp_metadata import enrich_tool_definitions
    return enrich_tool_definitions(tools)


def _create_project_tool(client, args: dict) -> dict:
    import yaml
    from .cli import http_config, http_matches_request

    proj_name = args.get("name")
    if not isinstance(proj_name, str) or not PROJECT_NAME_RE.fullmatch(proj_name):
        raise ValueError("Invalid project name; expected 2-40 lowercase letters, digits, or hyphens starting with a letter")

    cpu_m = args.get("cpu_m")
    memory_mib = args.get("memory_mib")
    if (cpu_m is None) != (memory_mib is None):
        raise ValueError("Provide both cpu_m and memory_mib for an explicit resource allocation")
    if cpu_m is not None and (type(cpu_m) is not int or type(memory_mib) is not int):
        raise ValueError("cpu_m and memory_mib must be integers")

    http_port = args.get("http_port", 8080)
    if type(http_port) is not int or not (1024 <= http_port <= 65535):
        raise ValueError("http_port must be an integer between 1024 and 65535")
    health_path = args.get("health_path", "/")
    if not isinstance(health_path, str):
        raise ValueError("health_path must be a string starting with '/'")
    persistent_data = args.get("persistent_data", False)
    if type(persistent_data) is not bool:
        raise ValueError("persistent_data must be a boolean")
    storage_gib = args.get("storage_gib")
    if storage_gib is not None and (type(storage_gib) is not int or not (1 <= storage_gib <= 256) or not persistent_data):
        raise ValueError("storage_gib must be an integer 1..256 and requires persistent_data=true")
    storage_class = args.get("storage_class")
    if storage_class is not None and (
        not isinstance(storage_class, str)
        or storage_class not in ("longhorn", "longhorn-single", "local-path")
        or not persistent_data
    ):
        raise ValueError("storage_class must be longhorn, longhorn-single, or local-path and requires persistent_data=true")
    idle_sleep = args.get("idle_sleep")
    if idle_sleep is not None and type(idle_sleep) is not bool:
        raise ValueError("idle_sleep must be a boolean when provided")
    session_only = args.get("session_only")
    if session_only is not None and type(session_only) is not bool:
        raise ValueError("session_only must be a boolean when provided")
    if session_only is True and idle_sleep is True:
        raise ValueError("session_only projects cannot enable idle_sleep")
    scratch_mib = args.get("scratch_mib")
    if scratch_mib is not None and (type(scratch_mib) is not int or not (128 <= scratch_mib <= 32768)):
        raise ValueError("scratch_mib must be an integer between 128 and 32768")

    http_cfg = http_config({
        "port": http_port,
        "health_path": health_path,
        "persistent_data": persistent_data,
        **({"storage_gib": storage_gib} if storage_gib is not None else {}),
        **({"storage_class": storage_class} if storage_class is not None else {}),
        **({"resources": {"cpu_m": cpu_m, "memory_mib": memory_mib}} if cpu_m is not None else {}),
        **({"scratch_mib": scratch_mib} if scratch_mib is not None else {}),
        **({"session_only": True} if session_only is True else {}),
    })

    target_yaml: Path | None = None
    raw_dir = args.get("directory")
    if raw_dir is not None:
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError("directory must be a non-empty path string when provided")
        dir_candidate = Path(raw_dir).expanduser()
        if not dir_candidate.exists() or dir_candidate.is_symlink() or not dir_candidate.is_dir():
            raise ValueError("directory must exist and be a real non-symlink directory")
        resolved_dir = dir_candidate.resolve()
        target_yaml = resolved_dir / "pangea.yaml"
        if target_yaml.exists() or target_yaml.is_symlink():
            raise ValueError("pangea.yaml already exists in directory; use pangea_deploy_directory or choose another directory")

    me = _require_deploy_scope(client)
    listing = client.call("/v1/projects").get("projects")
    if not isinstance(listing, list) or any(not isinstance(p, dict) for p in listing):
        raise ValueError("Project listing is unconfirmed")
    matches = [p for p in listing if p.get("name") == proj_name and p.get("workspace") == me.get("workspace")]
    if matches:
        if (
            len(matches) != 1
            or matches[0].get("template") != HTTP
            or not http_matches_request(matches[0].get("http"), http_cfg)
        ):
            raise ValueError("Existing project name has conflicting ownership or immutable settings")
        project = client.call("/v1/projects/" + matches[0]["id"])
    else:
        require_http_capability(me, False, action="create")
        if storage_gib is not None and storage_gib > 1:
            maximum = me.get("capabilities", {}).get("dockerfile_http", {}).get("persistent_gib_max", 1)
            if type(maximum) is not int or not (storage_gib <= maximum <= 256):
                raise ValueError("This endpoint has not confirmed the requested persistent capacity")
        body = {
            "name": proj_name,
            "template": HTTP,
            "profile": "internal-small",
            "http": http_cfg,
            **({"idle_sleep": idle_sleep} if idle_sleep is not None else {}),
        }
        project = client.call("/v1/projects", "POST", body)
        if project.get("workspace") != me.get("workspace") or project.get("template") != HTTP:
            raise ValueError("Created project differs from authenticated workspace/template")
        if not http_matches_request(project.get("http"), http_cfg):
            raise ValueError("Created HTTP configuration differs from the request")

    written_path: str | None = None
    if target_yaml is not None:
        yaml_payload = {
            "version": 1,
            "endpoint": client.endpoint,
            "workspace": me["workspace"],
            "project": project["id"],
            "template": HTTP,
            "profile": "internal-small",
            "http": http_config(project.get("http")),
        }
        with target_yaml.open("x", encoding="utf-8") as f:
            yaml.safe_dump(yaml_payload, f, sort_keys=False)
        written_path = str(target_yaml.resolve())

    pid = project["id"]
    next_steps = []
    if written_path:
        next_steps.append(f"Run `pangea_check_directory` on `{Path(written_path).parent}` to verify Dockerfile and packaging.")
    next_steps.append(f"If your app needs API keys or secrets, configure them with `pangea_set_secrets` for `{pid}`.")
    next_steps.append(f"If your app uses Pangea's Shared AI (LLM / Speech), call `pangea_enable_ai` for `{pid}` to inject PANGEA_LLM_* and PANGEA_SPEECH_* env vars.")
    if written_path:
        next_steps.append(f"Deploy the application with `pangea_deploy_directory` on `{Path(written_path).parent}`.")
    else:
        next_steps.append(f"Link a directory with `pangea link --project {pid}` and deploy with `pangea_deploy_directory`.")

    return {
        "project": project,
        "pangea_yaml_written": written_path,
        "next_steps": next_steps,
    }


def dispatch_tool(client, name, arguments):
    args = arguments if isinstance(arguments, dict) else {}
    if name == "pangea_guide":
        return agent_guide.get_guide(args.get("topic", "overview"))
    if name == "pangea_whoami":
        return client.call("/v1/me")
    if name == "pangea_list_projects":
        return client.call("/v1/projects")
    if name == "pangea_get_project":
        pid = _require_project_id(args)
        view = client.call(f"/v1/projects/{pid}/view")
        meta = client.call(f"/v1/projects/{pid}")
        out = {"project": meta, "view": view}
        if meta.get("state") in ("deleting", "attention"):
            try:
                out["deletion"] = client.call(f"/v1/projects/{pid}/deletion")
            except ValueError:
                pass
        return out
    if name == "pangea_get_logs":
        from .log_demand import LOG_MAX_LINES, parse_since

        pid = _require_project_id(args)
        comp = args.get("component") or "web"
        if not isinstance(comp, str) or not COMPONENT_RE.fullmatch(comp):
            raise ValueError("Invalid component name")
        params: dict[str, str] = {"component": comp}
        tail = args.get("tail")
        if tail is not None:
            if isinstance(tail, bool) or not isinstance(tail, int) or tail < 1 or tail > LOG_MAX_LINES:
                raise ValueError(f"tail must be an integer between 1 and {LOG_MAX_LINES}")
            params["tail"] = str(tail)
        since = args.get("since")
        if since is not None:
            if not isinstance(since, str):
                raise ValueError("since must be a duration string (e.g. 15m, 2h) or RFC3339 timestamp")
            parse_since(since)
            params["since"] = since
        previous = args.get("previous")
        if previous is not None:
            if not isinstance(previous, bool):
                raise ValueError("previous must be a boolean")
            if previous:
                params["previous"] = "true"
        path = f"/v1/projects/{pid}/logs?" + urllib.parse.urlencode(params)
        for attempt in range(3):
            try:
                return client.call(path)
            except RuntimeError as exc:
                if "OBSERVATION_UNAVAILABLE" in str(exc) and attempt < 2:
                    _sleep(2.5)
                    continue
                raise
    if name == "pangea_list_operations":
        pid = _require_project_id(args)
        return client.call(f"/v1/projects/{pid}/operations")
    if name == "pangea_get_operation":
        oid = args.get("operation_id")
        if not isinstance(oid, str) or not OPERATION_ID_RE.fullmatch(oid):
            raise ValueError("Invalid operation_id; expected op_<32hex>")
        op = client.call(f"/v1/operations/{oid}")
        out = {"operation": op}
        if args.get("include_events"):
            out["events"] = client.call(f"/v1/operations/{oid}/events")
        stage = args.get("log_stage")
        if stage in ("build", "migration", "health"):
            out["logs"] = client.call(f"/v1/operations/{oid}/logs?stage={stage}&offset=0")
        return out
    if name == "pangea_list_secrets":
        pid = _require_project_id(args)
        proc = args.get("process")
        if proc is not None and (not isinstance(proc, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", proc) or proc in ("redis", "db", "access", "builder")):
            raise ValueError(f"Invalid process name: {proc}")
        q = ("?" + urllib.parse.urlencode({"process": proc})) if proc is not None else ""
        return client.call(f"/v1/projects/{pid}/secrets{q}")
    if name == "pangea_get_ai":
        pid = _require_project_id(args)
        return client.call(f"/v1/projects/{pid}/ai")
    if name == "pangea_enable_ai":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        apply = args.get("apply") is not False
        rotate = args.get("rotate") is True
        query = "?apply=true" if apply else "?apply=false"
        key = uuid.uuid4().hex if apply else None
        return client.call(f"/v1/projects/{pid}/ai{query}", "PUT", {"rotate": rotate, "apply": apply}, key)
    if name == "pangea_disable_ai":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        apply = args.get("apply") is not False
        query = "?apply=true" if apply else "?apply=false"
        key = uuid.uuid4().hex if apply else None
        return client.call(f"/v1/projects/{pid}/ai{query}", "DELETE", None, key)
    if name == "pangea_check_directory":
        from .doctor import check_directory
        raw_dir = args.get("directory")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError("directory is required")
        raw_df = args.get("dockerfile")
        if raw_df is not None and (not isinstance(raw_df, str) or not raw_df.strip()):
            raise ValueError("dockerfile must be a non-empty relative path string when provided")
        return check_directory(Path(raw_dir), dockerfile=raw_df)
    if name == "pangea_get_alias":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/alias")
    if name == "pangea_list_domains":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/domains")
    if name == "pangea_usage":
        period = args.get("period")
        if period is not None:
            if not isinstance(period, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period):
                raise ValueError("Invalid period; expected YYYY-MM")
            return client.call(f"/v1/usage?period={period}")
        return client.call("/v1/usage")
    if name == "pangea_set_alias":
        from .cli import validate_alias_slug
        _require_deploy_scope(client)
        slug = validate_alias_slug(args.get("slug"))
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/alias?wait=true", "PUT", {"slug": slug}, uuid.uuid4().hex)
    if name == "pangea_delete_alias":
        _require_deploy_scope(client)
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/alias?wait=true", "DELETE", None, uuid.uuid4().hex)
    if name == "pangea_domain_add":
        from .cli import validate_custom_domain
        _require_deploy_scope(client)
        host = validate_custom_domain(args.get("hostname"))
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/domains", "POST", {"hostname": host}, uuid.uuid4().hex)
    if name == "pangea_domain_verify":
        from .cli import validate_custom_domain
        _require_deploy_scope(client)
        host = validate_custom_domain(args.get("hostname"))
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/domains/{host}/verify?wait=true", "POST", None, uuid.uuid4().hex)
    if name == "pangea_domain_remove":
        from .cli import validate_custom_domain
        _require_deploy_scope(client)
        host = validate_custom_domain(args.get("hostname"))
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/domains/{host}?wait=true", "DELETE", None, uuid.uuid4().hex)
    if name == "pangea_export_data":
        from .cli import run_export_download, validate_local_output_path
        _require_export_scope(client)
        proj = args.get("project")
        raw_dir = args.get("directory")
        raw_out = args.get("output_path")
        if proj is not None and (not isinstance(proj, str) or not proj.strip()):
            raise ValueError("project must be a non-empty string when provided")
        if raw_dir is not None and (not isinstance(raw_dir, str) or not raw_dir.strip()):
            raise ValueError("directory must be a non-empty path string when provided")
        out_path = None
        if raw_out is not None:
            if not isinstance(raw_out, str) or not raw_out.strip():
                raise ValueError("output_path must be a non-empty path string when provided")
            out_path = validate_local_output_path(raw_out)
        res = run_export_download(
            client,
            project_arg=proj.strip() if isinstance(proj, str) else None,
            directory=Path(raw_dir) if isinstance(raw_dir, str) else None,
            output_path=out_path,
            sleep_fn=_sleep,
        )
        return {
            "project": res["project"],
            "export_id": res["export_id"],
            "output_path": res["output_path"],
            "bytes": res["bytes"],
            "sha256": res["sha256"],
        }
    if name == "pangea_create_project":
        return _create_project_tool(client, args)
    if name == "pangea_set_secrets":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        secrets_map = args.get("secrets")
        if (
            not isinstance(secrets_map, dict)
            or not secrets_map
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in secrets_map.items())
        ):
            raise ValueError("secrets must be a non-empty {KEY: VALUE} string map")
        for k in secrets_map:
            if not SECRET_NAME_RE.fullmatch(k):
                raise ValueError(f"Invalid secret name: {k}")
        proc = args.get("process")
        if proc is not None and (not isinstance(proc, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", proc) or proc in ("redis", "db", "access", "builder")):
            raise ValueError(f"Invalid process name: {proc}")
        apply = args.get("apply") is True
        query = "?apply=true" if apply else ""
        key = uuid.uuid4().hex if apply else None
        body = {"secrets": secrets_map}
        if proc is not None:
            body["process"] = proc
        return client.call(f"/v1/projects/{pid}/secrets{query}", "PUT", body, key)
    if name == "pangea_delete_secrets":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        names = args.get("names")
        if not isinstance(names, list) or not names or any(not isinstance(k, str) for k in names):
            raise ValueError("names must be a non-empty list of secret variable names")
        for k in names:
            if not SECRET_NAME_RE.fullmatch(k):
                raise ValueError(f"Invalid secret name: {k}")
        proc = args.get("process")
        if proc is not None and (not isinstance(proc, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", proc) or proc in ("redis", "db", "access", "builder")):
            raise ValueError(f"Invalid process name: {proc}")
        apply = args.get("apply") is True
        params = {}
        if apply:
            params["apply"] = "true"
        if len(names) == 1 and proc is not None:
            params["process"] = proc
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        key = uuid.uuid4().hex if apply else None
        if len(names) == 1:
            return client.call(f"/v1/projects/{pid}/secrets/{names[0]}{query}", "DELETE", None, key)
        body = {"unset": names}
        if proc is not None:
            body["process"] = proc
        return client.call(f"/v1/projects/{pid}/secrets{query}", "PUT", body, key)
    if name == "pangea_list_secret_sets":
        ws = args.get("workspace")
        q = f"?workspace={urllib.parse.quote(ws)}" if isinstance(ws, str) and ws else ""
        return client.call(f"/v1/secret-sets{q}")
    if name == "pangea_get_secret_set":
        set_name = args.get("name")
        if not isinstance(set_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", set_name):
            raise ValueError("name must be 2-63 lowercase letters, digits, or hyphens starting with a letter")
        ws = args.get("workspace")
        q = f"?workspace={urllib.parse.quote(ws)}" if isinstance(ws, str) and ws else ""
        return client.call(f"/v1/secret-sets/{set_name}{q}")
    if name == "pangea_set_secret_set":
        _require_deploy_scope(client)
        set_name = args.get("name")
        if not isinstance(set_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", set_name):
            raise ValueError("name must be 2-63 lowercase letters, digits, or hyphens starting with a letter")
        body: dict = {}
        if args.get("workspace"):
            body["workspace"] = args["workspace"]
        if "secrets" in args and args["secrets"] is not None:
            secrets_map = args["secrets"]
            if not isinstance(secrets_map, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in secrets_map.items()):
                raise ValueError("secrets must be a {KEY: VALUE} string map")
            for k in secrets_map:
                if not SECRET_NAME_RE.fullmatch(k):
                    raise ValueError(f"Invalid secret name: {k}")
            body["secrets"] = secrets_map
        if "unset" in args and args["unset"] is not None:
            unset_list = args["unset"]
            if not isinstance(unset_list, list) or any(not isinstance(k, str) or not SECRET_NAME_RE.fullmatch(k) for k in unset_list):
                raise ValueError("unset must be a list of valid secret names")
            body["unset"] = unset_list
        if "replace" in args and args["replace"] is not None:
            body["replace"] = bool(args["replace"])
        if "description" in args and args["description"] is not None:
            body["description"] = str(args["description"])
        if "allow_ci_repositories" in args and args["allow_ci_repositories"] is not None:
            body["allow_ci_repositories"] = list(args["allow_ci_repositories"])
        if "allow_pr_previews" in args and args["allow_pr_previews"] is not None:
            body["allow_pr_previews"] = bool(args["allow_pr_previews"])
        apply = args.get("apply") is True
        query = "?apply=true" if apply else ""
        key = uuid.uuid4().hex if apply else None
        return client.call(f"/v1/secret-sets/{set_name}{query}", "PUT", body, key)
    if name == "pangea_apply_secret_set":
        _require_deploy_scope(client)
        set_name = args.get("name")
        if not isinstance(set_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", set_name):
            raise ValueError("name must be 2-63 lowercase letters, digits, or hyphens starting with a letter")
        ws = args.get("workspace")
        q = f"?workspace={urllib.parse.quote(ws)}" if isinstance(ws, str) and ws else ""
        return client.call(f"/v1/secret-sets/{set_name}/apply{q}", "POST", None, uuid.uuid4().hex)
    if name == "pangea_delete_secret_set":
        _require_deploy_scope(client)
        set_name = args.get("name")
        if not isinstance(set_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", set_name):
            raise ValueError("name must be 2-63 lowercase letters, digits, or hyphens starting with a letter")
        params: dict[str, str] = {}
        if isinstance(args.get("workspace"), str) and args["workspace"]:
            params["workspace"] = args["workspace"]
        if args.get("force") is True:
            params["force"] = "true"
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        return client.call(f"/v1/secret-sets/{set_name}{q}", "DELETE")
    if name == "pangea_set_project_secret_sets":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        set_list = args.get("secret_sets")
        if not isinstance(set_list, list) or any(not isinstance(s, str) for s in set_list):
            raise ValueError("secret_sets must be a list of secret set names")
        apply = args.get("apply") is True
        query = "?apply=true" if apply else ""
        key = uuid.uuid4().hex if apply else None
        return client.call(f"/v1/projects/{pid}/secret-sets{query}", "PUT", {"secret_sets": set_list}, key)
    if name in ("pangea_stop_project", "pangea_resume_project"):
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        action = "stop" if name == "pangea_stop_project" else "resume"
        current = client.call(f"/v1/projects/{pid}")
        return client.call(f"/v1/projects/{pid}/{action}", "POST", {"generation": current["generation"]}, uuid.uuid4().hex)
    if name == "pangea_backup_project":
        pid = _require_project_id(args)
        return client.call(f"/v1/projects/{pid}/backup", "POST", None, uuid.uuid4().hex)
    if name == "pangea_deploy_directory":
        import yaml
        from .cli import _validate_linked_yaml, http_config
        raw_dir = args.get("directory")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError("directory is required")
        raw_df = args.get("dockerfile")
        if raw_df is not None and (not isinstance(raw_df, str) or not raw_df.strip()):
            raise ValueError("dockerfile must be a non-empty relative path string when provided")
        directory = Path(raw_dir).expanduser().resolve()
        cfg_file = directory / "pangea.yaml"
        if not cfg_file.is_file() or cfg_file.is_symlink():
            raise ValueError("Directory must contain a regular pangea.yaml file (use pangea_create_project first for a new app)")
        config = _validate_linked_yaml(yaml.safe_load(cfg_file.read_text(encoding="utf-8")))
        me = _require_deploy_scope(client)
        accessible = me.get("accessible_workspaces") or [me.get("workspace")]
        if config.get("endpoint") != client.endpoint or config.get("workspace") not in accessible:
            raise ValueError("pangea.yaml target differs from the authenticated profile")
        pid = _require_project_id({"project_id": config.get("project")})
        current = client.call(f"/v1/projects/{pid}")
        template = current.get("template", DEFAULT)
        if template != config.get("template"):
            raise ValueError("Local template in pangea.yaml differs from the existing project")
        if template == HTTP:
            require_http_capability(me, False, action="deploy")
            if http_config(current.get("http")) != http_config(config.get("http")):
                raise ValueError("Local HTTP configuration differs from the project configuration")
        resolved_dockerfile = raw_df if raw_df is not None else (config.get("dockerfile") or "Dockerfile")
        skip_doctor = args.get("skip_doctor", False)
        if type(skip_doctor) is not bool:
            raise ValueError("skip_doctor must be a boolean")
        strict_doctor = args.get("strict_doctor", False)
        if type(strict_doctor) is not bool:
            raise ValueError("strict_doctor must be a boolean")
        doctor_report = None
        if template == HTTP:
            from .doctor import preflight_deploy_directory
            doctor_report = preflight_deploy_directory(
                directory,
                dockerfile=resolved_dockerfile,
                skip=skip_doctor,
                strict=strict_doctor,
            )
        source_policy = me.get("source_profile") if isinstance(me, dict) and isinstance(me.get("source_profile"), dict) else None
        data, skipped = snapshot(
            directory,
            template=template,
            dockerfile=resolved_dockerfile,
            policy=source_policy,
        )
        source = client.call(f"/v1/projects/{pid}/sources", "PUT", data)
        if template == HTTP:
            prov = current.get("provisioning")
            attempts = 0
            while isinstance(prov, dict) and prov.get("status") in ("pending", "running") and attempts < PROVISION_WAIT_ATTEMPTS:
                _sleep(PROVISION_POLL_SECONDS)
                attempts += 1
                current = client.call(f"/v1/projects/{pid}")
                prov = current.get("provisioning")
            if isinstance(prov, dict) and prov.get("status") == "failed":
                err_code = prov.get("error_code") or "PROVISIONING_FAILED"
                raise ValueError(
                    f"Initial project provisioning failed ({err_code}). Keep this project ({pid}) and run `pangea retry-provision` before deploying."
                )
            if isinstance(prov, dict) and prov.get("status") in ("pending", "running"):
                raise ValueError(
                    f"Project namespace provisioning is still {prov.get('status')} (source {source['source']} is already uploaded). "
                    f"Wait a few seconds and call `pangea_deploy_directory` again on `{directory}`."
                )
        body = {"source": source["source"], "generation": current["generation"]}
        if args.get("rebuild") is True:
            body["rebuild"] = True
        deploy_key = uuid.uuid4().hex
        op = None
        while True:
            try:
                op = client.call(f"/v1/projects/{pid}/deploy", "POST", body, deploy_key)
                break
            except ValueError as exc:
                if "PROJECT_PROVISIONING" in str(exc) and attempts < PROVISION_WAIT_ATTEMPTS:
                    _sleep(PROVISION_POLL_SECONDS)
                    attempts += 1
                    current = client.call(f"/v1/projects/{pid}")
                    body["generation"] = current["generation"]
                    continue
                raise
        out = {"operation": op, "source": source["source"], "excluded_files": skipped}
        if doctor_report and doctor_report.get("warnings"):
            out["doctor_warnings"] = doctor_report["warnings"]
            if doctor_report.get("recommendations"):
                out["doctor_recommendations"] = doctor_report["recommendations"]
        return out
    if name == "pangea_delete_project":
        from .previews import delete_project
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        stop_first = args.get("stop_first", True)
        if type(stop_first) is not bool:
            raise ValueError("stop_first must be a boolean")
        retry = args.get("retry", False)
        if type(retry) is not bool:
            raise ValueError("retry must be a boolean")
        wait_s = args.get("wait_seconds", 60)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        return delete_project(client, project_id=pid, stop_first=stop_first, retry=retry, wait_seconds=wait_s)
    if name == "pangea_rename_project":
        _require_deploy_scope(client)
        new_name = args.get("new_name")
        if not isinstance(new_name, str) or not PROJECT_NAME_RE.fullmatch(new_name):
            raise ValueError("Invalid new_name; expected 2-40 lowercase letters, digits, or hyphens starting with a letter")
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}", "PATCH", {"name": new_name})
    if name == "pangea_set_project_repository":
        _require_deploy_scope(client)
        if "github_repository_id" not in args:
            raise ValueError("github_repository_id is required (pass a positive integer or null)")
        repo_id = args.get("github_repository_id")
        if repo_id is not None and (type(repo_id) is not int or not (0 < repo_id < 2**53)):
            raise ValueError("github_repository_id must be a positive integer (< 2^53) or null")
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}", "PATCH", {"github_repository_id": repo_id})
    if name == "pangea_get_resources":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/resources")
    if name == "pangea_set_resources":
        _require_deploy_scope(client)
        body = {}
        cpu_m = args.get("cpu_m")
        if cpu_m is not None:
            if type(cpu_m) is not int or not (50 <= cpu_m <= 32000):
                raise ValueError("cpu_m must be an integer 50..32000")
            body["cpu_m"] = cpu_m
        memory_mib = args.get("memory_mib")
        if memory_mib is not None:
            if type(memory_mib) is not int or not (64 <= memory_mib <= 65536):
                raise ValueError("memory_mib must be an integer 64..65536")
            body["memory_mib"] = memory_mib
        scratch_mib = args.get("scratch_mib")
        if scratch_mib is not None:
            if type(scratch_mib) is not int or not (128 <= scratch_mib <= 32768):
                raise ValueError("scratch_mib must be an integer 128..32768")
            body["scratch_mib"] = scratch_mib
        runtime_class = args.get("runtime_class")
        if runtime_class is not None:
            if runtime_class not in ("gvisor", "runc"):
                raise ValueError("runtime_class must be 'gvisor' or 'runc'")
            body["runtime_class"] = runtime_class
        if not body:
            raise ValueError("Specify at least one of cpu_m, memory_mib, scratch_mib, or runtime_class")
        wait_s = args.get("wait_seconds", 30)
        if type(wait_s) is not int or not (0 <= wait_s <= 120):
            raise ValueError("wait_seconds must be an integer 0..120")
        pid, _ = _resolve_mcp_project(client, args)
        query = "?wait=true" if wait_s > 0 else "?wait=false"
        res = client.call(f"/v1/projects/{pid}/resources{query}", "PUT", body)
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/resources")
        return res
    if name == "pangea_get_autoscaling":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/autoscaling")
    if name == "pangea_set_autoscaling":
        _require_deploy_scope(client)
        enabled = args.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        wait_s = args.get("wait_seconds", 30)
        if type(wait_s) is not int or not (0 <= wait_s <= 120):
            raise ValueError("wait_seconds must be an integer 0..120")
        pid, _ = _resolve_mcp_project(client, args)
        query = "?wait=true" if wait_s > 0 else "?wait=false"
        if not enabled:
            res = client.call(f"/v1/projects/{pid}/autoscaling{query}", "DELETE")
        else:
            min_rep = args.get("min_replicas")
            max_rep = args.get("max_replicas")
            cpu_pct = args.get("target_cpu_percent", 60)
            if type(min_rep) is not int or type(max_rep) is not int or not (1 <= min_rep <= max_rep <= 12):
                raise ValueError("min_replicas and max_replicas must be integers with 1 <= min_replicas <= max_replicas <= 12")
            if type(cpu_pct) is not int or not (20 <= cpu_pct <= 90):
                raise ValueError("target_cpu_percent must be an integer 20..90")
            res = client.call(
                f"/v1/projects/{pid}/autoscaling{query}",
                "PUT",
                {"min_replicas": min_rep, "max_replicas": max_rep, "target_cpu_percent": cpu_pct},
            )
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/autoscaling")
        return res
    if name == "pangea_get_postgres":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/postgres")
    if name == "pangea_enable_postgres":
        _require_deploy_scope(client)
        wait_s = args.get("wait_seconds", 120)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        apply_flag = args.get("apply", True)
        if type(apply_flag) is not bool:
            raise ValueError("apply must be a boolean")
        body = {}
        for key, lo, hi in (("cpu_m", 250, 8000), ("memory_mib", 256, 16384), ("storage_gib", 1, 256)):
            if key in args:
                val = args[key]
                if type(val) is not int or not (lo <= val <= hi):
                    raise ValueError(f"{key} must be an integer {lo}..{hi}")
                body[key] = val
        if "storage_class" in args:
            sc = args["storage_class"]
            if sc not in ("longhorn", "longhorn-single"):
                raise ValueError("storage_class must be 'longhorn' or 'longhorn-single'")
            body["storage_class"] = sc
        if "inject_database_url" in args:
            if type(args["inject_database_url"]) is not bool:
                raise ValueError("inject_database_url must be a boolean")
            body["inject_database_url"] = args["inject_database_url"]
        pid, _ = _resolve_mcp_project(client, args)
        query = f"?apply={'true' if apply_flag else 'false'}&wait={'true' if wait_s > 0 else 'false'}"
        res = client.call(f"/v1/projects/{pid}/postgres{query}", "PUT", body)
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.5, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/postgres")
        return res
    if name == "pangea_disable_postgres":
        _require_deploy_scope(client)
        if args.get("confirm_data_loss") is not True:
            raise ValueError("confirm_data_loss must be true")
        wait_s = args.get("wait_seconds", 120)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        apply_flag = args.get("apply", True)
        if type(apply_flag) is not bool:
            raise ValueError("apply must be a boolean")
        pid, _ = _resolve_mcp_project(client, args)
        query = f"?confirm_data_loss=true&apply={'true' if apply_flag else 'false'}&wait={'true' if wait_s > 0 else 'false'}"
        res = client.call(f"/v1/projects/{pid}/postgres{query}", "DELETE", {"confirm_data_loss": True, "apply": apply_flag})
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.5, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/postgres")
        return res
    if name == "pangea_get_redis":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/redis")
    if name == "pangea_enable_redis":
        _require_deploy_scope(client)
        wait_s = args.get("wait_seconds", 120)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        apply_flag = args.get("apply", True)
        if type(apply_flag) is not bool:
            raise ValueError("apply must be a boolean")
        body = {}
        for key, lo, hi in (("cpu_m", 250, 4000), ("memory_mib", 256, 8192), ("storage_gib", 1, 256)):
            if key in args:
                val = args[key]
                if type(val) is not int or not (lo <= val <= hi):
                    raise ValueError(f"{key} must be an integer {lo}..{hi}")
                body[key] = val
        if "maxmemory_mib" in args:
            mm = args["maxmemory_mib"]
            if type(mm) is not int or mm < 64:
                raise ValueError("maxmemory_mib must be an integer >= 64")
            body["maxmemory_mib"] = mm
        if "storage_class" in args:
            sc = args["storage_class"]
            if sc not in ("longhorn", "longhorn-single"):
                raise ValueError("storage_class must be 'longhorn' or 'longhorn-single'")
            body["storage_class"] = sc
        if "maxmemory_policy" in args:
            mp = args["maxmemory_policy"]
            if mp not in ("noeviction", "allkeys-lru", "volatile-lru", "allkeys-lfu", "volatile-lfu"):
                raise ValueError("maxmemory_policy must be one of noeviction, allkeys-lru, volatile-lru, allkeys-lfu, volatile-lfu")
            body["maxmemory_policy"] = mp
        if "inject_redis_url" in args:
            if type(args["inject_redis_url"]) is not bool:
                raise ValueError("inject_redis_url must be a boolean")
            body["inject_redis_url"] = args["inject_redis_url"]
        pid, _ = _resolve_mcp_project(client, args)
        query = f"?apply={'true' if apply_flag else 'false'}&wait={'true' if wait_s > 0 else 'false'}"
        res = client.call(f"/v1/projects/{pid}/redis{query}", "PUT", body)
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.5, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/redis")
        return res
    if name == "pangea_get_idle_sleep":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/idle-sleep")
    if name == "pangea_set_idle_sleep":
        _require_deploy_scope(client)
        enabled = args.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        wait_s = args.get("wait_seconds", 60)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        pid, _ = _resolve_mcp_project(client, args)
        query = "?wait=true" if wait_s > 0 else "?wait=false"
        res = client.call(f"/v1/projects/{pid}/idle-sleep{query}", "PUT", {"enabled": enabled})
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/idle-sleep")
        return res
    if name == "pangea_disable_redis":
        _require_deploy_scope(client)
        if args.get("confirm_data_loss") is not True:
            raise ValueError("confirm_data_loss must be true")
        wait_s = args.get("wait_seconds", 120)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        apply_flag = args.get("apply", True)
        if type(apply_flag) is not bool:
            raise ValueError("apply must be a boolean")
        pid, _ = _resolve_mcp_project(client, args)
        query = f"?confirm_data_loss=true&apply={'true' if apply_flag else 'false'}&wait={'true' if wait_s > 0 else 'false'}"
        res = client.call(f"/v1/projects/{pid}/redis{query}", "DELETE", {"confirm_data_loss": True, "apply": apply_flag})
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.5, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/redis")
        return res
    if name == "pangea_get_idle_sleep":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/idle-sleep")
    if name == "pangea_set_idle_sleep":
        _require_deploy_scope(client)
        enabled = args.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        wait_s = args.get("wait_seconds", 60)
        if type(wait_s) is not int or not (0 <= wait_s <= 300):
            raise ValueError("wait_seconds must be an integer 0..300")
        pid, _ = _resolve_mcp_project(client, args)
        query = "?wait=true" if wait_s > 0 else "?wait=false"
        res = client.call(f"/v1/projects/{pid}/idle-sleep{query}", "PUT", {"enabled": enabled})
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/idle-sleep")
        return res
    if name == "pangea_get_processes":
        pid, _ = _resolve_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/processes")
    if name == "pangea_set_processes":
        _require_deploy_scope(client)
        procs = args.get("processes")
        if not isinstance(procs, dict):
            raise ValueError("processes must be an object mapping process names to specs")
        wait_s = args.get("wait_seconds", 30)
        if type(wait_s) is not int or not (0 <= wait_s <= 120):
            raise ValueError("wait_seconds must be an integer 0..120")
        pid, _ = _resolve_mcp_project(client, args)
        query = "?wait=true" if wait_s > 0 else "?wait=false"
        res = client.call(f"/v1/projects/{pid}/processes{query}", "PUT", {"processes": procs})
        deadline = time.monotonic() + wait_s
        while (
            wait_s > 0
            and isinstance(res.get("sync"), dict)
            and res["sync"].get("status") in ("pending", "running")
            and time.monotonic() < deadline
        ):
            _sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            res = client.call(f"/v1/projects/{pid}/processes")
        return res
    if name == "pangea_preview_up":
        from .previews import preview_up
        raw_dir = args.get("directory")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            raise ValueError("directory is required")
        wait_s = args.get("wait_seconds")
        if wait_s is not None and (type(wait_s) is not int or not (0 <= wait_s <= 300)):
            raise ValueError("wait_seconds must be an integer 0..300")
        domains_arg = args.get("domains") or []
        if not isinstance(domains_arg, list) or any(not isinstance(d, str) for d in domains_arg):
            raise ValueError("domains must be a list of hostname strings")
        bindings_arg = args.get("service_bindings")
        if bindings_arg is not None and (
            not isinstance(bindings_arg, list) or any(not isinstance(b, str) for b in bindings_arg)
        ):
            raise ValueError("service_bindings must be a list of binding names")
        disable_alias_arg = args.get("disable_alias")
        if disable_alias_arg is not None and type(disable_alias_arg) is not bool:
            raise ValueError("disable_alias must be a boolean")
        secret_sets_arg = args.get("secret_sets")
        if secret_sets_arg is not None and (
            not isinstance(secret_sets_arg, list) or any(not isinstance(s, str) for s in secret_sets_arg)
        ):
            raise ValueError("secret_sets must be a list of secret set names")
        return preview_up(
            client,
            pr=args.get("pr"),
            directory=Path(raw_dir),
            name=args.get("name"),
            base_name=args.get("base_name"),
            name_template=args.get("name_template"),
            clone_from=args.get("clone_from"),
            dockerfile=args.get("dockerfile"),
            http_port=args.get("http_port"),
            health_path=args.get("health_path"),
            rollout=args.get("rollout"),
            cpu_m=args.get("cpu_m"),
            memory_mib=args.get("memory_mib"),
            scratch_mib=args.get("scratch_mib"),
            service_bindings=bindings_arg,
            idle_pool=args.get("idle_pool"),
            domain_templates=domains_arg,
            alias=args.get("alias"),
            disable_alias=disable_alias_arg,
            github_repository_id=args.get("github_repository_id"),
            env_overrides=args.get("env"),
            secrets=args.get("secrets"),
            secret_sets=secret_sets_arg,
            rebuild=bool(args.get("rebuild", False)),
            ttl_stopped_seconds=args.get("ttl_stopped_seconds"),
            allow_lab=bool(args.get("allow_lab", False)),
            wait_seconds=wait_s if wait_s is not None else 60,
        )
    if name == "pangea_preview_down":
        from .previews import preview_down
        raw_dir = args.get("directory")
        dir_path = Path(raw_dir) if isinstance(raw_dir, str) and raw_dir.strip() else Path(".")
        retry = args.get("retry", False)
        if type(retry) is not bool:
            raise ValueError("retry must be a boolean")
        wait_s = args.get("wait_seconds")
        if wait_s is not None and (type(wait_s) is not int or not (0 <= wait_s <= 300)):
            raise ValueError("wait_seconds must be an integer 0..300")
        return preview_down(
            client,
            pr=args.get("pr"),
            directory=dir_path,
            name=args.get("name"),
            base_name=args.get("base_name"),
            name_template=args.get("name_template"),
            clone_from=args.get("clone_from"),
            stop_only=bool(args.get("stop_only", False)),
            retry=retry,
            wait_seconds=wait_s if wait_s is not None else 60,
        )
    if name == "pangea_ci_registration_info":
        res = client.call("/v1/ci/registration")
        if isinstance(res, dict):
            return {
                **res,
                "cli_register_example": "pangea ci-register --repo owner/name --runtime node-22 --use-gh-auth --link-app my-app",
                "mcp_register_tool": "pangea_register_ci",
                "available_runtimes": ["node-22", "node-24", "python-3.12", "python-3.13", "php-8.4", "go-1.24", "rust-1", "jdk-21", "android-sdk", "android-flutter"],
                "available_services": ["postgres-17", "mysql-8", "redis-7", "meilisearch-1"],
            }
        return res
    if name == "pangea_register_ci":
        _require_deploy_scope(client)
        from .cli import build_ci_register_request, read_local_github_token
        repo = args.get("repo")
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError("repo (<owner>/<name>) is required")
        link_app = args.get("link_app_project")
        raw_dir = args.get("directory")
        if link_app is not None and raw_dir is not None:
            raise ValueError("Specify either link_app_project or directory, not both")
        tok_file = args.get("github_token_file")
        use_gh = bool(args.get("use_gh_auth", True)) if tok_file is None else bool(args.get("use_gh_auth", False))
        token = read_local_github_token(use_gh_auth=use_gh, github_token_file=tok_file)
        req_body = build_ci_register_request(
            repo=repo.strip(),
            token=token,
            name=args.get("name"),
            branch=args.get("branch"),
            runtime=args.get("runtime", "node-22"),
            services=args.get("services"),
            job_name=args.get("job_name", "test"),
            cpu_m=int(args.get("cpu_m", 4000)),
            memory_mib=int(args.get("memory_mib", 4096)),
            scratch_mib=int(args.get("scratch_mib", 8192)),
            timeout_seconds=int(args.get("timeout_seconds", 1800)),
            workflows=args.get("workflows", "same-repo"),
        )
        reg_res = client.call("/v1/ci/registrations", "POST", {"request": req_body, "github_token": token})
        repo_id = req_body.get("repository_id")
        if (link_app is not None or raw_dir is not None) and type(repo_id) is int and 0 < repo_id < 2**53:
            app_pid, _ = _resolve_mcp_project(client, {"project": link_app, "directory": raw_dir})
            linked = client.call(f"/v1/projects/{app_pid}", "PATCH", {"github_repository_id": repo_id})
            if isinstance(reg_res, dict):
                reg_res = {**reg_res, "linked_app": {"project_id": app_pid, "github_repository_id": linked.get("github_repository_id", repo_id)}}
        return reg_res
    if name == "pangea_update_ci_registration":
        _require_deploy_scope(client)
        from .cli import build_ci_register_request, read_local_github_token
        pid = _require_project_id(args)
        tok_file = args.get("github_token_file")
        use_gh = bool(args.get("use_gh_auth", True)) if tok_file is None else bool(args.get("use_gh_auth", False))
        token = read_local_github_token(use_gh_auth=use_gh, github_token_file=tok_file)
        repo = args.get("repo")
        reg_name = args.get("name")
        if not repo or not reg_name:
            cur = client.call(f"/v1/ci/registrations/{pid}")
            if isinstance(cur, dict):
                repo = repo or cur.get("repository")
                reg_name = reg_name or cur.get("name")
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError("Unable to determine repository for CI registration update")
        req_body = build_ci_register_request(
            repo=repo.strip(),
            token=token,
            name=reg_name,
            branch=args.get("branch"),
            runtime=args.get("runtime", "node-22"),
            services=args.get("services"),
            job_name=args.get("job_name", "test"),
            cpu_m=int(args.get("cpu_m", 4000)),
            memory_mib=int(args.get("memory_mib", 4096)),
            scratch_mib=int(args.get("scratch_mib", 8192)),
            timeout_seconds=int(args.get("timeout_seconds", 1800)),
            workflows=args.get("workflows", "same-repo"),
        )
        return client.call(f"/v1/ci/registrations/{pid}", "PUT", {"request": req_body, "github_token": token})
    if name == "pangea_unregister_ci":
        _require_deploy_scope(client)
        pid = _require_project_id(args)
        return client.call(f"/v1/ci/registrations/{pid}", "DELETE")
    if name == "pangea_ci_registration":
        pid = _require_project_id(args)
        return client.call(f"/v1/ci/registrations/{pid}")
    if name == "pangea_ci_oidc_list":
        repo_id = args.get("repository_id")
        if repo_id is not None:
            if type(repo_id) is not int or repo_id <= 0:
                raise ValueError("repository_id must be a positive integer")
            return client.call(f"/v1/ci/oidc/{repo_id}")
        ws = args.get("workspace")
        q = ""
        if ws is not None:
            if not isinstance(ws, str) or not re.fullmatch(r"ws_[0-9a-f]{32}", ws):
                raise ValueError("Invalid workspace ID")
            q = "?workspace=" + ws
        return client.call("/v1/ci/oidc" + q)
    if name == "pangea_ci_oidc_set":
        _require_deploy_scope(client)
        from .cli import _github_api_json, _infer_github_repo_from_git, read_local_github_token
        raw_dir = args.get("directory")
        dir_path = Path(raw_dir).expanduser() if isinstance(raw_dir, str) and raw_dir.strip() else Path(".")
        repo = args.get("repo")
        if not isinstance(repo, str) or not repo.strip():
            repo = _infer_github_repo_from_git(dir_path)
        else:
            repo = repo.strip()
        if not repo:
            raise ValueError("Specify `repo` (<owner>/<name>) or `directory` inside a git checkout with a GitHub origin")
        repo_id = args.get("repository_id")
        if repo_id is not None and (type(repo_id) is not int or repo_id <= 0):
            raise ValueError("repository_id must be a positive integer")
        tok_file = args.get("github_token_file")
        use_gh_explicit = args.get("use_gh_auth")
        token = None
        if use_gh_explicit is True or tok_file is not None:
            token = read_local_github_token(use_gh_auth=bool(use_gh_explicit), github_token_file=tok_file)
        elif repo_id is None and use_gh_explicit is None:
            existing = client.call("/v1/ci/oidc").get("enrollments") or []
            matched = [e for e in existing if isinstance(e, dict) and str(e.get("repository", "")).lower() == repo.lower()]
            if len(matched) == 1:
                repo_id = matched[0].get("repository_id")
            else:
                token = read_local_github_token(use_gh_auth=True, github_token_file=None)
        if repo_id is None:
            if not token:
                raise ValueError("repository_id or local GitHub proof (`use_gh_auth: true`) is required")
            gh_repo = _github_api_json(f"/repos/{repo}", token)
            repo_id = gh_repo.get("id")
            if isinstance(gh_repo.get("full_name"), str):
                repo = gh_repo["full_name"]
        if type(repo_id) is not int or repo_id <= 0:
            raise ValueError("Could not resolve numeric repository_id")
        branches = args.get("allowed_branches")
        if branches is not None and (not isinstance(branches, list) or any(not isinstance(b, str) for b in branches)):
            raise ValueError("allowed_branches must be a list of strings")
        allow_pr = args.get("allow_pr", True)
        enabled = args.get("enabled", True)
        if type(allow_pr) is not bool or type(enabled) is not bool:
            raise ValueError("allow_pr and enabled must be booleans")
        ws = args.get("workspace")
        if ws is not None and (not isinstance(ws, str) or not re.fullmatch(r"ws_[0-9a-f]{32}", ws)):
            raise ValueError("Invalid workspace ID")
        payload = {
            "repository": repo,
            "enabled": enabled,
            "allow_pr": allow_pr,
            "allowed_branches": list(dict.fromkeys(branches or ())),
            **({"workspace": ws} if ws is not None else {}),
            **({"github_token": token} if token else {}),
        }
        res = client.call(f"/v1/ci/oidc/{repo_id}", "PUT", payload)
        project_arg = args.get("project_id")
        if project_arg is not None:
            if not isinstance(project_arg, str) or not project_arg.strip():
                raise ValueError("project_id must be a non-empty project ID (prj_...) or name")
            pid, _ = _resolve_mcp_project(client, {"project": project_arg.strip()})
            linked = client.call(f"/v1/projects/{pid}", "PATCH", {"github_repository_id": repo_id})
            if isinstance(res, dict):
                res = {
                    **res,
                    "linked_project": {
                        "project_id": pid,
                        "github_repository_id": linked.get("github_repository_id", repo_id),
                    },
                }
        return res
    if name == "pangea_ci_oidc_delete":
        _require_deploy_scope(client)
        repo_id = args.get("repository_id")
        if type(repo_id) is not int or repo_id <= 0:
            raise ValueError("repository_id must be a positive integer")
        return client.call(f"/v1/ci/oidc/{repo_id}", "DELETE")
    if name == "pangea_publish_image":
        _require_deploy_scope(client)
        pid, _ = _resolve_mcp_project(client, args)
        archive_path = args.get("archive_path")
        from_docker = args.get("from_docker")
        if archive_path is not None and (not isinstance(archive_path, str) or not archive_path.strip()):
            raise ValueError("archive_path must be a non-empty string")
        if from_docker is not None and (not isinstance(from_docker, str) or not from_docker.strip()):
            raise ValueError("from_docker must be a non-empty string")
        if (archive_path is None) == (from_docker is None):
            raise ValueError("Specify exactly one of archive_path or from_docker")
        platform = args.get("platform", "linux/amd64")
        if platform not in ("linux/amd64", "linux/arm64"):
            raise ValueError("platform must be 'linux/amd64' or 'linux/arm64'")
        wait_s = args.get("wait_seconds", 300)
        if type(wait_s) is not int or not (1 <= wait_s <= 1800):
            raise ValueError("wait_seconds must be an integer 1..1800")
        resume = args.get("resume", False)
        if type(resume) is not bool:
            raise ValueError("resume must be a boolean")
        req_key = args.get("request_key")
        if req_key is not None and (not isinstance(req_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", req_key)):
            raise ValueError("request_key must be 16–100 ASCII characters [A-Za-z0-9_-]")
        kwargs: dict = {
            "request_key": req_key,
            "resume": resume,
            "poll_timeout": wait_s,
        }
        if from_docker is not None:
            kwargs["from_docker"] = from_docker.strip()
        if platform != "linux/amd64":
            kwargs["platform"] = platform
        return client.publish_image(
            pid,
            Path(archive_path.strip()) if archive_path is not None else None,
            **kwargs,
        )
    if name == "pangea_deploy_image":
        _require_deploy_scope(client)
        from .cli import _PUBLISHED_IMAGE_RE
        from .previews import submit_deploy_resiliently, wait_operation
        pid, _ = _resolve_mcp_project(client, args)
        raw_img = args.get("image")
        if not isinstance(raw_img, str) or not raw_img.strip():
            raise ValueError("image is required")
        img_ref = raw_img.strip()
        m = _PUBLISHED_IMAGE_RE.fullmatch(img_ref)
        if not m or m.group(2) != pid:
            raise ValueError(f"image must reference a published digest for project {pid}")
        wait_s = args.get("wait_seconds", 0)
        if type(wait_s) is not int or not (0 <= wait_s <= 1800):
            raise ValueError("wait_seconds must be an integer 0..1800")
        req_key = args.get("request_key")
        if req_key is not None and (not isinstance(req_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", req_key)):
            raise ValueError("request_key must be 16–100 ASCII characters [A-Za-z0-9_-]")
        if req_key is not None:
            current = client.call(f"/v1/projects/{pid}")
            op = client.call(f"/v1/projects/{pid}/deploy", "POST", {"image": img_ref, "generation": current["generation"]}, req_key)
        else:
            op = submit_deploy_resiliently(
                client,
                pid,
                deploy_payload={"image": img_ref},
                started=time.monotonic(),
                conflict_wait=max(wait_s, 600),
                stream_logs=False,
                wait_for_provisioning=bool(wait_s > 0),
            )
        if wait_s > 0:
            op = wait_operation(client, op, wait_s, stream_logs=False)
        return {"operation": op, "image": img_ref}
    if name == "pangea_ci_jobs":
        pid = _require_project_id(args)
        jid = args.get("job_id")
        if jid is not None:
            if not isinstance(jid, str) or not re.fullmatch(r"job_[a-f0-9]{32}", jid):
                raise ValueError("Invalid job_id; expected job_<32hex>")
            return client.call(f"/v1/projects/{pid}/jobs/{jid}")
        return client.call(f"/v1/projects/{pid}/jobs")
    if name in ("pangea_ci_workflows", "pangea_update_ci_workflows"):
        try:
            from pangea_execution.workflow_cli import run_ci_workflows
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.split(".")[0] != "pangea_execution":
                raise
            raise RuntimeError("Execution package (`pangea_execution`) is required for CI workflow actions") from None
        pid = _require_project_id(args)
        return run_ci_workflows(
            client,
            pid,
            allow_same_repo=bool(args.get("allow_same_repo", False)),
            sha256_list=args.get("sha256"),
            from_files=args.get("from_files"),
            workflow=args.get("workflow"),
            workflows=args.get("workflows"),
            job_profile=args.get("job_profile"),
        )
    if name == "pangea_get_session_pool":
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/session-pool")
    if name == "pangea_set_session_pool":
        _require_deploy_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        wait_flag = args.get("wait", True)
        if type(wait_flag) is not bool:
            raise ValueError("wait must be a boolean")
        body = {}
        for key_name in (
            "enabled",
            "warm_replicas",
            "max_concurrent",
            "cpu_m",
            "memory_mib",
            "scratch_mib",
            "default_idle_ttl_seconds",
            "max_ttl_seconds",
            "inherit_secrets",
            "allowed_secret_keys",
            "exec_mode",
            "egress_proxies",
        ):
            if key_name in args and args[key_name] is not None:
                body[key_name] = args[key_name]
        q = "?wait=true" if wait_flag else "?wait=false"
        return client.call(f"/v1/projects/{pid}/session-pool{q}", "PUT", body)
    if name == "pangea_list_sessions":
        pid = _resolve_session_mcp_project(client, args)
        inc = bool(args.get("include_inactive", False))
        q = "?include_inactive=true" if inc else ""
        return client.call(f"/v1/projects/{pid}/sessions{q}")
    if name == "pangea_create_session":
        _require_session_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        wait_flag = args.get("wait", True)
        if type(wait_flag) is not bool:
            raise ValueError("wait must be a boolean")
        cpu_m = args.get("cpu_m")
        memory_mib = args.get("memory_mib")
        if (cpu_m is None) != (memory_mib is None):
            raise ValueError("Provide both cpu_m and memory_mib together")
        body = {}
        for key_name in ("env", "files", "idle_ttl_seconds", "max_ttl_seconds"):
            if key_name in args and args[key_name] is not None:
                body[key_name] = args[key_name]
        if cpu_m is not None:
            body["resources"] = {"cpu_m": cpu_m, "memory_mib": memory_mib}
        q = "?wait=true" if wait_flag else "?wait=false"
        return client.call(f"/v1/projects/{pid}/sessions{q}", "POST", body, args.get("idempotency_key"))
    if name == "pangea_delete_session":
        _require_session_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        sid = args.get("session_id")
        if not isinstance(sid, str) or not re.fullmatch(r"ses_[0-9a-f]{12,32}", sid):
            raise ValueError("Invalid session_id; expected ses_<hex>")
        wait_flag = args.get("wait", True)
        if type(wait_flag) is not bool:
            raise ValueError("wait must be a boolean")
        q = "?wait=true" if wait_flag else "?wait=false"
        return client.call(f"/v1/projects/{pid}/sessions/{sid}{q}", "DELETE")
    if name == "pangea_pause_session":
        _require_session_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        sid = args.get("session_id")
        if not isinstance(sid, str) or not re.fullmatch(r"ses_[0-9a-f]{12,32}", sid):
            raise ValueError("Invalid session_id; expected ses_<hex>")
        wait_flag = args.get("wait", True)
        if type(wait_flag) is not bool:
            raise ValueError("wait must be a boolean")
        body = {}
        if "paths" in args and args["paths"] is not None:
            if not isinstance(args["paths"], list) or not all(isinstance(p, str) for p in args["paths"]):
                raise ValueError("paths must be an array of strings")
            body["paths"] = args["paths"]
        if "ttl_days" in args and args["ttl_days"] is not None:
            ttl_days = args["ttl_days"]
            if type(ttl_days) is not int or not (1 <= ttl_days <= 30):
                raise ValueError("ttl_days must be an integer 1..30")
            body["ttl_days"] = ttl_days
        q = "?wait=true" if wait_flag else "?wait=false"
        return client.call(f"/v1/projects/{pid}/sessions/{sid}/pause{q}", "POST", body)
    if name == "pangea_resume_session":
        _require_session_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        sid = args.get("session_id")
        if not isinstance(sid, str) or not re.fullmatch(r"ses_[0-9a-f]{12,32}", sid):
            raise ValueError("Invalid session_id; expected ses_<hex>")
        wait_flag = args.get("wait", True)
        if type(wait_flag) is not bool:
            raise ValueError("wait must be a boolean")
        body = {}
        for key_name in ("idle_ttl_seconds", "max_ttl_seconds"):
            if key_name in args and args[key_name] is not None:
                val = args[key_name]
                if type(val) is not int or not (60 <= val <= 86400):
                    raise ValueError(f"{key_name} must be an integer 60..86400")
                body[key_name] = val
        q = "?wait=true" if wait_flag else "?wait=false"
        return client.call(f"/v1/projects/{pid}/sessions/{sid}/resume{q}", "POST", body)
    if name == "pangea_create_session_token":
        _require_deploy_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        label = args.get("label")
        if not isinstance(label, str) or not (1 <= len(label.strip()) <= 80):
            raise ValueError("label must be a non-empty string up to 80 characters")
        ttl_days = args.get("ttl_days", 30)
        if type(ttl_days) is not int or not (1 <= ttl_days <= 90):
            raise ValueError("ttl_days must be an integer 1..90")
        return client.call(f"/v1/projects/{pid}/session-tokens", "POST", {"label": label.strip(), "ttl_days": ttl_days})
    if name == "pangea_access_get":
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/access")
    if name == "pangea_waf_get":
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/waf")
    if name == "pangea_waf_set":
        _require_deploy_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        mode = args.get("mode", "protect")
        sensitivity = args.get("sensitivity", "baseline")
        if mode not in ("protect", "monitor", "off"):
            raise ValueError("mode must be 'protect', 'monitor', or 'off'")
        if sensitivity not in ("baseline", "standard", "strict"):
            raise ValueError("sensitivity must be 'baseline', 'standard', or 'strict'")
        return client.call(
            f"/v1/projects/{pid}/waf",
            "PUT",
            {
                "mode": mode,
                "sensitivity": sensitivity,
                "protected_paths": list(args.get("protected_paths") or []),
                "bypass_paths": list(args.get("bypass_paths") or []),
            },
        )
    if name == "pangea_waf_reset":
        _require_deploy_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/waf", "DELETE")
    if name == "pangea_access_set":
        _require_deploy_scope(client)
        pid = _resolve_session_mcp_project(client, args)
        mode = args.get("mode")
        if mode not in ("public", "protected"):
            raise ValueError("mode must be 'public' or 'protected'")
        body = {
            "mode": mode,
            "allow_workspace_members": bool(args.get("allow_workspace_members", True)),
            "allowed_emails": list(args.get("allowed_emails") or []),
            "allowed_domains": list(args.get("allowed_domains") or []),
            "allow_any_pangea_user": bool(args.get("allow_any_pangea_user", False)),
            "bypass_paths": list(args.get("bypass_paths") or []),
        }
        if "inherit_preview_default" in args and args["inherit_preview_default"] is not None:
            body["inherit_preview_default"] = bool(args["inherit_preview_default"])
        return client.call(f"/v1/projects/{pid}/access", "PUT", body)
    if name == "pangea_access_token_create":
        _require_deploy_scope(client)
        label = args.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label is required")
        body = {"label": label.strip()}
        if args.get("expires_in_seconds") is not None:
            body["expires_in_seconds"] = args["expires_in_seconds"]
        repo_id = args.get("github_repository_id")
        if repo_id is not None and not args.get("project") and not args.get("directory"):
            if type(repo_id) is not int or repo_id <= 0:
                raise ValueError("github_repository_id must be a positive integer")
            if args.get("workspace"):
                body["workspace"] = args["workspace"]
            return client.call(f"/v1/access/preview-defaults/{repo_id}/tokens", "POST", body)
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/access/tokens", "POST", body)
    if name == "pangea_access_token_revoke":
        _require_deploy_scope(client)
        tid = args.get("token_id")
        if not isinstance(tid, str) or not re.fullmatch(r"acc_[0-9a-f]{24}", tid):
            raise ValueError("Invalid token_id; expected acc_<24hex>")
        repo_id = args.get("github_repository_id")
        if repo_id is not None and not args.get("project") and not args.get("directory"):
            if type(repo_id) is not int or repo_id <= 0:
                raise ValueError("github_repository_id must be a positive integer")
            ws_q = f"?workspace={urllib.parse.quote(args['workspace'])}" if args.get("workspace") else ""
            return client.call(f"/v1/access/preview-defaults/{repo_id}/tokens/{tid}{ws_q}", "DELETE")
        pid = _resolve_session_mcp_project(client, args)
        return client.call(f"/v1/projects/{pid}/access/tokens/{tid}", "DELETE")
    if name == "pangea_access_default_set":
        _require_deploy_scope(client)
        repo_id = args.get("github_repository_id")
        if type(repo_id) is not int or repo_id <= 0:
            raise ValueError("github_repository_id must be a positive integer")
        body = {
            "mode": args.get("mode", "protected"),
            "allow_workspace_members": bool(args.get("allow_workspace_members", True)),
            "allowed_emails": list(args.get("allowed_emails") or []),
            "allowed_domains": list(args.get("allowed_domains") or []),
            "allow_any_pangea_user": bool(args.get("allow_any_pangea_user", False)),
            "bypass_paths": list(args.get("bypass_paths") or []),
        }
        if args.get("workspace"):
            body["workspace"] = args["workspace"]
        return client.call(f"/v1/access/preview-defaults/{repo_id}", "PUT", body)
    if name in ("pangea_get_analytics", "pangea_get_analytics_stats", "pangea_enable_analytics", "pangea_disable_analytics"):
        if args.get("project_id") is not None:
            pid = _require_project_id(args)
        else:
            pid, _ = _resolve_mcp_project(client, args)
        if name == "pangea_get_analytics":
            return client.call(f"/v1/projects/{pid}/analytics")
        if name == "pangea_get_analytics_stats":
            range_key = args.get("range", "7d")
            if range_key not in ("24h", "7d", "30d"):
                raise ValueError("range must be one of: 24h, 7d, 30d")
            return client.call(f"/v1/projects/{pid}/analytics/stats?range={urllib.parse.quote(range_key)}")
        _require_deploy_scope(client)
        if name == "pangea_enable_analytics":
            body: dict = {"rotate_share": args.get("rotate_share") is True}
            if args.get("domain") is not None:
                if not isinstance(args["domain"], str) or not args["domain"].strip():
                    raise ValueError("domain must be a non-empty hostname string")
                body["domain"] = args["domain"].strip()
            return client.call(f"/v1/projects/{pid}/analytics", "PUT", body)
        return client.call(f"/v1/projects/{pid}/analytics", "DELETE")
    if name in ("pangea_get_app_login", "pangea_enable_app_login", "pangea_sync_app_login", "pangea_disable_app_login"):
        if args.get("project_id") is not None:
            pid = _require_project_id(args)
        else:
            pid, _ = _resolve_mcp_project(client, args)
        if name == "pangea_get_app_login":
            return client.call(f"/v1/projects/{pid}/app-login")
        _require_deploy_scope(client)
        if name == "pangea_disable_app_login":
            return client.call(f"/v1/projects/{pid}/app-login", "DELETE")
        body: dict = {}
        providers = args.get("providers")
        if providers is not None:
            if not isinstance(providers, list) or not (1 <= len(providers) <= 2):
                raise ValueError("providers must be ['google'] or ['google', 'github']")
            seen_prov = set()
            for item in providers:
                if item not in ("google", "github") or item in seen_prov:
                    raise ValueError("providers must be ['google'] or ['google', 'github']")
                seen_prov.add(item)
            if "google" not in seen_prov:
                raise ValueError("providers must include 'google'")
            body["providers"] = ["google", "github"] if "github" in seen_prov else ["google"]
        return client.call(
            f"/v1/projects/{pid}/app-login",
            "POST" if name == "pangea_enable_app_login" else "PUT",
            body,
        )
    raise ValueError(f"Unknown tool: {name}")


def handle_rpc(client, message):
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        req_ver = params.get("protocolVersion")
        negotiated = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "instructions": agent_guide.MCP_SERVER_INSTRUCTIONS,
                "serverInfo": {"name": "pangea-mcp", "version": "1.2.0"},
            },
        }
    if method and method.startswith("notifications/"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": agent_guide.list_resources()}}
    if method == "resources/read":
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Invalid params"}}
        uri = params.get("uri")
        try:
            return {"jsonrpc": "2.0", "id": msg_id, "result": agent_guide.read_resource(uri)}
        except ValueError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}}
        except LookupError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32002, "message": str(exc)}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": agent_guide.list_prompts()}}
    if method == "prompts/get":
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "Invalid params"}}
        name = params.get("name")
        arguments = params.get("arguments")
        try:
            return {"jsonrpc": "2.0", "id": msg_id, "result": agent_guide.get_prompt(name, arguments)}
        except ValueError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}}
    if method == "tools/list":
        me = client.call("/v1/me")
        scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else ["read"]
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tool_definitions(scopes)}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        try:
            payload = dispatch_tool(client, name, params.get("arguments"))
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }
    if msg_id is not None:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def serve_stdio(client, stdin=None, stdout=None):
    inp = stdin or sys.stdin.buffer
    out = stdout or sys.stdout.buffer
    while True:
        line = inp.readline()
        if not line:
            break
        stripped = line.strip()
        if not stripped:
            continue
        framed = False
        if stripped.lower().startswith(b"content-length:"):
            framed = True
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = inp.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            raw = inp.read(length)
        else:
            raw = stripped
        try:
            request = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        response = handle_rpc(client, request)
        if response is None:
            continue
        encoded_resp = json.dumps(response, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if framed:
            out.write(f"Content-Length: {len(encoded_resp)}\r\n\r\n".encode("ascii") + encoded_resp)
        else:
            out.write(encoded_resp + b"\n")
        out.flush()
