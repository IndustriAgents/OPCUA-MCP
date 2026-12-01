"""Forward stdio MCP to OPCUA-MCP and record the two benchmark tools."""

import json
import os
import socket
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from evidence import TOOLS, endpoint_offline


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def main():
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("OPCUA_")},
        "OPCUA_SERVER_URL": config["endpoint"],
        "OPCUA_PROFILE": "observe",
        **config["reconnect_env"],
    }
    pending = {}
    tool_slot = threading.Semaphore(1)
    restore_requested = False

    with subprocess.Popen(
        config["command"],
        cwd=config["opcua_repo"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as bridge:

        def forward_requests():
            try:
                for line in sys.stdin.buffer:
                    message = json.loads(line)
                    if "id" in message and "method" in message:
                        if message["method"] == "tools/call":
                            tool_slot.acquire()
                        pending[message["id"]] = (message, utc_now())
                    bridge.stdin.write(line)
                    bridge.stdin.flush()
            finally:
                bridge.stdin.close()

        threading.Thread(target=forward_requests, daemon=True).start()
        try:
            with Path(config["events"]).open("a", encoding="utf-8") as events:
                for line in bridge.stdout:
                    message = json.loads(line)
                    request, started = pending.pop(message.get("id"), ({}, None))
                    result = message.get("result", {})
                    if request.get("method") == "tools/list" and "tools" in result:
                        result["tools"] = [
                            tool for tool in result["tools"] if tool["name"] in TOOLS
                        ]
                        line = json.dumps(message).encode() + b"\n"
                    is_tool = request.get("method") == "tools/call"
                    if is_tool:
                        event = {
                            "kind": "agent_tool_call",
                            "request_id": request["id"],
                            "started_at_utc": started,
                            "time_utc": utc_now(),
                            "request": {
                                key: value
                                for key, value in request["params"].items()
                                if key in {"name", "arguments"}
                            },
                            "response": result or message.get("error", {}),
                        }
                        events.write(json.dumps(event) + "\n")
                        events.flush()
                        if (
                            endpoint_offline(result)
                            and not restore_requested
                            and config["restore_port"]
                        ):
                            with socket.create_connection(
                                ("127.0.0.1", config["restore_port"]), timeout=15
                            ) as control:
                                if control.recv(1) != b"1":
                                    raise RuntimeError(
                                        "The recovery fixture did not restore the path"
                                    )
                            restore_requested = True
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                    if is_tool:
                        tool_slot.release()
        finally:
            if bridge.poll() is None:
                bridge.terminate()


if __name__ == "__main__":
    main()
