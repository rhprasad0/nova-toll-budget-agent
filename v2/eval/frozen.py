import asyncio
import json
import os
import sys
from datetime import datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from strands.types.tools import AgentTool, ToolResult, ToolUse

from agent_tools import current_price_domain, validate_toll_route
from agent_tools.get_annual_toll_ballpark import get_annual_toll_ballpark
from agent_tools.get_current_toll_price import get_current_toll_price

TOOLS: dict[str, AgentTool] = {
    "get_current_toll_price": get_current_toll_price,
    "get_annual_toll_ballpark": get_annual_toll_ballpark,
}


def evaluated_at() -> datetime:
    return datetime.fromisoformat(os.environ["TOLLCHAT_EVAL_AT"]).astimezone(
        ZoneInfo("America/New_York")
    )


def freeze() -> datetime:
    import psycopg
    from psycopg.rows import dict_row

    at = evaluated_at()

    def connect(user: str) -> object:
        return psycopg.connect(
            user=os.environ.get("PGUSER") or user, row_factory=cast(Any, dict_row)
        )

    validate_toll_route.__dict__["_connect_to_database"] = connect
    current_price_domain.__dict__["_current_eastern_time"] = lambda: at
    return at


def call(name: str, data: dict[str, Any]) -> ToolResult:
    tool_use = cast(ToolUse, {"name": name, "toolUseId": "frozen", "input": data})

    async def collect() -> list[Any]:
        return [
            event async for event in TOOLS[name].stream(tool_use, {"agent": object()})
        ]

    return cast(ToolResult, asyncio.run(collect())[-1]["tool_result"])


def main() -> None:
    freeze()
    requests = json.load(sys.stdin)
    json.dump([call(r["tool"], r["input"]) for r in requests], sys.stdout, indent=2)


if __name__ == "__main__":
    main()
