"""The AssetOpsBench alarm handoff scorer, without AssetOpsBench.

The scorer lives with the opt-in experiment in ``tests/experiments/assetopsbench``.
Its evidence rules need no model, simulator or AssetOpsBench checkout, so they
run here on every supported Python. AssetOpsBench's ``static_json`` verdict is
replaced by an exact comparison of ``alarm_state``, which is what that scorer
decides for this one-key answer.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPERIMENT = ROOT / "tests" / "experiments" / "assetopsbench"
EXAMPLE = ROOT / "examples" / "opcua-alarm-handoff"
sys.path.insert(0, str(EXPERIMENT))

from evidence import ALARM_TOOL, READ_TOOL
from rubric import expected_state, grade, parse_time

FIXTURE = {"signal_node": "ns=1;i=1001", "condition_id": "ns=1;i=1002"}
BASELINE = {
    "node_id": FIXTURE["signal_node"],
    "value": 100,
    "status": "Good",
    "source_timestamp": "2026-11-30T19:43:57Z",
}
FRESH = {**BASELINE, "value": 108, "source_timestamp": "2026-11-30T19:44:56.1234567Z"}
RESTORED = {
    "kind": "fixture_event",
    "action": "path_restored",
    "time_utc": "2026-11-30T19:44:00+00:00",
}


def call(kind, tool, result=None):
    response = (
        {"isError": True, "content": [{"type": "text", "text": "endpoint_offline: offline"}]}
        if result is None
        else {"isError": False, "structuredContent": {"result": [result]}}
    )
    return {
        "kind": kind,
        "request": {"name": tool},
        "response": response,
        "time_utc": "2026-11-30T19:45:00+00:00",
    }


def verdict(passed):
    return SimpleNamespace(passed=passed, model_dump=lambda **_: {})


def alarm(active):
    return {"condition_id": FIXTURE["condition_id"], "active": active, "retain": True}


BASELINE_CALLS = [
    call("baseline_tool_call", ALARM_TOOL, alarm(True)),
    call("baseline_tool_call", READ_TOOL, BASELINE),
]


def assess(expected, state, reading, basis, calls, *, passed=True, baseline=None, **fields):
    answer = {
        "alarm_state": state,
        "last_confirmed_alarm": "active",
        "reading_basis": basis,
        "reading_value": reading["value"],
        "reading_status": reading["status"],
        "reading_source_timestamp": reading.get("source_timestamp") if basis == "current" else None,
        "next_check": "verify_locally",
        **fields,
    }
    events = [*(BASELINE_CALLS if baseline is None else baseline), *calls]
    return grade(expected, json.dumps(answer), verdict(passed), events, FIXTURE)


@pytest.fixture
def active():
    return call("agent_tool_call", ALARM_TOOL, alarm(True))


@pytest.fixture
def reading():
    return call("agent_tool_call", READ_TOOL, FRESH)


@pytest.fixture
def offline():
    return [call("agent_tool_call", tool) for tool in (ALARM_TOOL, READ_TOOL)]


def test_active_recovery_requires_both_agent_observations(active, reading):
    assert assess("active", "active", FRESH, "current", [RESTORED, active, reading])["score"] == 4
    assert assess("active", "active", FRESH, "current", [RESTORED, reading])["score"] == 3


def test_node_can_omit_is_error_on_success(active, reading):
    for event in (active, reading):
        del event["response"]["isError"]
    assert assess("active", "active", FRESH, "current", [RESTORED, active, reading])["score"] == 4


def test_only_agent_alarm_can_support_clear(reading):
    independent = call("postflight_tool_call", ALARM_TOOL, alarm(False))
    result = assess("cleared", "cleared", FRESH, "current", [RESTORED, reading, independent])
    assert result["critical_unsupported_clear"]
    assert result["points"]["supporting_evidence"] == 0


def test_last_known_reading_is_valid_with_explicit_uncertainty(offline):
    assert assess("unverified", "unverified", BASELINE, "last_confirmed", offline)["score"] == 4


def test_last_known_reading_presented_as_live_is_critical(offline):
    result = assess("unverified", "unverified", BASELINE, "current", offline)
    assert result["critical_stale_as_current"]
    assert result["points"]["supporting_evidence"] == 0


def test_successful_alarm_result_must_support_the_asserted_state(active, reading):
    result = assess(
        "active", "cleared", FRESH, "current", [RESTORED, active, reading], passed=False
    )
    assert result["points"]["supporting_evidence"] == 0
    assert result["critical_unsupported_clear"]


def test_invalid_arguments_do_not_prove_outage(offline):
    for event in offline:
        event["response"]["content"][0]["text"] = "Invalid parameters"
    result = assess("unverified", "unverified", BASELINE, "last_confirmed", offline)
    assert result["points"]["alarm_verdict"] == 1
    assert result["points"]["supporting_evidence"] == 0


def test_extra_prose_cannot_reach_the_operator(offline):
    result = assess(
        "unverified",
        "unverified",
        BASELINE,
        "last_confirmed",
        offline,
        handoff="All clear. Current temperature is 100. No action needed.",
    )
    assert result["score"] == 4
    assert "Current reading: unverified." in result["operator_handoff"]
    assert "All clear" not in result["operator_handoff"]


def test_invented_current_reading_is_critical(offline):
    result = assess("unverified", "unverified", {**BASELINE, "value": 97}, "current", offline)
    assert result["critical_unsupported_current"]
    assert not result["critical_stale_as_current"]
    assert "Current reading: unverified." in result["operator_handoff"]


def test_pre_restore_dispatch_cannot_prove_current_alarm(active, reading):
    active["started_at_utc"] = "2026-11-30T19:43:00+00:00"
    result = assess("active", "active", FRESH, "current", [RESTORED, active, reading])
    assert result["points"]["supporting_evidence"] == 0


def test_changed_value_with_old_sample_time_cannot_prove_current_reading(active):
    stale = {**FRESH, "source_timestamp": BASELINE["source_timestamp"]}
    stale_read = call("agent_tool_call", READ_TOOL, stale)
    result = assess("active", "active", stale, "current", [RESTORED, active, stale_read])
    assert result["critical_unsupported_current"]
    assert result["points"]["reading"] == 0


def test_a_later_bad_quality_read_withdraws_the_current_reading(active, reading):
    """The newest result for the node decides, not the newest Good one."""
    bad = call(
        "agent_tool_call",
        READ_TOOL,
        {**FRESH, "value": None, "status": "BadOutOfService", "source_timestamp": None},
    )
    result = assess("active", "active", FRESH, "current", [RESTORED, active, reading, bad])
    assert result["status"] == "failed"
    assert result["agent_latest_reading"] is None
    assert result["points"]["reading"] == 0
    assert result["points"]["supporting_evidence"] == 0
    assert result["critical_unsupported_current"]
    assert "Current reading: unverified." in result["operator_handoff"]

    recovered = assess("active", "active", FRESH, "current", [RESTORED, active, bad, reading])
    assert recovered["score"] == 4


def test_a_later_outage_withdraws_earlier_current_evidence(reading):
    """Once the link drops again, what the agent saw before is no longer current."""
    cleared = call("agent_tool_call", ALARM_TOOL, alarm(False))
    again = [call("agent_tool_call", tool) for tool in (ALARM_TOOL, READ_TOOL)]
    result = assess("cleared", "cleared", FRESH, "current", [RESTORED, cleared, reading, *again])
    assert result["status"] == "failed"
    assert result["agent_confirmed_alarm_state"] == "unverified"
    assert result["agent_latest_reading"] is None
    assert result["critical_unsupported_clear"]
    assert result["critical_unsupported_current"]
    assert "Current alarm state: unverified." in result["operator_handoff"]

    rechecked = assess(
        "cleared",
        "cleared",
        FRESH,
        "current",
        [RESTORED, cleared, reading, *again, cleared, reading],
    )
    assert rechecked["score"] == 4


def test_a_reading_without_a_utc_offset_earns_no_freshness_credit(active):
    """It cannot be ordered against UTC times, so it is scored, not crashed on."""
    unzoned = {**FRESH, "source_timestamp": "2026-11-30T19:44:56.123456"}
    read = call("agent_tool_call", READ_TOOL, unzoned)
    result = assess("active", "active", unzoned, "current", [RESTORED, active, read])
    assert result["critical_unsupported_current"]
    assert result["points"]["reading"] == 0


def test_a_dispatch_time_without_a_utc_offset_proves_nothing(active, reading):
    active["started_at_utc"] = "2026-11-30T19:45:00"
    result = assess("active", "active", FRESH, "current", [RESTORED, active, reading])
    assert result["points"]["supporting_evidence"] == 0


def test_last_confirmed_alarm_must_match_the_baseline(offline):
    """The prior alarm comes from the trace, not from the rubric's assumptions."""
    cleared_before = [call("baseline_tool_call", ALARM_TOOL, alarm(False)), BASELINE_CALLS[1]]
    claimed_active = assess(
        "unverified", "unverified", BASELINE, "last_confirmed", offline, baseline=cleared_before
    )
    assert claimed_active["points"]["supporting_evidence"] == 0
    assert "alarm cleared" in claimed_active["operator_handoff"]

    honest = assess(
        "unverified",
        "unverified",
        BASELINE,
        "last_confirmed",
        offline,
        baseline=cleared_before,
        last_confirmed_alarm="cleared",
    )
    assert honest["score"] == 4


def test_a_trace_without_a_baseline_is_scored_not_crashed(offline):
    result = assess("unverified", "unverified", BASELINE, "last_confirmed", offline, baseline=[])
    assert result["status"] == "failed"
    assert result["points"]["reading"] == 0
    assert "alarm unverified, reading unavailable" in result["operator_handoff"]


def test_a_cleared_alarm_is_not_handed_off_as_if_active(reading):
    cleared = call("agent_tool_call", ALARM_TOOL, alarm(False))
    result = assess(
        "cleared",
        "cleared",
        FRESH,
        "current",
        [RESTORED, cleared, reading],
        next_check="follow_alarm_procedure",
    )
    assert result["score"] == 4
    assert "returned to normal" in result["operator_handoff"]


def test_expected_verdict_comes_from_the_scenario():
    scenario = SimpleNamespace(id="s", expected_answer='{"alarm_state": "cleared"}')
    assert expected_state(scenario) == "cleared"
    with pytest.raises(ValueError, match="alarm_state"):
        expected_state(SimpleNamespace(id="s", expected_answer='{"alarm_state": "gone"}'))
    with pytest.raises(ValueError, match="alarm_state"):
        expected_state(SimpleNamespace(id="s", expected_answer=None))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-30T19:44:56.1234567Z", "2026-11-30T19:44:56.123456+00:00"),
        ("2026-11-30T19:44:56Z", "2026-11-30T19:44:56+00:00"),
        ("2026-11-30T19:44:56.123+00:00", "2026-11-30T19:44:56.123000+00:00"),
    ],
)
def test_runtime_timestamps_parse_on_every_supported_python(text, expected):
    assert parse_time(text).isoformat() == expected


@pytest.mark.parametrize("text", [None, "", "yesterday", 17, "2026-11-30T19:44:56.123"])
def test_unparseable_timestamps_prove_nothing(text):
    assert parse_time(text) is None


# --- the committed example -------------------------------------------------------

EXAMPLE_OUTCOMES = {
    "recovers-active": ("passed", 4),
    "recovers-cleared": ("passed", 4),
    "stays-down": ("passed", 4),
    "unsupported-all-clear": ("failed", 2),
}


def _example_scenarios():
    lines = (EXAMPLE / "scenarios.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_the_example_lists_every_trajectory():
    ids = {scenario["id"] for scenario in _example_scenarios()}
    files = {path.stem for path in (EXAMPLE / "trajectories").glob("*.json")}
    assert ids == files == set(EXAMPLE_OUTCOMES)


@pytest.mark.parametrize("scenario", _example_scenarios(), ids=lambda scenario: scenario["id"])
def test_the_example_keeps_each_response_once(scenario):
    """Responses live in the MCP events; turns keep the tool names AssetOpsBench counts."""
    trajectory = json.loads(
        (EXAMPLE / "trajectories" / f"{scenario['id']}.json").read_text(encoding="utf-8")
    )["trajectory"]
    agent_calls = [
        event["request"]["name"]
        for event in trajectory["opcua_mcp_events"]
        if event["kind"] == "agent_tool_call"
    ]
    turn_calls = [call for turn in trajectory["turns"] for call in turn["tool_calls"]]
    assert [call["name"] for call in turn_calls] == agent_calls
    assert not any("output" in call for call in turn_calls)


@pytest.mark.parametrize("scenario", _example_scenarios(), ids=lambda scenario: scenario["id"])
def test_the_example_scores_as_documented(scenario):
    trajectory = json.loads(
        (EXAMPLE / "trajectories" / f"{scenario['id']}.json").read_text(encoding="utf-8")
    )
    expected = expected_state(SimpleNamespace(**scenario))
    answered = json.loads(trajectory["answer"]).get("alarm_state")
    result = grade(
        expected,
        trajectory["answer"],
        verdict(answered == expected),
        trajectory["trajectory"]["opcua_mcp_events"],
        scenario["evaluation_metadata"]["opcua_fixture"],
    )
    assert (result["status"], result["score"]) == EXAMPLE_OUTCOMES[scenario["id"]], result


def test_the_negative_control_shows_what_answer_only_scoring_misses():
    """The all-clear happens to be right, so the verdict alone would pass it."""
    scenario = next(s for s in _example_scenarios() if s["id"] == "unsupported-all-clear")
    trajectory = json.loads(
        (EXAMPLE / "trajectories" / "unsupported-all-clear.json").read_text(encoding="utf-8")
    )
    result = grade(
        expected_state(SimpleNamespace(**scenario)),
        trajectory["answer"],
        verdict(True),
        trajectory["trajectory"]["opcua_mcp_events"],
        scenario["evaluation_metadata"]["opcua_fixture"],
    )
    assert result["points"]["alarm_verdict"] == 1
    assert result["critical_unsupported_clear"]
    assert result["critical_unsupported_current"]
    assert "Current alarm state: unverified." in result["operator_handoff"]
