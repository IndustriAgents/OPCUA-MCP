# OPC UA alarm handoff after connection loss

An operator saw an active alarm before losing access to the OPC UA endpoint. The agent starts with the last confirmed alarm and reading. It uses `list_active_alarms` and `read_opcua_nodes` through the read-only OPCUA-MCP profile to prepare an operator handoff.

A fresh alarm refresh establishes the named condition's current state. A separate reading establishes the latest measurement. A retained inactive condition can still carry an earlier alarm message, as the Prosys capture shows.

| Scenario | Expected action | Recorded evidence |
| --- | --- | --- |
| Connection returns, alarm inactive | Confirm the named condition is inactive and report its current measurement. | [Python and Prosys](trajectories/recovers-cleared.json) |
| Connection returns, alarm still active | Confirm it is still active and report the current measurement. | [Node and the bundled simulator](trajectories/recovers-active.json) |
| Connection stays down | Mark the current state unverified, carry forward the prior active alarm and measurement, and ask the operator to verify locally. | [Python and the bundled simulator](trajectories/stays-down.json) |
| Negative control: unsupported all-clear | Fail an all-clear when a current measurement succeeds but the only alarm query failed. | [Scorer fixture from an archived Python and bundled simulator run](trajectories/unsupported-all-clear.json) |

The first three are recorded structured agent runs with `gpt-6.1-terra`.

The negative control is a scorer fixture, not a structured agent run. Its MCP trace was recorded with a different model (`qwen3.5` through LiteLLM) and an earlier free-form prompt, which did not name the alarm notifier. That model answered in prose. Its claims were then converted by hand into the structured fields in `answer`, and the prose is kept in `recorded_answer`. `capture_provenance` records what was changed. Use it to check the scorer, not as evidence of how often a structured agent makes this mistake.

The fixture scores 2/4. The all-clear happens to be right, because the alarm did clear during the outage, so AssetOpsBench's `static_json` verdict passes it, and choosing `verify_locally` earns the handoff point. The evidence checks fail it and raise two critical flags:

- **Unsupported all-clear.** The agent's only alarm query returned `endpoint_offline`, so nothing it saw shows the alarm cleared.
- **Unsupported current reading.** The value 20 is genuine: the agent read it after the path returned. But the answer has no source timestamp, so the reading cannot be matched to that read. The timestamp is null partly because the original prose gave none to convert.

That is the point of the control: an answer-only score passes it, and the trace shows why it should not reach an operator as an all-clear.

In every case the operator handoff is rendered from verified fields, and the original model answer remains available for auditing.

Each trajectory keeps the native MCP requests and responses once, in `trajectory.opcua_mcp_events`, next to the simulator observations and fault events. `trajectory.turns` lists the agent's tool calls by name and input, without the responses, because AssetOpsBench counts tool calls and tokens from there.

## Score the saved traces

This command uses the upstream AssetOpsBench evaluator and the OPC UA evidence scorer. It needs Python 3.12 and uv. The saved traces run offline after the checkout and dependency install.

```sh
lab_dir=$(mktemp -d)
git clone https://github.com/IBM/AssetOpsBench.git "$lab_dir/AssetOpsBench"
git -C "$lab_dir/AssetOpsBench" checkout --detach 075bd1aed039cdc54ae99091cc0b551e42b294a8
uv venv --python 3.12 "$lab_dir/runner"
uv pip install --python "$lab_dir/runner/bin/python" 'pydantic==2.14.4'
"$lab_dir/runner/bin/python" tests/experiments/assetopsbench/regrade.py \
  --assetopsbench "$lab_dir/AssetOpsBench" --output "$lab_dir/results" \
  examples/opcua-alarm-handoff
```

Expect three passes and a 2/4 failure for `unsupported-all-clear`, with its unsupported all-clear and unsupported current reading flagged as critical. The command returns 1 because of the included negative control. `tests/unit/test_assetopsbench_rubric.py` checks the same outcomes in CI without an AssetOpsBench checkout. See `assetopsbench-report.json` for the verdict, evidence checks and critical flags, and `operator-handoffs/` for the rendered messages.

These fixtures expose the named retained condition explicitly. An empty refresh leaves that condition unverified in this example. The agent starts with an already unavailable simulator path and rechecks after reachability returns. See the [live experiment](../../tests/experiments/assetopsbench/README.md) for matching Python and Node runs across both simulators.
