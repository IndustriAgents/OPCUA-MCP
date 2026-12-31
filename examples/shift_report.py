"""Print a read-only shift report from the simulated plant.

Start the mock with `uv run --no-sync opcua-mock-server`, then run
`uv run --no-sync python examples/shift_report.py --minutes 5` from the repo root.
Set OPCUA_SERVER_URL to use a different endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def call(session: ClientSession, tool: str, arguments: dict) -> dict:
    result = await session.call_tool(tool, arguments)
    if result.is_error:
        message = " ".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(f"{tool}: {message}")
    if not result.structured_content or "result" not in result.structured_content:
        raise RuntimeError(f"{tool}: missing structured result")
    return result.structured_content


def good_number(record: dict) -> bool:
    value = record.get("value")
    return (
        record.get("status") == "Good"
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


async def report(minutes: int) -> str:
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=minutes)
    params = StdioServerParameters(
        command="opcua-mcp-server",
        env={**os.environ, "OPCUA_PROFILE": "observe"},
    )
    lines = [
        "# Shift report",
        "",
        f"History window (UTC): {start.isoformat()} to {end.isoformat()}",
        "",
        "| Sensor | Current | Status | Min | Max | Mean | Good samples | History |",
        "|---|---:|---|---:|---:|---:|---:|---|",
    ]
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        browse = await call(
            session,
            "browse_opcua_nodes",
            {"browse_path": "/Objects/IndustrialControlSystem/Sensors", "node_class": "Variable"},
        )
        nodes = browse["result"]["nodes"]
        if not nodes:
            return "# Shift report\n\nNo sensors found.\n"
        readings = await call(
            session, "read_opcua_nodes", {"node_ids": [n["node_id"] for n in nodes]}
        )
        current = {r["node_id"]: r for r in readings["result"]}
        for node in nodes:
            node_id = node["node_id"]
            history = await call(
                session,
                "read_opcua_history",
                {"node_id": node_id, "start_time": start.isoformat(), "end_time": end.isoformat()},
            )
            values = [r["value"] for r in history["result"] if good_number(r)]
            stats = (
                [f"{v:.3g}" for v in (min(values), max(values), statistics.mean(values))]
                if values
                else ["—"] * 3
            )
            reading = current.get(node_id, {})
            completeness = history.get("completeness", {})
            coverage = "complete" if completeness.get("complete") is True else "partial/unknown"
            fields = [
                node.get("browse_name", node_id),
                reading.get("value", "—"),
                reading.get("status", "unknown"),
                *stats,
                len(values),
                coverage,
            ]
            lines.append("| " + " | ".join(map(cell, fields)) + " |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--minutes", type=int, default=10, help="history window in minutes (default 10)"
    )
    args = parser.parse_args()
    if not 1 <= args.minutes <= 1440:
        parser.error("--minutes must be between 1 and 1440")
    try:
        print(asyncio.run(report(args.minutes)), end="")
    except Exception as error:
        print(f"Shift report failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
