"""Exercise MCP discovery and credential boundaries over a real stdio connection."""

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mcp import Client, StdioServerParameters


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        key = self.headers.get("Authorization")
        if self.path == "/api/state" and key == "Bearer ci-team-example":
            status = 200
            data = {"team": "test-team", "spent": {"money": 30000, "tokens": 15},
                    "config": {"budget_inr": 1, "tokens": 200, "rpm": 4},
                    "traces": [{"id": "t1", "ms": 40, "provider": "groq", "private": "excluded"}],
                    "circuits": {"groq": False}, "prompts": ["Example"], "active": 1, "runs": []}
        elif self.path.startswith("/api/admin/spend?day=") and key == "Bearer ci-admin-example":
            status, data = 200, {"day": self.path.rsplit("=", 1)[1], "teams": [{"team": "recorded-team", "inr": 0.03}]}
        else:
            status, data = 403, {"detail": "Not allowed"}
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def check(port):
    path = str(Path(__file__).with_name("relay_mcp.py").resolve())
    base = {"RELAY_URL": f"http://127.0.0.1:{port}"}

    def launch(**env):
        return Client(StdioServerParameters(command=sys.executable, args=[path], env=base | env),
                      read_timeout_seconds=12)

    async with launch(RELAY_TEAM_KEY="ci-team-example", RELAY_ADMIN_KEY="") as client:
        tools = (await client.list_tools()).tools
        assert len(tools) == 7 and all(tool.annotations.read_only_hint for tool in tools)
        usage = await client.call_tool("get_team_usage")
        assert not usage.is_error and usage.structured_content["team"] == "test-team"
        trace = await client.call_tool("list_recent_traces", {"limit": 1})
        assert not trace.is_error and "excluded" not in str(trace.structured_content)
        assert (await client.call_tool("get_top_spending_teams")).is_error

    async with launch(RELAY_TEAM_KEY="", RELAY_ADMIN_KEY="ci-admin-example") as client:
        result = await client.call_tool("get_top_spending_teams", {"day": "2026-12-26"})
        assert not result.is_error and result.structured_content["teams"][0]["team"] == "recorded-team"
        assert (await client.call_tool("get_team_usage")).is_error
    print("MCP stdio discovery, team usage, metadata filtering and operator-only spending passed.")


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(check(server.server_port))
        finally:
            server.shutdown()
