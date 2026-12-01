"""Exporting a recorded experiment for AssetOpsBench stays inside its folders.

`regrade.py` reads an archived matrix and writes one trajectory per scenario.
Both the archive's artifact paths and its scenario IDs come from files, so
neither may point outside the folder it belongs to. No AssetOpsBench checkout
is needed: the export runs before the evaluator is imported.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

EXPERIMENT = Path(__file__).resolve().parents[1] / "experiments" / "assetopsbench"
sys.path.insert(0, str(EXPERIMENT))

from regrade import export_matrix, file_name


def _archive(root: Path, artifacts: str, scenario_id: str) -> Path:
    source = root / "archive"
    case = source / "python" / "bundled" / "stays-down"
    case.mkdir(parents=True)
    (source / "run-config.json").write_text(
        json.dumps({"fixtures": {"bundled": {}}}), encoding="utf-8"
    )
    (source / "summary.json").write_text(
        json.dumps([{"simulator": "bundled", "artifacts": artifacts, "score": 4}]),
        encoding="utf-8",
    )
    (case / "scenario.json").write_text(json.dumps({"id": scenario_id}), encoding="utf-8")
    (case / "handoff.json").write_text(json.dumps({"trajectory": {}}), encoding="utf-8")
    (case / "trace.json").write_text("[]", encoding="utf-8")
    return source


def test_a_recorded_matrix_exports_one_trajectory_per_scenario(tmp_path):
    source = _archive(tmp_path, "python/bundled/stays-down", "opcua-python-bundled-stays-down")
    output = tmp_path / "out"
    output.mkdir()
    _, trajectories, count, limitations = export_matrix(source, output)
    assert (count, limitations) == (1, [])
    exported = json.loads(
        (trajectories / "opcua-python-bundled-stays-down.json").read_text(encoding="utf-8")
    )
    assert exported["trajectory"]["opcua_mcp_events"] == []


@pytest.mark.parametrize("scenario_id", ["../escaped", "../../escaped", "a/b", "", "..", 7])
def test_a_scenario_id_cannot_name_a_file_outside_the_output(tmp_path, scenario_id):
    source = _archive(tmp_path, "python/bundled/stays-down", scenario_id)
    output = tmp_path / "out"
    output.mkdir()
    with pytest.raises(ValueError, match="scenario ID"):
        export_matrix(source, output)
    assert not list(tmp_path.glob("**/escaped*"))
    assert not list((output / "trajectories").iterdir())


@pytest.mark.parametrize("artifacts", ["../elsewhere", "/etc"])
def test_an_artifact_path_cannot_leave_the_archive(tmp_path, artifacts):
    (tmp_path / "elsewhere").mkdir()
    source = _archive(tmp_path, artifacts, "opcua-python-bundled-stays-down")
    output = tmp_path / "out"
    output.mkdir()
    with pytest.raises(ValueError, match="leaves"):
        export_matrix(source, output)


def test_handoff_names_use_the_same_check():
    assert file_name("recovers-active") == "recovers-active"
    with pytest.raises(ValueError):
        file_name("../recovers-active")
