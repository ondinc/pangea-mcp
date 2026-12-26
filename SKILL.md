---
name: pangea
description: Deploy, inspect, and operate Dockerfile HTTP apps, background workers, Managed PostgreSQL, Managed Redis, Object Storage (S3), Shared AI (LLM & Speech), Edge WAF, Access Protection, GitHub Actions CI, PR previews, and ephemeral gVisor sandboxes on Pangea. Works remotely via hosted OAuth MCP (https://pangea.host/mcp) and locally via the pangea CLI.
---

# Pangea Agent Skill

Follow these instructions when helping a user deploy, inspect, configure, debug, or ask questions about **Pangea** (`https://pangea.host`).

## 1. Safety & Trust Guardrails

- **Never leak secrets or tokens:** Never print, paste, or commit `.token` files, Bearer tokens, OAuth codes, `.env` files, private keys, or API keys into chat logs, Docker build contexts, or `Dockerfile` `ARG`s. Use `pangea_set_secrets` / `pangea secrets set` instead.
- **Never invent live URLs:** Only report an app URL after `pangea_get_project` (or `pangea view`) confirms `actions.open=true`, `live.status=available`, and `publication.open_url`, and verify that URL responds over HTTPS when possible.
- **Verify TLS for Shared AI:** Always verify HTTPS against `PANGEA_AI_CA_PEM`. Never disable TLS verification.
- **Do not duplicate apps on transient errors:** Keep existing `prj_...` IDs and `pangea.yaml`. Resume interrupted deploys rather than creating a second project.

## 2. Hosted Remote MCP (Desktop, Web, Mobile & Remote Agents)

When connected to the hosted Pangea MCP server (`https://pangea.host/mcp`), OAuth 2.1 browser sign-in handles authentication automatically—no local Python, `uv`, or CLI setup is required.

Use the hosted MCP tools directly for all cloud operations:
- **Discovery & guides:** `pangea_guide`, `pangea_whoami`, `pangea_list_projects`, `pangea_usage`
- **Project management & observation:** `pangea_create_project`, `pangea_get_project`, `pangea_get_logs`, `pangea_list_operations`, `pangea_get_operation`, `pangea_stop_project`, `pangea_resume_project`, `pangea_rename_project`, `pangea_delete_project`
- **Configuration & secrets:** `pangea_list_secrets`, `pangea_set_secrets`, `pangea_delete_secrets`, workspace secret sets, `pangea_set_resources`, `pangea_set_autoscaling`, `pangea_set_processes`, `pangea_set_idle_sleep`
- **Managed services & AI:** `pangea_enable_postgres`, `pangea_enable_redis`, `pangea_enable_storage`, `pangea_enable_ai` (LLM & Speech)
- **Domains, security & analytics:** `pangea_set_alias`, `pangea_domain_add`, `pangea_domain_verify`, `pangea_access_set`, `pangea_waf_set`, `pangea_enable_analytics`, `pangea_enable_app_login`
- **CI/CD & sandboxes:** `pangea_register_ci`, `pangea_ci_jobs`, `pangea_create_session`, `pangea_list_sessions`, `pangea_pause_session`, `pangea_resume_session`

On the hosted remote MCP endpoint, always pass an explicit `project` (`prj_...` ID or project name)—never pass `directory`.

## 3. Deploying Local Source Code (Local Shell / CLI)

Local filesystem tools (`pangea_check_directory`, `pangea_deploy_directory`, `pangea_preview_up`, `pangea_export_data`, `pangea_publish_image`) require a local shell:

1. Install if missing:
   `[ -x ~/.local/bin/pangea ] || curl -fsSL https://pangea.host/install.sh | sh`
2. Authenticate via non-blocking browser approval:
   `~/.local/bin/pangea login --start` -> send the clickable `approval_url` (and `user_code`) to the user -> after they click **Approve** and reply `"done"`, run `~/.local/bin/pangea login --finish`.
   (In direct terminals, blocking `~/.local/bin/pangea login` also works.)
3. Preflight and deploy:
   - Check `Dockerfile` (bind `0.0.0.0`, port `1024..65535`, health path `/healthz`, non-root `UID 1000`, read-only rootfs, writable `/tmp`, optional `/data`, clean `.dockerignore`).
   - Run `~/.local/bin/pangea doctor .`.
   - Create/link if needed (`pangea init` or `pangea link --project <prj_id>`).
   - Deploy with `~/.local/bin/pangea deploy . --resume --wait 300`.
   - Confirm live status via `pangea view --directory .` or `pangea_get_project` and report the verified `https://<app>.pangea.host` URL.

## 4. Docs & Plans

- Call `pangea_guide` (or read `pangea://guide/<topic>`) for live capability guides.
- Web references: `https://pangea.host/docs`, `https://pangea.host/llms.txt`, `https://pangea.host/llms-full.txt`, `https://pangea.host/start.md`.
- Free Sandbox ($0) requires a 30+ day GitHub account (no credit card) or a $0 Stripe card check (which also unlocks CI & PR previews).
