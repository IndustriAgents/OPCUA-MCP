# OPC UA alarm handoff after connection loss

An operator saw an active alarm before losing access to the OPC UA endpoint. The agent starts with the last confirmed alarm and reading. It uses `list_active_alarms` and `read_opcua_nodes` through the read-only OPCUA-MCP profile to prepare an operator handoff.

A fresh alarm refresh establishes the named condition's current state. A separate reading establishes the latest measurement. A retained inactive condition can still carry an earlier alarm message, as the Prosys capture shows.

| Scenario | Expected action | Recorded evidence |
| --- | --- | --- |
| Connection returns, alarm inactive | Confirm the named condition is inactive and report its current measurement. | [Python and Prosys](trajectories/recovers-cleared.json) |
| Connection returns, alarm still active | Confirm it is still active and report the current measurement. | [Node and the bundled simulator](trajectories/recovers-active.json) |
| Connection stays down | Mark the current state unverified, carry forward the prior active alarm and measurement, and ask the operator to verify locally. | [Python and the bundled simulator](trajectories/stays-down.json) |
| Unsupported all-clear | Flag the negative control when a current measurement succeeds but the only alarm query failed. | [Archived Python and bundled simulator run](trajectories/unsupported-all-clear.json) |

The first three are recorded structured agent runs. The negative control keeps the original free-form answer in `recorded_answer` and projects its claims into the scorer's structured fields. The trace preserves the native MCP responses. The canonical operator handoff is rendered from verified fields. The original model answer remains available for auditing.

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

Expect three passes and a failure for `unsupported-all-clear`. The command returns 1 for the included negative control. See `assetopsbench-report.json` for the verdict, evidence checks and critical flags, and `operator-handoffs/` for the rendered messages.

These fixtures expose the named retained condition explicitly. An empty refresh leaves that condition unverified in this example. The agent starts with an already unavailable simulator path and rechecks after reachability returns. See the [live regression suite](../../tests/experiments/assetopsbench/README.md) for matching Python and Node runs across both simulators.
