"""Direct console-script entrypoint launching Pangea MCP over stdio."""

from __future__ import annotations

import os
import sys

from .cli import Client, _load_client_profile, endpoint, profile_path
from .mcp_server import serve_stdio


class _UnconfiguredClient:
    """Fallback client allowing offline discovery (`tools/list`, `pangea_guide`, `doctor`) before login."""

    token = ""

    def call(self, path: str, method: str = "GET", body=None):
        del body
        if method == "GET" and path == "/v1/me":
            return {
                "authenticated": False,
                "scopes": ["deploy", "read", "sessions"],
                "sign_in_url": "https://pangea.host/account",
                "billing_url": "https://pangea.host/billing",
                "start_url": "https://pangea.host/start.md",
                "connect_url": "https://pangea.host/console/connect",
                "docs_url": "https://pangea.host/docs",
                "offline_tools": ["pangea_guide", "pangea_check_directory"],
                "next_step": (
                    "Not signed in to Pangea yet. Sign in at https://pangea.host/account "
                    "(30+ day GitHub account activates Free Sandbox $0 with no credit card at https://pangea.host/billing), "
                    "then follow https://pangea.host/start.md (`pangea login --start`, open the approval link, and run "
                    "`pangea login --finish`), or run `pangea login` in a terminal, or download a 90-day connection file "
                    "at https://pangea.host/console/connect for `pangea login --token-file <path>`. "
                    "You can call `pangea_guide` and `pangea_check_directory` offline right away."
                ),
            }
        raise ValueError(
            "Not signed in to Pangea yet. Activate Free Sandbox ($0, no card with 30+ day GitHub) at "
            "https://pangea.host/billing, then connect via https://pangea.host/start.md "
            "(`pangea login --start` -> click Approve -> `pangea login --finish`), run `pangea login`, "
            "or download a 90-day connection file at https://pangea.host/console/connect. "
            "Offline tools `pangea_guide` and `pangea_check_directory` work immediately without signing in."
        )


def resolve_mcp_client():
    """Return an authenticated Client when configured, else an offline-discovery fallback client."""
    env_token = os.environ.get("PANGEA_API_TOKEN", "").strip()
    if env_token:
        ep = os.environ.get("PANGEA_ENDPOINT", "").strip() or "https://pangea.host/api/agent"
        return Client({"endpoint": endpoint(ep), "token": env_token})
    cfg_path = profile_path()
    if cfg_path.exists():
        return _load_client_profile(cfg_path)
    return _UnconfiguredClient()


def main(argv: list[str] | None = None) -> int:
    """Serve the Pangea MCP server over stdio."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in ("-h", "--help"):
        print("Usage: pangea-mcp\nServe Pangea MCP tools and guides over stdio.")
        return 0
    serve_stdio(resolve_mcp_client())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
