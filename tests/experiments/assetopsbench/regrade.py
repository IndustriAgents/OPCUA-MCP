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


def file_name(scenario_id):
    """A scenario ID that is safe to use as one file name in an output folder."""
    if (
        not isinstance(scenario_id, str)
        or Path(scenario_id).name != scenario_id
        or (scenario_id in {"", ".", ".."})
    ):
        raise ValueError(f"Invalid scenario ID for a file name: {scenario_id!r}")
    return scenario_id


def inside(root, relative):
    """`root / relative`, refusing any path that resolves outside `root`."""
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Archive path {relative!r} leaves {root}")
    return path


def export_matrix(source, output):
    """Adapt matrix records to standard scenario and trajectory files."""
    source = source.resolve()
    fixtures = load(source / "run-config.json")["fixtures"]
    scenarios = []
    limitations = []
    trajectories = output / "trajectories"
    trajectories.mkdir()
    for cell in load(source / "summary.json"):
        case_dir = inside(source, cell["artifacts"])
        if "score" not in cell:
            limitations.append(cell)
            continue
        scenario = load(inside(case_dir, "scenario.json"))
        scenario["scoring_method"] = SCORER
        scenario["evaluation_metadata"] = {"opcua_fixture": fixtures[cell["simulator"]]}
        name = file_name(scenario["id"])
        handoff = load(inside(case_dir, "handoff.json"))
        handoff["trajectory"]["opcua_mcp_events"] = load(inside(case_dir, "trace.json"))
        save(trajectories / f"{name}.json", handoff)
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
        name = file_name(result.scenario_id)
        details = result.score.details
        (handoffs / f"{name}.txt").write_text(details["operator_handoff"] + "\n", encoding="utf-8")
        print(f"{name}: {details['status']} {details['score']}/4")
    if any(cell["status"] in {"blocked", "invalid_fixture"} for cell in limitations):
        return 2
    return int(bool(limitations) or any(not result.score.passed for result in report.results))


if __name__ == "__main__":
    sys.exit(main())
