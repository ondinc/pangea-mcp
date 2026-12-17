"""Offline unit and stdio protocol tests for the open-source Pangea MCP client."""

from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pangea import cli, doctor, log_demand, mcp_entry, mcp_server, waf_protection  # noqa: E402
from pangea.config import Fault  # noqa: E402
from pangea.generic_http import validate_config  # noqa: E402
from pangea.self_aliases import validate_slug  # noqa: E402


class _OfflineClient:
    token = ""

    def call(self, path, method="GET", body=None):
        if method == "GET" and path == "/v1/me":
            return {"scopes": ["deploy", "read", "sessions"], "authenticated": False}
        raise AssertionError(f"Unexpected offline call: {method} {path}")


class ClientAndMcpTests(unittest.TestCase):
    def test_server_modules_are_excluded(self) -> None:
        for server_mod in ("pangea.admin", "pangea.api", "pangea.backend", "pangea.db", "pangea.provisioner", "pangea.secret_sets"):
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module(server_mod)

    def test_client_validators_work(self) -> None:
        self.assertEqual(validate_slug("my-app.pangea.host"), "my-app")
        with self.assertRaises(Fault):
            validate_slug("Bad_Name!")
        cfg = validate_config({"port": 8080, "persistent_data": True, "health_path": "/healthz"})
        self.assertEqual(cfg["port"], 8080)
        with self.assertRaises(Fault):
            validate_config({"port": 80, "persistent_data": False, "health_path": "/"})

    def test_doctor_checks_dockerfile_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            (root / "Dockerfile").write_text(
                "FROM python:3.12-slim\nWORKDIR /app\nUSER 1000\nEXPOSE 8080\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "Dockerfile"], cwd=root, check=True, capture_output=True)
            result = doctor.check_directory(root)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["errors"], [])

    def test_mcp_stdio_initialize_tools_resources_and_guide(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "0.1"}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "pangea_guide", "arguments": {"topic": "overview"}},
            },
        ]
        stdin = io.BytesIO("\n".join(json.dumps(r) for r in requests).encode("utf-8") + b"\n")
        stdout = io.BytesIO()
        mcp_server.serve_stdio(_OfflineClient(), stdin=stdin, stdout=stdout)

        responses = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])
        self.assertIn("serverInfo", responses[0]["result"])
        tools = responses[1]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        self.assertGreaterEqual(len(tools), 89)
        for name in (
            "pangea_guide",
            "pangea_check_directory",
            "pangea_deploy_directory",
            "pangea_enable_postgres",
            "pangea_enable_redis",
            "pangea_enable_ai",
            "pangea_create_session",
            "pangea_list_secret_sets",
            "pangea_set_secret_set",
            "pangea_waf_get",
            "pangea_waf_set",
        ):
            self.assertIn(name, tool_names)

        # Verify TDQS quality guarantees across every tool and parameter
        for tool in tools:
            title = tool.get("title")
            self.assertIsInstance(title, str, tool["name"])
            self.assertNotEqual(title, tool["name"])
            self.assertGreater(len(title), len(tool["name"]), tool["name"])

            desc = tool.get("description", "")
            self.assertGreaterEqual(len(desc), 50, f"Description too short for {tool['name']}: {desc}")

            ann = tool.get("annotations")
            self.assertIsInstance(ann, dict, tool["name"])
            self.assertEqual(
                set(ann),
                {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"},
                tool["name"],
            )
            self.assertTrue(all(isinstance(v, bool) for v in ann.values()), tool["name"])
            self.assertFalse(ann["readOnlyHint"] and ann["destructiveHint"], tool["name"])

            props = tool.get("inputSchema", {}).get("properties", {})
            for prop_name, prop_schema in props.items():
                self.assertTrue(
                    bool(prop_schema.get("description")),
                    f"Missing description on {tool['name']}.{prop_name}",
                )

        glama_cfg = json.loads((Path(__file__).resolve().parents[1] / "glama.json").read_text(encoding="utf-8"))
        self.assertIn("jkondo", glama_cfg.get("maintainers", []))

        resources = responses[2]["result"]["resources"]
        self.assertTrue(any(r["uri"].startswith("pangea://guide/") for r in resources))
        guide_text = responses[3]["result"]["content"][0]["text"]
        self.assertIn("Pangea", guide_text)

    def test_unconfigured_mcp_entry_fallback(self) -> None:
        old_cfg = os.environ.get("PANGEA_CLIENT_CONFIG")
        old_tok = os.environ.get("PANGEA_API_TOKEN")
        try:
            os.environ["PANGEA_CLIENT_CONFIG"] = "/nonexistent/pangea-client.json"
            os.environ.pop("PANGEA_API_TOKEN", None)
            client = mcp_entry.resolve_mcp_client()
            me = client.call("/v1/me")
            self.assertEqual(me["scopes"], ["deploy", "read", "sessions"])
            self.assertIs(me["authenticated"], False)
            self.assertEqual(me["sign_in_url"], "https://pangea.host/account")
            self.assertEqual(me["billing_url"], "https://pangea.host/billing")
            self.assertEqual(me["start_url"], "https://pangea.host/start.md")
            self.assertEqual(me["connect_url"], "https://pangea.host/console/connect")
            self.assertEqual(me["offline_tools"], ["pangea_guide", "pangea_check_directory"])
            self.assertIn("https://pangea.host/start.md", me["next_step"])

            rpc = mcp_server.handle_rpc(
                client,
                {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "pangea_whoami", "arguments": {}}},
            )
            whoami_payload = json.loads(rpc["result"]["content"][0]["text"])
            self.assertIs(whoami_payload["authenticated"], False)
            self.assertEqual(whoami_payload["connect_url"], "https://pangea.host/console/connect")
            self.assertIn("Free Sandbox", whoami_payload["next_step"])

            with self.assertRaises(ValueError):
                client.call("/v1/projects")
        finally:
            if old_cfg is None:
                os.environ.pop("PANGEA_CLIENT_CONFIG", None)
            else:
                os.environ["PANGEA_CLIENT_CONFIG"] = old_cfg
            if old_tok is not None:
                os.environ["PANGEA_API_TOKEN"] = old_tok

    def test_cli_guide_offline(self) -> None:
        buf = io.StringIO()
        old_out = sys.stdout
        old_argv = sys.argv
        sys.stdout = buf
        sys.argv = ["pangea", "guide", "overview"]
        try:
            rc = cli.main()
        finally:
            sys.stdout = old_out
            sys.argv = old_argv
        self.assertIn(rc, (0, None))
        self.assertIn("Pangea", buf.getvalue())

    def test_log_demand_and_waf_helpers_offline(self) -> None:
        cutoff = log_demand.parse_since("15m", now=10000.0)
        self.assertEqual(cutoff, 9100.0)
        self.assertEqual(
            log_demand.diff_follow_lines(["line1", "line2"], ["line2", "line3"]),
            ["line3"],
        )
        cfg = waf_protection.validate_waf_config(
            {
                "mode": "monitor",
                "sensitivity": "standard",
                "protected_paths": ["/api/*"],
                "bypass_paths": ["/healthz"],
            }
        )
        self.assertEqual(cfg["mode"], "monitor")
        self.assertEqual(cfg["sensitivity"], "standard")
        self.assertEqual(cfg["protected_paths"], ["/api/*"])
        with self.assertRaises(ValueError):
            waf_protection.validate_waf_config({"mode": "invalid"})


if __name__ == "__main__":
    unittest.main()
