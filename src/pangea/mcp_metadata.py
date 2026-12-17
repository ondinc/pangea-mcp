"""TDQS metadata enrichment (titles, MCP annotations, parameter docs, usage clarity) for Pangea tools."""

from __future__ import annotations

import copy

_TOOL_TITLES: dict[str, str] = {
    "pangea_guide": "Read Offline Pangea Guides",
    "pangea_whoami": "Inspect Workspace Identity & Scopes",
    "pangea_list_projects": "List Workspace Projects & Apps",
    "pangea_get_project": "Get Project Status, Logs & Links",
    "pangea_get_logs": "Read Runtime Pod Logs",
    "pangea_list_operations": "List Deployment & Backup Operations",
    "pangea_get_operation": "Inspect Operation Details & Stage Logs",
    "pangea_list_secrets": "List Encrypted Runtime Secret Keys",
    "pangea_get_ai": "Get Shared AI Status & Connection Config",
    "pangea_enable_ai": "Enable Shared LLM & Speech AI",
    "pangea_disable_ai": "Disable Shared LLM & Speech AI",
    "pangea_check_directory": "Preflight Dockerfile Project Locally",
    "pangea_ci_registration_info": "Inspect Current Repository CI Setup",
    "pangea_ci_registration": "Get Registered CI Runner Configuration",
    "pangea_ci_jobs": "List Recent GitHub Actions CI Jobs",
    "pangea_get_alias": "Get Project Custom Subdomain Alias",
    "pangea_get_autoscaling": "Get Web CPU Autoscaling Configuration",
    "pangea_get_postgres": "Get Managed PostgreSQL 17 Status",
    "pangea_get_redis": "Get Managed TLS Redis 7.4 Status",
    "pangea_get_idle_sleep": "Get HTTP Idle Sleep Policy",
    "pangea_get_processes": "List Background Worker Processes",
    "pangea_list_domains": "List Custom Project Domains",
    "pangea_usage": "Inspect Monthly Five-Meter Usage",
    "pangea_ci_oidc_list": "List GitHub OIDC Trust Rules",
    "pangea_create_project": "Create a New Pangea Project",
    "pangea_set_secrets": "Set Encrypted Runtime Secrets",
    "pangea_delete_secrets": "Delete Encrypted Runtime Secret Keys",
    "pangea_stop_project": "Stop Running Project Containers",
    "pangea_resume_project": "Resume Stopped Project Containers",
    "pangea_deploy_directory": "Build & Deploy Project Source Directory",
    "pangea_delete_project": "Permanently Delete Project & Data",
    "pangea_rename_project": "Rename Pangea Project Display Name",
    "pangea_set_project_repository": "Link GitHub Repository to Project",
    "pangea_get_resources": "Get Web Pod CPU, RAM & Storage Limits",
    "pangea_set_resources": "Configure Web CPU, RAM, Scratch & Storage",
    "pangea_set_autoscaling": "Configure Web CPU Horizontal Autoscaling",
    "pangea_enable_postgres": "Provision Managed PostgreSQL 17",
    "pangea_disable_postgres": "Disable Managed PostgreSQL & Delete Data",
    "pangea_enable_redis": "Provision Managed TLS Redis 7.4",
    "pangea_disable_redis": "Disable Managed Redis & Delete Data",
    "pangea_set_processes": "Configure Named Background Worker Processes",
    "pangea_preview_up": "Create or Update Stateless PR Preview",
    "pangea_preview_down": "Tear Down Stateless PR Preview",
    "pangea_register_ci": "Register Pod-Native GitHub Actions CI",
    "pangea_update_ci_registration": "Update Registered GitHub Actions CI",
    "pangea_unregister_ci": "Unregister GitHub Actions CI Runner",
    "pangea_ci_workflows": "Preview Recommended CI Workflows",
    "pangea_update_ci_workflows": "Commit CI & Preview Workflows Locally",
    "pangea_set_idle_sleep": "Configure HTTP Idle Sleep Timeout",
    "pangea_set_alias": "Assign Public *.pangea.host Subdomain",
    "pangea_delete_alias": "Remove Project *.pangea.host Subdomain",
    "pangea_domain_add": "Attach Custom Domain to Project",
    "pangea_domain_verify": "Verify DNS & TLS for Custom Domain",
    "pangea_domain_remove": "Detach Custom Domain from Project",
    "pangea_export_data": "Download Persistent /data Snapshot Archive",
    "pangea_get_session_pool": "Get Ephemeral Sandbox Pool Config",
    "pangea_list_sessions": "List Active & Paused Sandbox Sessions",
    "pangea_create_session": "Launch Isolated Ephemeral Sandbox Session",
    "pangea_delete_session": "Terminate Ephemeral Sandbox Session",
    "pangea_pause_session": "Pause Sandbox & Save /tmp Snapshot",
    "pangea_resume_session": "Resume Paused Sandbox Session",
    "pangea_set_session_pool": "Configure Ephemeral Sandbox WarmPool",
    "pangea_create_session_token": "Issue Least-Privilege Session Launcher Token",
    "pangea_access_get": "Get Edge Access Protection Policy",
    "pangea_get_analytics": "Get Cookieless Umami Analytics Status",
    "pangea_get_analytics_stats": "Query Cookieless Web Analytics Metrics",
    "pangea_get_app_login": "Get Pangea App Sign-In Configuration",
    "pangea_access_set": "Configure Edge Access Protection Policy",
    "pangea_access_token_create": "Create Edge Access Bypass Token",
    "pangea_access_token_revoke": "Revoke Edge Access Bypass Token",
    "pangea_access_default_set": "Set Repository Preview Default Access Policy",
    "pangea_enable_analytics": "Enable Cookieless Umami Web Analytics",
    "pangea_disable_analytics": "Disable Cookieless Web Analytics",
    "pangea_enable_app_login": "Enable Built-In Pangea App Sign-In",
    "pangea_sync_app_login": "Sync App Sign-In Redirect Origins",
    "pangea_disable_app_login": "Disable Built-In Pangea App Sign-In",
    "pangea_ci_oidc_set": "Configure GitHub OIDC CI Trust Policy",
    "pangea_ci_oidc_delete": "Delete GitHub OIDC CI Trust Policy",
    "pangea_publish_image": "Publish Prebuilt OCI Image to Registry",
    "pangea_deploy_image": "Deploy Published Pangea Registry Image",
    "pangea_list_secret_sets": "List Workspace Encrypted Secret Sets",
    "pangea_get_secret_set": "Inspect Workspace Secret Set Metadata",
    "pangea_set_secret_set": "Create or Update Workspace Secret Set",
    "pangea_apply_secret_set": "Roll Out Workspace Secret Set to Apps",
    "pangea_delete_secret_set": "Delete Workspace Encrypted Secret Set",
    "pangea_set_project_secret_sets": "Attach Workspace Secret Sets to Project",
    "pangea_waf_get": "Get Declarative Edge WAF Policy",
    "pangea_waf_set": "Configure Declarative Edge WAF Policy",
    "pangea_waf_reset": "Reset Edge WAF Policy to Default",
}

_OFFLINE_READONLY = frozenset({"pangea_guide", "pangea_check_directory"})

_CLOUD_READONLY = frozenset(
    {
        "pangea_whoami",
        "pangea_list_projects",
        "pangea_get_project",
        "pangea_get_logs",
        "pangea_list_operations",
        "pangea_get_operation",
        "pangea_list_secrets",
        "pangea_get_ai",
        "pangea_ci_registration_info",
        "pangea_ci_registration",
        "pangea_ci_jobs",
        "pangea_get_alias",
        "pangea_get_autoscaling",
        "pangea_get_postgres",
        "pangea_get_redis",
        "pangea_get_idle_sleep",
        "pangea_get_processes",
        "pangea_list_domains",
        "pangea_usage",
        "pangea_ci_oidc_list",
        "pangea_get_resources",
        "pangea_ci_workflows",
        "pangea_get_session_pool",
        "pangea_list_sessions",
        "pangea_access_get",
        "pangea_get_analytics",
        "pangea_get_analytics_stats",
        "pangea_get_app_login",
        "pangea_list_secret_sets",
        "pangea_get_secret_set",
        "pangea_waf_get",
    }
)

_DESTRUCTIVE_IDEMPOTENT = frozenset(
    {
        "pangea_stop_project",
        "pangea_delete_secrets",
        "pangea_disable_ai",
        "pangea_disable_postgres",
        "pangea_disable_redis",
        "pangea_disable_analytics",
        "pangea_disable_app_login",
        "pangea_unregister_ci",
        "pangea_delete_alias",
        "pangea_domain_remove",
        "pangea_preview_down",
        "pangea_delete_session",
        "pangea_access_token_revoke",
        "pangea_ci_oidc_delete",
        "pangea_delete_secret_set",
        "pangea_waf_reset",
    }
)

_DESTRUCTIVE_NON_IDEMPOTENT = frozenset({"pangea_delete_project"})

_MUTATION_NON_IDEMPOTENT = frozenset(
    {
        "pangea_create_project",
        "pangea_deploy_directory",
        "pangea_preview_up",
        "pangea_register_ci",
        "pangea_domain_add",
        "pangea_create_session",
        "pangea_create_session_token",
        "pangea_access_token_create",
        "pangea_publish_image",
        "pangea_deploy_image",
    }
)

_DESCRIPTION_SUFFIXES: dict[str, str] = {
    "pangea_access_token_revoke": (
        "Revoke an active edge access protection token (acc_...) immediately so callers using that bearer "
        "token lose access. Specify either a project (`project`/`directory`) or a repository preview scope "
        "(`github_repository_id`, optional `workspace`); use `pangea_access_get` to inspect policy state or "
        "`pangea_access_token_create` to issue a replacement."
    ),
    "pangea_access_get": (
        "Read a project's effective edge access protection policy without modifying state. "
        "Use `pangea_access_set` to update protection rules."
    ),
    "pangea_access_set": (
        "Configure edge access protection (`public` or `protected`) for an existing HTTP project in place. "
        "To set defaults for all future PR previews of a GitHub repository instead, use `pangea_access_default_set`."
    ),
    "pangea_access_default_set": (
        "Set repository-level default edge access protection applied automatically to new PR previews. "
        "To update protection on one specific project instead, use `pangea_access_set`."
    ),
    "pangea_access_token_create": (
        "Create a non-user edge access bearer token (`pga_acc_...`) for automated clients on a protected project "
        "or repository preview default. Use `pangea_access_token_revoke` to revoke an issued token."
    ),
    "pangea_stop_project": (
        "Stop all running containers for a project immediately while keeping persistent `/data` storage, "
        "secrets, and configuration intact. Use `pangea_resume_project` to start again, or `pangea_delete_project` "
        "only when deleting everything permanently."
    ),
    "pangea_delete_project": (
        "Permanently delete a project and destroy its containers, `/data` volume, and managed resources (irreversible). "
        "Requires `confirm_data_loss=true` when the project holds data; use `pangea_stop_project` if you only want "
        "to pause billing/compute without losing `/data`, or `pangea_export_data` beforehand to download a backup."
    ),
    "pangea_disable_postgres": (
        "Disable Managed PostgreSQL 17 on an app and permanently destroy its dedicated database namespace and data "
        "(requires explicit confirmation). Use `pangea_get_postgres` to inspect status before disabling."
    ),
    "pangea_disable_redis": (
        "Disable Managed TLS Redis 7.4 on an app and permanently destroy its dedicated Redis data and namespace "
        "(requires explicit confirmation). Use `pangea_get_redis` to inspect status before disabling."
    ),
    "pangea_waf_get": (
        "Read a project's effective declarative edge WAF policy (mode, sensitivity, protected_paths, and bypass_paths) "
        "without modifying configuration. Use `pangea_waf_set` to update rules or `pangea_waf_reset` to restore defaults."
    ),
}

_PROP_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "pangea_get_operation": {
        "include_events": "Set true to include structured lifecycle events for the operation.",
        "log_stage": "Optional stage log to retrieve ('build' or 'migration').",
    },
    "pangea_preview_up": {
        "http_port": "Container HTTP listening port (1024-65535; inherited from clone_from or pangea.yaml if omitted).",
        "health_path": "HTTP health-check path (for example '/healthz'; inherited if omitted).",
        "rollout": "Deployment rollout strategy ('recreate' or 'rolling'; inherited if omitted).",
        "cpu_m": "Optional preview Web CPU limit in millicores (for example 1000 for 1 vCPU).",
        "memory_mib": "Optional preview Web memory limit in MiB.",
        "github_repository_id": "Optional numeric GitHub repository ID to link this preview for CI/cleanup.",
        "rebuild": "Set true to force a fresh image build even if cached source matches.",
        "ttl_stopped_seconds": "Auto-delete TTL in seconds after the preview stops (60-31536000).",
    },
    "pangea_register_ci": {
        "cpu_m": "Per-job runner CPU limit in millicores (100-32000, default 4000).",
        "memory_mib": "Per-job runner memory limit in MiB (128-65536, default 4096).",
        "scratch_mib": "Per-job ephemeral /tmp scratch size in MiB (256-65536, default 8192).",
        "timeout_seconds": "Per-job execution timeout in seconds (60-14400, default 1800).",
    },
    "pangea_update_ci_registration": {
        "workflows": "Allowed workflow scope ('same-repo' to restrict to repository workflows or '*').",
        "job_name": "Target CI job identifier matching your workflow `runs-on` label (default 'test').",
        "cpu_m": "Per-job runner CPU limit in millicores (100-32000, default 4000).",
        "memory_mib": "Per-job runner memory limit in MiB (128-65536, default 4096).",
        "scratch_mib": "Per-job ephemeral /tmp scratch size in MiB (256-65536, default 8192).",
        "timeout_seconds": "Per-job execution timeout in seconds (60-14400, default 1800).",
        "use_gh_auth": "Set true (default) to authenticate GitHub repo changes via local `gh auth token`.",
        "github_token_file": "Optional path to a private chmod 0600 file containing a GitHub admin token.",
    },
    "pangea_create_session": {
        "idle_ttl_seconds": "Override idle expiration timeout in seconds for this session (60-86400).",
        "max_ttl_seconds": "Override maximum lifetime in seconds for this session (60-86400).",
        "cpu_m": "Optional session Pod CPU limit in millicores (50-8000; triggers cold start if overridden).",
        "memory_mib": "Optional session Pod memory limit in MiB (64-16384; triggers cold start if overridden).",
    },
    "pangea_resume_session": {
        "idle_ttl_seconds": "Updated idle expiration timeout in seconds after resuming (60-86400).",
        "max_ttl_seconds": "Updated maximum lifetime in seconds after resuming (60-86400).",
    },
    "pangea_set_session_pool": {
        "enabled": "Set true to enable ephemeral Sandbox sessions on this project, or false to disable.",
        "warm_replicas": "Number of pre-warmed standby Sandbox Pods to keep ready (0-16).",
        "max_concurrent": "Maximum simultaneous active Sandbox sessions allowed (1-32).",
        "cpu_m": "Default session Pod CPU limit in millicores (50-8000).",
        "memory_mib": "Default session Pod memory limit in MiB (64-16384).",
        "scratch_mib": "Default session writable /tmp scratch limit in MiB (128-32768).",
        "default_idle_ttl_seconds": "Default idle sleep/expiry timeout in seconds per session (60-86400).",
        "max_ttl_seconds": "Default maximum total lifetime in seconds per session (60-86400).",
        "inherit_secrets": "Set true to allow sessions to inherit allowlisted project secrets.",
        "allowed_secret_keys": "Explicit list of project secret key names sessions are allowed to inherit.",
        "exec_mode": "Command execution transport mode ('http' for app HTTP/WS or 'builtin' for built-in exec).",
        "egress_proxies": "Map of egress proxy names to proxy configurations for external API credential injection.",
    },
    "pangea_create_session_token": {
        "label": "Human-readable token label for auditing (1-80 characters).",
        "ttl_days": "Token validity lifetime in days (1-90).",
    },
    "pangea_access_get": {
        "project": "Project ID (`prj_...`) or project name (omit when passing `directory`).",
        "directory": "Local directory containing `pangea.yaml` to resolve the target project.",
    },
    "pangea_access_set": {
        "mode": "Edge access mode: 'public' (open internet) or 'protected' (requires sign-in or access token).",
        "allow_workspace_members": "Set true to permit authenticated Pangea workspace members to access.",
        "allowed_emails": "Explicit list of individual email addresses permitted to sign in.",
        "allowed_domains": "Explicit list of email domains permitted to sign in (for example ['example.com']).",
        "allow_any_pangea_user": "Set true to allow any signed-in Pangea account when protected.",
        "bypass_paths": "URL path prefixes that bypass edge protection (for example ['/healthz']).",
        "inherit_preview_default": "Set true on a PR preview to inherit its repository default access policy.",
        "project": "Project ID (`prj_...`) or project name (omit when passing `directory`).",
        "directory": "Local directory containing `pangea.yaml` to resolve the target project.",
    },
    "pangea_access_token_create": {
        "label": "Human-readable token label for auditing (1-80 characters).",
        "expires_in_seconds": "Optional token lifetime in seconds (60-31536000; omit for non-expiring until revoked).",
        "project": "Project ID (`prj_...`) or project name when scoping to a single project.",
        "directory": "Local directory containing `pangea.yaml` when scoping to a single project.",
        "github_repository_id": "Numeric GitHub repository ID when creating a preview-default access token.",
        "workspace": "Optional workspace ID when scoping a repository preview-default token.",
    },
    "pangea_access_token_revoke": {
        "token_id": "Exact access token identifier (`acc_...`) to revoke.",
        "project": "Project ID (`prj_...`) or project name when scoping to a single project.",
        "directory": "Local directory containing `pangea.yaml` when scoping to a single project.",
        "github_repository_id": "Numeric GitHub repository ID when revoking a repository preview-default token.",
        "workspace": "Optional workspace ID when scoping a repository preview-default token.",
    },
    "pangea_access_default_set": {
        "github_repository_id": "Numeric GitHub repository ID whose preview defaults to configure.",
        "workspace": "Optional workspace ID owning the repository registration.",
        "mode": "Default preview access mode: 'public' or 'protected'.",
        "allow_workspace_members": "Set true to permit authenticated workspace members on new previews.",
        "allowed_emails": "Explicit list of email addresses permitted on protected previews.",
        "allowed_domains": "Explicit list of email domains permitted on protected previews.",
        "allow_any_pangea_user": "Set true to allow any signed-in Pangea user on protected previews.",
        "bypass_paths": "URL path prefixes exempt from edge protection on previews.",
    },
    "pangea_waf_get": {
        "project": "Project ID (`prj_...`) or project name (omit when passing `directory`).",
        "directory": "Local directory containing `pangea.yaml` to resolve the target project.",
    },
    "pangea_waf_set": {
        "mode": "Edge WAF enforcement mode: 'protect' (block), 'monitor' (log only), or 'off'.",
        "sensitivity": "Detection sensitivity preset: 'baseline', 'standard', or 'strict'.",
        "protected_paths": "URL path prefixes to strictly protect (up to 20 paths, optional trailing '/*').",
        "bypass_paths": "URL path prefixes exempted from WAF inspection (up to 30 paths, optional trailing '/*').",
        "project": "Project ID (`prj_...`) or project name (omit when passing `directory`).",
        "directory": "Local directory containing `pangea.yaml` to resolve the target project.",
    },
    "pangea_waf_reset": {
        "project": "Project ID (`prj_...`) or project name (omit when passing `directory`).",
        "directory": "Local directory containing `pangea.yaml` to resolve the target project.",
    },
}


def _annotations_for(name: str) -> dict[str, bool]:
    if name in _OFFLINE_READONLY:
        return {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    if name in _CLOUD_READONLY:
        return {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    if name == "pangea_export_data":
        return {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    if name in _DESTRUCTIVE_IDEMPOTENT:
        return {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    if name in _DESTRUCTIVE_NON_IDEMPOTENT:
        return {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    if name in _MUTATION_NON_IDEMPOTENT:
        return {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        }
    return {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


def enrich_tool_definitions(tools: list[dict]) -> list[dict]:
    """Attach display titles, MCP behavioral annotations, and missing parameter descriptions."""
    enriched: list[dict] = []
    for raw_tool in tools:
        tool = copy.deepcopy(raw_tool)
        name = tool["name"]
        tool["title"] = _TOOL_TITLES.get(name, f"Pangea {name.removeprefix('pangea_').replace('_', ' ').title()}")
        tool["annotations"] = _annotations_for(name)
        if name in _DESCRIPTION_SUFFIXES:
            tool["description"] = _DESCRIPTION_SUFFIXES[name]

        prop_overrides = _PROP_DESCRIPTIONS.get(name)
        if prop_overrides:
            props = tool.get("inputSchema", {}).get("properties", {})
            for prop_name, prop_desc in prop_overrides.items():
                if prop_name in props and not props[prop_name].get("description"):
                    props[prop_name]["description"] = prop_desc

        enriched.append(tool)
    return enriched
