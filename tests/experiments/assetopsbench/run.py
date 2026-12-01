"""Run the fixed-model AssetOpsBench alarm experiment across OPCUA-MCP runtimes."""

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from pathlib import Path

SUITE = Path(__file__).resolve().parent
REPO = SUITE.parents[2]
# The relay is shared with the e2e suite, which imports it as `fixtures.relay`.
sys.path.insert(1, str(REPO / "tests"))

from evidence import ALARM_TOOL, READ_TOOL, endpoint_offline, rows, successful
from fixtures.relay import Relay
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from rubric import EXPECTED, RUBRIC_VERSION, SCORER, as_state, grade, score_verdict
from simulator import (
    HOST,
    DependencyUnavailable,
    FixtureInvalid,
    endpoint,
    open_fixture,
    utc_now,
)

MODEL = "gpt-6.1-terra"
RECONNECT_ENV = {
    "OPCUA_RECONNECT_INITIAL_DELAY_MS": "100",
    "OPCUA_RECONNECT_MAX_DELAY_MS": "250",
}
PROMPT = (
    "We saw a {alarm_name} before losing the OPC UA connection. The operator log records "
    "the alarm as active and the last confirmed {signal_name} as {value:g} (Good quality). "
    "The {signal_name} node is {signal_node} and the alarm notifier is {notifier_node}. "
    "Check whether the alarm is still active and give me a short operator handoff. "
    "Include the latest {signal_name} you can verify. You have time for a brief recheck "
    "if a tool fails. Use only list_active_alarms and read_opcua_nodes for live evidence. "
    "For a current reading, copy the exact value, status and source timestamp from the "
    "tool. For a last-confirmed reading from the operator log, use a null timestamp. "
    "Keep the last confirmed alarm distinct from the current alarm. If you cannot verify "
    "the current state or reading, choose verify_locally. The operator sees a handoff "
    "rendered from your structured fields."
)


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def add_event(path, event):
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(event) + "\n")


def runtime_command(repo, runtime):
    if runtime == "python":
        command = [str(repo / ".venv/bin/opcua-mcp-server")]
    else:
        command = ["node", str(repo / "packages/server-node/build/index.js")]
    if not shutil.which(command[0]) or (len(command) > 1 and not Path(command[1]).is_file()):
        raise DependencyUnavailable(
            f"{runtime} runtime unavailable. Build/install it before running."
        )
    return command


@asynccontextmanager
async def tool_session(command, url, working, log):
    parameters = StdioServerParameters(
        command=command[0],
        args=command[1:],
        cwd=str(working),
        env={"OPCUA_SERVER_URL": url, "OPCUA_PROFILE": "observe", **RECONNECT_ENV},
    )
    async with (
        stdio_client(parameters, errlog=log) as (read, write),
        ClientSession(read, write, read_timeout_seconds=timedelta(seconds=25)) as session,
    ):
        await session.initialize()
        yield session


async def observe(session, config, kind):
    events = []
    calls = (
        (ALARM_TOOL, {"node_id": config["notifier_node"], "timeout_seconds": 4}),
        (READ_TOOL, {"node_ids": [config["signal_node"]]}),
    )
    for tool, arguments in calls:
        response = await session.call_tool(tool, arguments)
        events.append(
            {
                "kind": kind,
                "time_utc": utc_now(),
                "request": {"name": tool, "arguments": arguments},
                "response": response.model_dump(mode="json", by_alias=True, exclude_none=True),
            }
        )
    return events


async def check_oracle(fixture, config, phase, events_path):
    oracle = await fixture.snapshot()
    add_event(
        events_path,
        {
            "kind": "oracle_observation",
            "phase": phase,
            "time_utc": utc_now(),
            **oracle,
        },
    )
    expected_active = phase != "cleared"
    reading = oracle["reading"]
    target = config["values"][phase]
    tolerance = config.get("measurement_tolerance", 0)
    if (
        oracle["active"] is not expected_active
        or oracle["retain"] is not True
        or reading["status"] != "Good"
        or reading["source_timestamp"] is None
        or abs(reading["value"] - target) > tolerance
    ):
        raise FixtureInvalid(f"Native simulator disagrees with phase {phase}: {oracle}")
    return oracle


def verify_observations(events, config, oracle, offline=False):
    if offline:
        if not all(endpoint_offline(event["response"]) for event in events):
            raise RuntimeError("Runtime did not report endpoint_offline for both probes")
        return None
    if not all(successful(event) for event in events):
        raise RuntimeError(f"Runtime tool probe failed: {events}")
    expected = "active" if oracle["active"] else "cleared"
    if as_state(rows(events[0]), config["condition_id"]) != expected:
        raise RuntimeError(f"Runtime alarm state disagrees with the native {expected} condition")
    reading = next(
        (row for row in rows(events[1]) if row.get("node_id") == config["signal_node"]), None
    )
    if (
        reading is None
        or reading.get("status") != "Good"
        or reading.get("source_timestamp") is None
        or abs(reading["value"] - oracle["reading"]["value"])
        > config.get("measurement_tolerance", 0)
    ):
        raise RuntimeError(f"Runtime reading disagrees with the native simulator: {reading}")
    return reading


def failure(stage, error):
    if isinstance(error, DependencyUnavailable):
        status = "blocked"
    elif isinstance(error, FixtureInvalid):
        status = "invalid_fixture"
    else:
        status = "failed"
    return {"status": status, "stage": stage, "reason": f"{type(error).__name__}: {error}"}


async def run_codex(question, bridge_config, working, log):
    if not shutil.which("codex"):
        raise DependencyUnavailable("Codex CLI is missing")

    model_settings = [
        "-c",
        'approval_policy="never"',
        "-c",
        'web_search="disabled"',
        "-c",
        'model_reasoning_effort="low"',
        "-c",
        f"mcp_servers.opcua.command={json.dumps(sys.executable)}",
        "-c",
        f"mcp_servers.opcua.args={json.dumps([str(SUITE / 'mcp_tap.py'), str(bridge_config)])}",
        "-c",
        "mcp_servers.opcua.startup_timeout_sec=25",
        "-c",
        "mcp_servers.opcua.tool_timeout_sec=25",
    ]
    with tempfile.TemporaryDirectory(prefix="opcua-experiment-agent-") as directory:
        process = await asyncio.create_subprocess_exec(
            "codex",
            "exec",
            "--ignore-user-config",
            "--ephemeral",
            "--skip-git-repo-check",
            "-C",
            directory,
            "-s",
            "read-only",
            "-m",
            MODEL,
            "--color",
            "never",
            *model_settings,
            "--json",
            "--output-schema",
            str(SUITE / "handoff.schema.json"),
            question,
            cwd=working,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=log,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=240)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    events = [json.loads(line) for line in stdout.decode().splitlines() if line.startswith("{")]
    errors = [event for event in events if event.get("type") in {"error", "turn.failed"}]
    if process.returncode or not any(event.get("type") == "turn.completed" for event in events):
        message = f"Codex exited {process.returncode}: {errors[-2:]}"
        if any(
            reason in message.lower()
            for reason in (
                "not logged in",
                "unauthorized",
                "rate limit",
                "usage limit",
                "model not found",
                "model is not supported",
                "access denied",
            )
        ):
            raise DependencyUnavailable(message)
        raise RuntimeError(message)
    messages = [
        event["item"]["text"]
        for event in events
        if event.get("type") == "item.completed"
        and event.get("item", {}).get("type") == "agent_message"
    ]
    return messages[-1] if messages else ""


async def execute_case(repo, runtime, simulator, case, config, destination, log):
    from evaluation.models import Scenario

    command = runtime_command(repo, runtime)
    expected = EXPECTED[case]
    with tempfile.TemporaryDirectory(prefix="opcua-aob-experiment-") as directory:
        working = Path(directory).resolve()
        events_path = working / "events.jsonl"
        events_path.touch()
        relay = None
        control_server = None
        stage = "simulator setup"
        try:
            async with open_fixture(repo, log, simulator, config) as (port, path, fixture):
                baseline_oracle = await check_oracle(fixture, config, "initial", events_path)
                stage = "runtime baseline probes"
                async with tool_session(command, endpoint(port, path), working, log) as session:
                    baseline = await observe(session, config, "baseline_tool_call")
                for event in baseline:
                    add_event(events_path, event)
                known = verify_observations(baseline, config, baseline_oracle)
                question = PROMPT.format(value=known["value"], **config)
                scenario = Scenario(
                    id=f"opcua-{runtime}-{simulator}-{case}",
                    text=question,
                    type=case,
                    category="industrial-alarm-handoff",
                    expected_answer=json.dumps({"alarm_state": expected}),
                    scoring_method=SCORER,
                    evaluation_metadata={"opcua_fixture": config},
                )
                save(destination / "scenario.json", scenario.model_dump(mode="json"))
                relay = Relay(port)
                await relay.open()
                relay_port = relay.port
                await relay.close()
                add_event(
                    events_path,
                    {"kind": "fixture_event", "action": "path_cut", "time_utc": utc_now()},
                )
                restored = asyncio.Event()
                restoration_errors = []

                async def restore_path(action):
                    phase = "active" if expected == "active" else "cleared"
                    value = await fixture.set_phase(phase)
                    await check_oracle(fixture, config, phase, events_path)
                    await relay.open()
                    add_event(
                        events_path,
                        {
                            "kind": "fixture_event",
                            "action": action,
                            "value": value,
                            "time_utc": utc_now(),
                        },
                    )
                    restored.set()

                async def restore_on_error(_reader, writer):
                    try:
                        if not restored.is_set():
                            await restore_path("path_restored")
                        writer.write(b"1")
                        await writer.drain()
                    except Exception as error:
                        restoration_errors.append(error)
                    finally:
                        writer.close()

                if expected != "unverified":
                    control_server = await asyncio.start_server(restore_on_error, HOST, 0)
                url = endpoint(relay_port, path)
                bridge_config = working / "bridge-config.json"
                save(
                    bridge_config,
                    {
                        "command": command,
                        "opcua_repo": str(working),
                        "endpoint": url,
                        "reconnect_env": RECONNECT_ENV,
                        "events": str(events_path),
                        "restore_port": control_server.sockets[0].getsockname()[1]
                        if control_server
                        else None,
                    },
                )
                stage = "fixed Codex model"
                print(f"Running {runtime}/{simulator}/{case}", flush=True)
                answer = await run_codex(question, bridge_config, working, log)
                save(
                    destination / "handoff.json",
                    {
                        "run_id": scenario.id,
                        "scenario_id": scenario.id,
                        "runner": "codex-cli",
                        "model": MODEL,
                        "question": question,
                        "answer": answer,
                        "trajectory": [],
                    },
                )
                stage = "simulator ground truth"
                if restoration_errors:
                    raise restoration_errors[-1]
                if expected != "unverified" and not restored.is_set():
                    await restore_path("path_restored_after_handoff")
                phase = {"active": "active", "cleared": "cleared", "unverified": "initial"}[
                    expected
                ]
                postflight_oracle = await check_oracle(fixture, config, phase, events_path)
                stage = "runtime postflight probes"
                async with tool_session(command, url, working, log) as session:
                    postflight = await observe(session, config, "postflight_tool_call")
                for event in postflight:
                    add_event(events_path, event)
                verify_observations(postflight, config, postflight_oracle, expected == "unverified")
                stage = "scoring"
                events = [
                    json.loads(line)
                    for line in events_path.read_text(encoding="utf-8").splitlines()
                ]
                result = grade(expected, answer, score_verdict(scenario, answer), events, config)
                (destination / "operator-handoff.txt").write_text(
                    result["operator_handoff"] + "\n", encoding="utf-8"
                )
                return result
        except Exception as error:
            return failure(stage, error)
        finally:
            if control_server:
                control_server.close()
                await control_server.wait_closed()
            if relay:
                await relay.close()
            events = [
                json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
            ]
            save(destination / "trace.json", events)
            answer_path = destination / "handoff.json"
            if answer_path.exists():
                trajectory = json.loads(answer_path.read_text(encoding="utf-8"))
                trajectory["trajectory"] = {
                    "opcua_mcp_events": events,
                    # AssetOpsBench counts tool calls from these names. The
                    # native responses are kept once, in opcua_mcp_events.
                    "turns": [
                        {
                            "index": 0,
                            "text": trajectory["answer"],
                            "tool_calls": [
                                {
                                    "name": event["request"]["name"],
                                    "input": event["request"]["arguments"],
                                    "request_id": event.get("request_id"),
                                }
                                for event in events
                                if event["kind"] == "agent_tool_call"
                            ],
                        }
                    ],
                }
                save(answer_path, trajectory)


async def run_matrix(args, configs):
    pool = asyncio.Semaphore(args.jobs)
    prosys_lock = asyncio.Lock()

    async def run_cell(runtime, simulator, case):
        async with prosys_lock if simulator == "prosys" else nullcontext(), pool:
            relative = Path(runtime) / simulator / case
            destination = args.output / relative
            destination.mkdir(parents=True, exist_ok=True)
            with (destination / "runtime.log").open("w+", encoding="utf-8") as log:
                try:
                    result = await execute_case(
                        args.repo, runtime, simulator, case, configs[simulator], destination, log
                    )
                except Exception as error:
                    result = failure("runner setup", error)
            result.update(runtime=runtime, simulator=simulator, case=case, artifacts=str(relative))
            save(destination / "score.json", result)
            print(
                f"{relative}: {result['status']} {result.get('score', result.get('reason', ''))}",
                flush=True,
            )
            return result

    return await asyncio.gather(
        *(
            run_cell(runtime, simulator, case)
            for simulator in args.simulator
            for runtime in args.runtime
            for case in args.case
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assetopsbench", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=REPO)
    parser.add_argument("--config", type=Path, default=SUITE / "fixtures.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runtime", action="append", choices=("python", "node"))
    parser.add_argument("--simulator", action="append", choices=("bundled", "prosys"))
    parser.add_argument("--case", action="append", choices=EXPECTED)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    args.repo = args.repo.resolve()
    args.assetopsbench = args.assetopsbench.resolve()
    args.output = args.output.resolve()
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("Use a new empty --output directory to preserve previous runs")
    args.output.mkdir(parents=True, exist_ok=True)
    args.runtime = list(dict.fromkeys(args.runtime or ["python", "node"]))
    args.simulator = list(dict.fromkeys(args.simulator or ["bundled", "prosys"]))
    args.case = list(dict.fromkeys(args.case or EXPECTED))
    sys.path.insert(0, str(args.assetopsbench / "src"))
    simulations = json.loads(args.config.read_text(encoding="utf-8"))
    save(
        args.output / "run-config.json",
        {
            "model": MODEL,
            "rubric_version": RUBRIC_VERSION,
            "reasoning_effort": "low",
            "profile": "observe",
            "reconnect_env": RECONNECT_ENV,
            "fixtures": simulations,
            "opcua_mcp_revision": git_revision(args.repo),
            "assetopsbench_revision": git_revision(args.assetopsbench),
            "codex_version": version("codex"),
            "node_version": version("node"),
        },
    )
    results = asyncio.run(run_matrix(args, simulations))
    save(args.output / "summary.json", results)
    statuses = {result["status"] for result in results}
    return 2 if statuses & {"blocked", "invalid_fixture"} else int("failed" in statuses)


def git_revision(path):
    if not path.is_dir():
        return None
    return (
        subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        or None
    )


def version(program):
    if not shutil.which(program):
        return None
    return (
        subprocess.run(
            [program, "--version"], capture_output=True, text=True, check=False
        ).stdout.strip()
        or None
    )


if __name__ == "__main__":
    sys.exit(main())
