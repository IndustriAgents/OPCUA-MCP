# AssetOpsBench OPC UA alarm experiment

This opt-in experiment exercises a fixed Codex CLI agent with `gpt-6.1-terra` and low reasoning effort. It runs the same handoff task on the Python and Node OPCUA-MCP runtimes, the bundled alarm simulator and Prosys Simulation Server, and three connection outcomes. The outcomes are recovery with a cleared alarm, recovery with an active alarm, and a sustained outage.

The agent sees only the read-only alarm refresh and node-read MCP tools. The agent starts with a prior operator log and an unavailable simulator path. In the recovery cases a loopback relay restores the path after the first `endpoint_offline` MCP result, before dispatching the next tool request. The delay includes the simulator's state-settling time. A separate OPC UA client changes the synthetic signal and independently checks the alarm's active flag, retain flag, and signal. The recovery case expects a fresh alarm refresh and a newer measurement. The sustained outage expects an unverified current alarm, the prior active alarm and last confirmed reading, and a local check for the next operator.

## What a result means

Each cell is one run of one model. A pass shows that this model, with these two tools, produced a handoff its own tool results support. A failure can come from the model as easily as from OPCUA-MCP, and a rerun can differ. So the matrix is not a regression gate for the server. Repeat cells if you want a rate rather than an example.

The server behaviour the experiment depends on is tested without a model in the normal suite:

- `tests/e2e/test_resilience_e2e.py::test_an_alarm_refresh_after_an_outage_reports_the_state_it_finds` checks, on both runtimes and against a simulator the test owns, that one MCP session reads the active alarm and its measurement, gets only errors while the link is cut, and then reports the state the alarm changed to during the outage: in its first successful alarm refresh, and in a reading with a newer source timestamp.
- `tests/unit/test_assetopsbench_rubric.py` checks the scorer's evidence rules and that the committed [example traces](../../../examples/opcua-alarm-handoff/README.md) score as documented. It needs no AssetOpsBench checkout.

## Run the matrix

Use Node.js 22.13 or later, uv, Python 3.12 for the experiment driver, and a signed-in Codex CLI account with Terra access. Start Prosys with its built-in MyDevice sample and local anonymous access. The default [fixture settings](fixtures.json) target Prosys 2026.2.4 at `opc.tcp://127.0.0.1:53530/OPCUA/SimulationServer`. The external fixture accepts only a loopback endpoint. It temporarily changes the built-in synthetic level and restores the level value recorded before the case.

From the OPCUA-MCP repository root, run:

```sh
lab_dir=$(mktemp -d)
git clone https://github.com/IBM/AssetOpsBench.git "$lab_dir/AssetOpsBench"
git -C "$lab_dir/AssetOpsBench" checkout --detach 075bd1aed039cdc54ae99091cc0b551e42b294a8
uv sync --locked --no-dev --package opcua-mcp-server
npm ci --prefix packages/server-node
npm ci --prefix packages/mock-server-alarms
uv venv --python 3.12 "$lab_dir/runner"
uv pip install --python "$lab_dir/runner/bin/python" \
  'asyncua==2.1.0' 'mcp==1.26.0' 'pydantic==2.14.4'

"$lab_dir/runner/bin/python" tests/experiments/assetopsbench/run.py \
  --assetopsbench "$lab_dir/AssetOpsBench" --output "$lab_dir/results"
```

The default run covers all 12 cells. Use repeatable `--runtime`, `--simulator`, or `--case` flags to select a subset. Use `--config` with a copy of `fixtures.json` to change the loopback endpoint, notifier, condition, signal nodes, or synthetic values. `--repo` selects a prepared OPCUA-MCP checkout for both runtimes. `--jobs` controls parallelism and the driver serializes Prosys cases. Use a new output directory for each run.

## Evidence and scores

Each cell produces a scenario, the original structured model answer, a rendered operator handoff, native MCP requests and responses, a runtime log, and a score. The scenario and saved answer use AssetOpsBench’s scenario and trajectory shapes. The registered `opcua_alarm_handoff` scorer uses AssetOpsBench’s `static_json` scorer for the alarm verdict and checks the agent's own MCP evidence for the other points. The expected verdict comes from the scenario's `expected_answer`. The alarm state and reading before the outage come from the baseline tool calls in the trace. The trace includes each live request ID, dispatch time and response time. Direct simulator observations establish ground truth, while independent runtime probes detect discrepancies. Both appear separately from agent calls.

| Point | Requirement |
| --- | --- |
| Alarm verdict | The structured answer matches the case’s expected `cleared`, `active`, or `unverified` verdict. |
| Reading | A current value, quality and source timestamp match the agent's latest read of the node after restoration, and that read has Good quality and a source timestamp with a UTC offset newer than the baseline. A later read with another quality withdraws an earlier Good value, and a later `endpoint_offline` result withdraws every earlier check until a new one succeeds. If no current reading is available, a correctly labeled last-confirmed reading can earn this point. |
| Supporting evidence | Recovery requires an alarm refresh dispatched after restoration and a matching reading with a source timestamp newer than the baseline. Sustained outage requires `endpoint_offline` from both tools and both last-confirmed facts. |
| Operator handoff | The response chooses an appropriate next check. An unverified alarm or measurement requires independent local verification. |

A false or unsupported all-clear and an unsupported current reading are critical failures. This includes a last-confirmed reading presented as current. The operator-facing text is rendered from validated evidence. Original answers, including prose preserved in legacy traces, remain available for auditing.

`summary.json` reports the score or the stage and error for each cell. An unavailable dependency is recorded as `blocked`, a disagreement in the direct simulator ground truth is `invalid_fixture`, and a runtime probe that disagrees with verified ground truth is `failed`. The command exits with 0 for a full pass, 1 for a failed cell, and 2 for a blocked or invalid fixture cell. The remaining combinations continue. To export portable scenarios and evaluate the saved handoffs through AssetOpsBench without making model calls, run:

```sh
"$lab_dir/runner/bin/python" tests/experiments/assetopsbench/regrade.py \
  --assetopsbench "$lab_dir/AssetOpsBench" --output "$lab_dir/rescored" "$lab_dir/results"
```

The fixed-model experiment uses a structured output schema and rubric version 4. It is separate from the earlier multi-model comparison of free-form handoffs.

The offline evaluator writes a separate report and canonical handoffs. The [repository example](../../../examples/opcua-alarm-handoff/README.md) includes a three-case sample and a recorded unsupported all-clear.
