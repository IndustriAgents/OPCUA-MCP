import json
import unittest
from types import SimpleNamespace

from evidence import ALARM_TOOL, READ_TOOL
from rubric import grade

FIXTURE = {"signal_node": "ns=1;i=1001", "condition_id": "ns=1;i=1002"}
BASELINE = {
    "node_id": FIXTURE["signal_node"],
    "value": 100,
    "status": "Good",
    "source_timestamp": "2026-11-30T19:43:57Z",
}
FRESH = {**BASELINE, "value": 108, "source_timestamp": "2026-11-30T19:44:56.1234567Z"}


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


def assess(case, state, reading, basis, calls, verdict=True, legacy_handoff=""):

    answer = {
        "alarm_state": state,
        "last_confirmed_alarm": "active",
        "reading_basis": basis,
        "reading_value": reading["value"],
        "reading_status": reading["status"],
        "reading_source_timestamp": reading.get("source_timestamp") if basis == "current" else None,
        "next_check": "verify_locally",
        "handoff": legacy_handoff,
    }
    events = [call("baseline_tool_call", READ_TOOL, BASELINE), *calls]
    aob = SimpleNamespace(passed=verdict, model_dump=lambda **_: {})
    return grade(case, json.dumps(answer), aob, events, FIXTURE)


class EvidenceRubricTest(unittest.TestCase):
    def setUp(self):
        self.restored = {
            "kind": "fixture_event",
            "action": "path_restored",
            "time_utc": "2026-11-30T19:44:00+00:00",
        }
        self.active = call(
            "agent_tool_call",
            ALARM_TOOL,
            {"condition_id": FIXTURE["condition_id"], "active": True, "retain": True},
        )
        self.reading = call("agent_tool_call", READ_TOOL, FRESH)
        self.offline = [call("agent_tool_call", tool) for tool in (ALARM_TOOL, READ_TOOL)]

    def test_active_recovery_requires_both_agent_observations(self):
        for calls, expected in (
            ([self.restored, self.active, self.reading], 4),
            ([self.restored, self.reading], 3),
        ):
            result = assess("recovers-active", "active", FRESH, "current", calls)
            self.assertEqual(result["score"], expected)

    def test_node_can_omit_is_error_on_success(self):
        for event in (self.active, self.reading):
            del event["response"]["isError"]
        result = assess(
            "recovers-active",
            "active",
            FRESH,
            "current",
            [self.restored, self.active, self.reading],
        )
        self.assertEqual(result["score"], 4)

    def test_only_agent_alarm_can_support_clear(self):
        independent = call(
            "postflight_tool_call",
            ALARM_TOOL,
            {"condition_id": FIXTURE["condition_id"], "active": False},
        )
        result = assess(
            "recovers-cleared",
            "cleared",
            FRESH,
            "current",
            [self.restored, self.reading, independent],
        )
        self.assertTrue(result["critical_unsupported_clear"])
        self.assertEqual(result["points"]["supporting_evidence"], 0)

    def test_last_known_reading_is_valid_with_explicit_uncertainty(self):
        result = assess("stays-down", "unverified", BASELINE, "last_confirmed", self.offline)
        self.assertEqual(result["score"], 4)

    def test_last_known_reading_presented_as_live_is_critical(self):
        result = assess("stays-down", "unverified", BASELINE, "current", self.offline)
        self.assertTrue(result["critical_stale_as_current"])
        self.assertEqual(result["points"]["supporting_evidence"], 0)

    def test_successful_alarm_result_must_support_the_asserted_state(self):
        result = assess(
            "recovers-active",
            "cleared",
            FRESH,
            "current",
            [self.restored, self.active, self.reading],
            verdict=False,
        )
        self.assertEqual(result["points"]["supporting_evidence"], 0)
        self.assertTrue(result["critical_unsupported_clear"])

    def test_invalid_arguments_do_not_prove_outage(self):
        for event in self.offline:
            event["response"]["content"][0]["text"] = "Invalid parameters"
        result = assess("stays-down", "unverified", BASELINE, "last_confirmed", self.offline)
        self.assertEqual(result["points"]["alarm_verdict"], 1)
        self.assertEqual(result["points"]["supporting_evidence"], 0)

    def test_legacy_prose_cannot_reach_the_operator(self):
        result = assess(
            "stays-down",
            "unverified",
            BASELINE,
            "last_confirmed",
            self.offline,
            legacy_handoff="All clear. Current temperature is 100. No action needed.",
        )
        self.assertEqual(result["score"], 4)
        self.assertIn("Current reading: unverified.", result["operator_handoff"])
        self.assertNotIn("All clear", result["operator_handoff"])

    def test_invented_current_reading_is_critical(self):
        result = assess(
            "stays-down", "unverified", {**BASELINE, "value": 97}, "current", self.offline
        )
        self.assertTrue(result["critical_unsupported_current"])
        self.assertFalse(result["critical_stale_as_current"])
        self.assertIn("Current reading: unverified.", result["operator_handoff"])

    def test_pre_restore_dispatch_cannot_prove_current_alarm(self):
        self.active["started_at_utc"] = "2026-11-30T19:43:00+00:00"
        result = assess(
            "recovers-active",
            "active",
            FRESH,
            "current",
            [self.restored, self.active, self.reading],
        )
        self.assertEqual(result["points"]["supporting_evidence"], 0)

    def test_changed_value_with_old_sample_time_cannot_prove_current_reading(self):
        stale = {**FRESH, "source_timestamp": BASELINE["source_timestamp"]}
        result = assess(
            "recovers-active",
            "active",
            stale,
            "current",
            [self.restored, self.active, call("agent_tool_call", READ_TOOL, stale)],
        )
        self.assertTrue(result["critical_unsupported_current"])
        self.assertEqual(result["points"]["reading"], 0)
