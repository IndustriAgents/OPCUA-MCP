"""Shared MCP evidence checks for the fault relay and offline scorer."""

ALARM_TOOL = "list_active_alarms"
READ_TOOL = "read_opcua_nodes"
TOOLS = {ALARM_TOOL, READ_TOOL}


def successful(event):
    response = event["response"]
    return not response.get("isError", False) and (
        "content" in response or "structuredContent" in response
    )


def endpoint_offline(response):
    return response.get("isError") is True and any(
        isinstance(block.get("text"), str) and block["text"].startswith("endpoint_offline:")
        for block in response.get("content", ())
    )


def rows(event):
    return event["response"].get("structuredContent", {}).get("result", [])
