<!-- mcp-name: io.github.ondinc/pangea-mcp -->

# Pangea Agent Plugin & MCP Server

[![PyPI](https://img.shields.io/pypi/v/pangea-mcp)](https://pypi.org/project/pangea-mcp/)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-io.github.ondinc%2Fpangea--mcp-244e3e)](https://registry.modelcontextprotocol.io/)
[![Glama](https://glama.ai/mcp/servers/ondinc/pangea-mcp/badge)](https://glama.ai/mcp/servers/ondinc/pangea-mcp)

Official agent plugin, skill bundle, and MCP server for **[Pangea](https://pangea.host)** — deploy and manage Dockerfile HTTP apps, background workers, Managed PostgreSQL, Managed Redis, Object Storage (S3), Shared AI (LLM & Speech), Edge WAF, Access Protection, GitHub Actions CI, PR previews, and ephemeral gVisor sandboxes.

Supports **two connection modes**:
1. **Hosted Remote MCP with OAuth 2.1 (`https://pangea.host/mcp`)** — works on desktop, web, mobile, and remote agents with a single browser sign-in. No local Python, `uv`, or CLI installation required.
2. **Local `stdio` MCP (`uvx pangea-mcp`) & `pangea` CLI** — adds local directory preflight (`pangea_check_directory`), source deploys (`pangea_deploy_directory`), PR previews, and `/data` exports.

---

## Install as an AI Agent Plugin

### Google Antigravity (App, CLI, IDE & Mobile)
```bash
agy plugin install https://github.com/ondinc/pangea-mcp
```
Or open the plugin in Antigravity once listed in the Partner Marketplace and click **Add**, then sign in via OAuth 2.1 on first tool use.

### Claude Code / Claude Directory
Add the marketplace or install directly from GitHub:
```text
/plugin marketplace add ondinc/pangea-mcp
/plugin install pangea@pangea-marketplace
```
Or connect the remote MCP server directly:
```bash
claude mcp add --transport http pangea https://pangea.host/mcp
```

### Cursor
Add the remote MCP server in Cursor (`~/.cursor/mcp.json`):
```json
{
  "mcpServers": {
    "pangea": {
      "url": "https://pangea.host/mcp"
    }
  }
}
```

### OpenAI Codex
Uses `.codex-plugin/plugin.json` and `.agents/plugins/marketplace.json` pointing to `https://pangea.host/mcp`.

---

## Standalone Local MCP (`stdio` via PyPI)

If you want local directory deployment tools (`pangea_check_directory`, `pangea_deploy_directory`, `pangea_preview_up`, `pangea_export_data`, `pangea_publish_image`):

```bash
uvx pangea-mcp
```

Configure in any MCP client:
```json
{
  "mcpServers": {
    "pangea": {
      "command": "uvx",
      "args": ["pangea-mcp"]
    }
  }
}
```

First-time auth via non-blocking browser approval:
```bash
curl -fsSL https://pangea.host/install.sh | sh
~/.local/bin/pangea login
```

---

## Included Plugin Components

- **Hosted MCP Server**: `https://pangea.host/mcp` (Streamable HTTP, OAuth 2.1 PKCE `S256` + RFC 7591 DCR + CIMD, 88 cloud tools)
- **Skill**: `skills/pangea/SKILL.md` (cloud operations + local CLI deploy workflow + safety guardrails)
- **Rules**: `rules/AGENTS.md` (secret handling, URL verification, non-destructive retry rules)
- **Manifests**: `.antigravity-plugin/`, `.claude-plugin/`, `.cursor-plugin/`, `.codex-plugin/`, `.mcp.json`, `server.json`

---

## Documentation & Links

- Website: https://pangea.host
- Docs: https://pangea.host/docs
- Agent Quickstart: https://pangea.host/start.md
- Updates: https://pangea.host/updates
- Privacy Policy: https://pangea.host/privacy
- Terms of Service: https://pangea.host/terms
- License: MIT
