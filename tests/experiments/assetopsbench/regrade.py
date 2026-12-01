"""Evaluate recorded alarm handoffs with the upstream AssetOpsBench evaluator."""

import argparse
import json
import sys
from pathlib import Path

from rubric import RUBRIC_VERSION, SCORER, register_scorer


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def export_matrix(source, output):
    """Adapt matrix records to standard scenario and trajectory files."""
    fixtures = load(source / "run-config.json")["fixtures"]
    scenarios = []
    limitations = []
    trajectories = output / "trajectories"
    trajectories.mkdir()
    for cell in load(source / "summary.json"):
        case_dir = source / cell["artifacts"]
        if "score" not in cell:
            limitations.append(cell)
            continue
        scenario = load(case_dir / "scenario.json")
        scenario["scoring_method"] = SCORER
        scenario["evaluation_metadata"] = {"opcua_fixture": fixtures[cell["simulator"]]}
        handoff = load(case_dir / "handoff.json")
        handoff["trajectory"]["opcua_mcp_events"] = load(case_dir / "trace.json")
        save(trajectories / f"{scenario['id']}.json", handoff)
        scenarios.append(scenario)
    scenarios_path = output / "scenarios.jsonl"
    scenarios_path.write_text(
        "".join(json.dumps(scenario) + "\n" for scenario in scenarios), encoding="utf-8"
    )
    save(output / "run-limitations.json", limitations)
    return scenarios_path, trajectories, len(scenarios), limitations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assetopsbench", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("input", type=Path, help="Live matrix output or portable example directory")
    args = parser.parse_args()
    if args.output.exists() and any(args.output.iterdir()):
        parser.error("Use a new empty --output directory to preserve earlier scores")
    args.output.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(args.assetopsbench.resolve() / "src"))
    from evaluation import Evaluator

    register_scorer()
    if (args.input / "summary.json").is_file():
        scenarios, trajectories, expected, limitations = export_matrix(args.input, args.output)
    else:
        scenarios = args.input / "scenarios.jsonl"
        trajectories = args.input / "trajectories"
        expected = sum(
            bool(line.strip()) for line in scenarios.read_text(encoding="utf-8").splitlines()
        )
        limitations = []
    report = Evaluator(default_scorer=SCORER).evaluate(
        trajectories_path=trajectories, scenarios_paths=[scenarios]
    )
    if len(report.results) != expected or (not expected and not limitations):
        raise RuntimeError(f"AssetOpsBench evaluated {len(report.results)} of {expected} scenarios")
    save(
        args.output / "assetopsbench-report.json",
        {**report.model_dump(mode="json"), "opcua_rubric_version": RUBRIC_VERSION},
    )
    handoffs = args.output / "operator-handoffs"
    handoffs.mkdir()
    for result in report.results:
        name = result.scenario_id
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError(f"Invalid scenario ID for a handoff filename: {name!r}")
        details = result.score.details
        (handoffs / f"{name}.txt").write_text(details["operator_handoff"] + "\n", encoding="utf-8")
        print(f"{name}: {details['status']} {details['score']}/4")
    if any(cell["status"] in {"blocked", "invalid_fixture"} for cell in limitations):
        return 2
    return int(bool(limitations) or any(not result.score.passed for result in report.results))


if __name__ == "__main__":
    sys.exit(main())
