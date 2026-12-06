"""Purpose: read a task's authorized observations inside an institutional provider via MCP.
Behavior: use a fixed stdio tool, authenticate its signed grant, and issue a private read receipt.
Refs: main_implementation plan.md P09/P13 and api design.md §13.2. Phase: P09/P13.
"""

import argparse
import asyncio
import math
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP

from orca.application.federation import SignedResearchGrant
from orca.infrastructure.federation.provider_research import (
    local_observations,
    verify_provider_scope,
)
from orca.infrastructure.federation.signing import digest, strict_json

TOOL_NAME = "orca.observations.read"


def validate_observations(data: dict[str, Any], signed: SignedResearchGrant) -> None:
    if (
        set(data) != {"schema_version", "operation_id", "unit", "values"}
        or data["schema_version"] != "orca.provider-qualification/1.0"
        or data["operation_id"] != str(signed.grant.task_id)
        or data["unit"] not in {"C", "K"}
        or not isinstance(data["values"], list)
        or not 2 <= len(data["values"]) <= 1000
        or any(type(v) not in {int, float} or not math.isfinite(v) for v in data["values"])
    ):
        raise ValueError("Invalid scoped observation response")


def build_server(directory: Path) -> FastMCP:
    server = FastMCP("ORCA institutional observations", log_level="WARNING")

    @server.tool(name=TOOL_NAME)
    def read_observations(grant: dict[str, Any]) -> dict[str, Any]:
        """Return local observations bound to this provider's verified research grant."""
        try:
            with (directory / "research-mcp.json").open("rb") as handle:
                raw = handle.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError()
            config = strict_json(raw)
            signed = SignedResearchGrant.model_validate(grant)
            verify_provider_scope(signed, config)
            data = local_observations(signed, config, directory / "research-policy.json")
            validate_observations(data, signed)
            return data
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            raise ValueError("Observation access denied") from None

    return server


async def read_via_mcp(
    signed: SignedResearchGrant, directory: Path
) -> tuple[dict[str, Any], dict[str, str]]:
    # The argv, tool and config location belong to the institution. A remote request can
    # supply only its signed grant. stdio_client inherits a limited environment by default.
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "orca.infrastructure.federation.mcp_observations", str(directory.resolve())],
    )
    async with asyncio.timeout(20):
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                peer = await session.initialize()
                listing = await session.list_tools()
                if [t.name for t in listing.tools] != [TOOL_NAME] or listing.nextCursor:
                    raise ValueError("Unexpected institutional MCP tool catalog")
                result = await session.call_tool(
                    TOOL_NAME, {"grant": signed.model_dump(mode="json", exclude_none=True)}
                )
                if result.isError or not isinstance(result.structuredContent, dict):
                    raise ValueError("Institutional MCP tool declined the task")
                observations = result.structuredContent
                validate_observations(observations, signed)
                return observations, {
                    "tool": TOOL_NAME,
                    "transport": "stdio",
                    "protocol_version": str(peer.protocolVersion),
                    "grant_digest": signed.grant_digest,
                    "result_digest": digest(observations),
                }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    build_server(parser.parse_args().directory).run(transport="stdio")
