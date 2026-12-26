# Pangea Safety Rules

- Never read, print, paste, or commit `.token` files, Bearer tokens, OAuth authorization codes, `.env` files, private keys, or API secrets into chat transcripts or Docker build contexts.
- Only report a deployed app URL after `pangea_get_project` (or `pangea view`) confirms `actions.open=true` and `live.status=available`.
- Always pass an explicit `project` name or `prj_...` ID when using the hosted remote MCP server (`https://pangea.host/mcp`). Do not pass local `directory` paths to remote tools.
- Never duplicate a Pangea project to work around a transient error; reuse the existing `prj_...` ID and resume.
- Never disable TLS verification when connecting to Pangea Shared AI endpoints (`PANGEA_AI_CA_PEM`).
