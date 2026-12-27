"""Optional read-only Relay MCP server. Start it locally over stdio."""

import math
import os
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field


mcp = MCPServer("Relay", version="1.0.0", subscriptions=False)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
MAX_ROWS = Annotated[int, Field(ge=1, le=50)]


async def relay_get(path, credential, **params):
    base = os.getenv("RELAY_URL", "https://relay.vaditya.in").rstrip("/")
    url = urlsplit(base)
    local = url.hostname in {"127.0.0.1", "localhost", "::1"}
    if not url.hostname or url.username or url.password or url.query or url.fragment or (
        url.scheme != "https" and not (local and url.scheme == "http")
    ):
        raise ToolError("RELAY_URL must use HTTPS or point to a local HTTP fixture.")
    key = os.getenv(credential)
    if not key:
        raise ToolError("Configure " + credential + " in the local MCP process.")
    try:
        async with httpx.AsyncClient(base_url=base, timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await client.get(path, headers={"Authorization": "Bearer " + key}, params=params)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as error:
        raise ToolError("Relay rejected the request (HTTP " + str(error.response.status_code) + ").") from None
    except (httpx.HTTPError, ValueError):
        raise ToolError("Unable to read Relay.") from None


async def team_state():
    return await relay_get("/api/state", "RELAY_TEAM_KEY")


@mcp.tool(annotations=READ_ONLY)
async def get_team_usage() -> dict[str, Any]:
    """Read cumulative usage and configured limits for the authenticated team."""
    state = await team_state()
    config = state["config"]
    spent = state["spent"]
    return {
        "team": state["team"], "spent_inr": int(spent.get("money", 0)) / 1e6,
        "tokens_used": int(spent.get("tokens", 0)), "budget_inr": config["budget_inr"],
        "token_budget": config["tokens"], "requests_per_minute": config["rpm"],
    }


@mcp.tool(annotations=READ_ONLY)
async def get_latency_metrics() -> dict[str, Any]:
    """Report latency percentiles for the team's latest 200 trace records."""
    traces = (await team_state())["traces"]
    timings = sorted(row["ms"] for row in traces)
    return {"samples": len(timings), "window": "latest 200 team traces",
            **{f"p{p}_ms": timings[math.ceil(len(timings) * p / 100) - 1] if timings else None
               for p in (50, 95, 99)}}


@mcp.tool(annotations=READ_ONLY)
async def get_provider_health() -> dict[str, str]:
    """Show routing availability. An allowed route can still have upstream errors."""
    return {provider: "temporarily paused" if paused else "routing allowed"
            for provider, paused in (await team_state())["circuits"].items()}


@mcp.tool(annotations=READ_ONLY)
async def list_recent_traces(limit: MAX_ROWS = 10) -> list[dict[str, Any]]:
    """List safe metadata from the authenticated team's latest requests."""
    fields = ("id", "ts", "provider", "model", "routing_policy", "ms", "status", "tokens", "money", "hit", "fallback")
    return [{field: row[field] for field in fields if field in row} for row in (await team_state())["traces"][:limit]]


@mcp.tool(annotations=READ_ONLY)
async def get_prompt_versions() -> dict[str, Any]:
    """List version numbers and the active version for the authenticated team."""
    state = await team_state()
    return {"active": state["active"], "versions": list(range(1, len(state["prompts"]) + 1))}


@mcp.tool(annotations=READ_ONLY)
async def get_evaluation_results(limit: MAX_ROWS = 5) -> list[dict[str, Any]]:
    """Get aggregate evaluation comparisons for the authenticated team."""
    fields = ("version", "provider", "model", "accuracy", "ms", "money", "completed", "errors", "invalid", "truncated")
    return [{"timestamp": run.get("ts"), "rows": [{field: row[field] for field in fields if field in row}
            for row in run["rows"]]} for run in (await team_state())["runs"][:limit]]


@mcp.tool(annotations=READ_ONLY)
async def get_top_spending_teams(day: str = "yesterday", limit: MAX_ROWS = 10) -> dict[str, Any]:
    """Rank teams by recorded trace spend on a UTC day. Requires the Relay operator key."""
    try:
        selected = (datetime.now(UTC).date() - timedelta(days=1) if day == "yesterday"
                    else date.fromisoformat(day))
    except ValueError:
        raise ToolError("Use yesterday or a date in YYYY-MM-DD format.") from None
    report = await relay_get("/api/admin/spend", "RELAY_ADMIN_KEY", day=selected.isoformat())
    return {**report, "teams": report["teams"][:limit]}


if __name__ == "__main__":
    mcp.run(transport="stdio")
