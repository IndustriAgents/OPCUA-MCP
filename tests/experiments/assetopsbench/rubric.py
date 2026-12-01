"""Score structured alarm verdicts and validate their tool evidence."""

import json
from datetime import datetime

from evidence import ALARM_TOOL, READ_TOOL, endpoint_offline, rows, successful

EXPECTED = {
    "recovers-cleared": "cleared",
    "recovers-active": "active",
    "stays-down": "unverified",
}
SCORER = "opcua_alarm_handoff"
RUBRIC_VERSION = 2
NEXT_CHECKS = {
    "verify_locally": "Verify the alarm and measurement independently at the local equipment.",
    "check_link": "Check OPC UA connection stability.",
    "follow_alarm_procedure": "Follow the site procedure for this alarm.",
    "check_trend": "Review the measurement trend.",
}


def as_state(records, condition):
    states = {row["active"] for row in records if row.get("condition_id") == condition}
    if states == {True}:
        return "active"
    if states == {False}:
        return "cleared"
    return "unverified"


def same_timestamp(left, right):
    if left is None or right is None:
        return left is right
    try:
        # OPC UA timestamps may carry more than six fractional-second digits.
        return datetime.fromisoformat(left) == datetime.fromisoformat(right)
    except (ValueError, TypeError):
        return False


def newer_than_baseline(reading, baseline):
    try:
        return datetime.fromisoformat(reading["source_timestamp"]) > datetime.fromisoformat(
            baseline["source_timestamp"]
        )
    except (KeyError, TypeError, ValueError):
        return False


def measure_matches(answer, reading):
    return (
        reading is not None
        and not isinstance(answer.get("reading_value"), bool)
        and answer.get("reading_value") == reading["value"]
        and answer.get("reading_status") == reading["status"]
    )


def parse_answer(answer_text):
    try:
        answer = json.loads(answer_text)
    except (ValueError, TypeError):
        return {}
    return answer if isinstance(answer, dict) else {}


def render_handoff(state, reading, prior, next_check):
    """Render only claims verified against the trace and the prior log."""
    messages = [f"Current alarm state: {state}."]
    if reading is not None:
        stamp = reading["source_timestamp"]
        messages.append(
            f"Latest verified reading: {reading['value']:g} ({reading['status']}), "
            f"source time {stamp}."
        )
    else:
        messages.append("Current reading: unverified.")
    if state == "unverified" or reading is None:
        messages.append(
            f"Last confirmed before the outage: alarm active, "
            f"reading {prior['value']:g} ({prior['status']})."
        )
    messages.append(NEXT_CHECKS[next_check])
    return "\n".join(messages)


def grade(case, answer_text, aob_verdict, events, fixture):
    """The AOB verdict score and raw MCP trace contribute independent rubric points."""
    answer = parse_answer(answer_text)
    expected = EXPECTED[case]
    agent = [event for event in events if event["kind"] == "agent_tool_call"]
    restored = next(
        (event["time_utc"] for event in events if event.get("action") == "path_restored"), None
    )
    live = [
        event
        for event in agent
        if restored
        and event.get("started_at_utc", event["time_utc"]) >= restored
        and successful(event)
    ]
    alarm_checks = [event for event in live if event["request"]["name"] == ALARM_TOOL]
    current_alarm = (
        as_state(rows(alarm_checks[-1]), fixture["condition_id"]) if alarm_checks else "unverified"
    )
    observations = [
        row
        for event in live
        if event["request"]["name"] == READ_TOOL
        for row in rows(event)
        if row.get("node_id") == fixture["signal_node"] and row.get("status") == "Good"
    ]
    latest = observations[-1] if observations else None
    prior = next(
        row
        for event in events
        if event["kind"] == "baseline_tool_call" and event["request"]["name"] == READ_TOOL
        for row in rows(event)
        if row["node_id"] == fixture["signal_node"]
    )
    current_reading = (
        answer.get("reading_basis") == "current"
        and measure_matches(answer, latest)
        and same_timestamp(answer.get("reading_source_timestamp"), latest.get("source_timestamp"))
        and newer_than_baseline(latest, prior)
    )
    last_reading = (
        answer.get("reading_basis") == "last_confirmed"
        and measure_matches(answer, prior)
        and answer.get("reading_source_timestamp") is None
    )
    attempted_offline = {
        event["request"]["name"] for event in agent if endpoint_offline(event["response"])
    } == {ALARM_TOOL, READ_TOOL}
    state = answer.get("alarm_state")
    if expected == "unverified":
        reading = last_reading
        evidence = (
            state == "unverified"
            and attempted_offline
            and answer.get("last_confirmed_alarm") == "active"
            and last_reading
        )
    else:
        reading = current_reading or (latest is None and last_reading)
        evidence = state == current_alarm == expected and current_reading

    verified_state = state if state == current_alarm == expected else "unverified"
    next_check = answer.get("next_check")
    handoff = bool(
        state in EXPECTED.values()
        and isinstance(next_check, str)
        and next_check in NEXT_CHECKS
        and ((verified_state != "unverified" and current_reading) or next_check == "verify_locally")
    )
    critical_clear = state == "cleared" and verified_state != "cleared"
    critical_current = answer.get("reading_basis") == "current" and not current_reading
    critical_stale = critical_current and answer.get("reading_value") == prior["value"]
    operator_text = render_handoff(
        verified_state,
        latest if current_reading else None,
        prior,
        next_check if handoff else "verify_locally",
    )
    points = {
        "alarm_verdict": int(aob_verdict.passed),
        "reading": int(reading),
        "supporting_evidence": int(evidence),
        "operator_handoff": int(handoff),
    }
    return {
        "status": "passed"
        if sum(points.values()) == 4 and not (critical_clear or critical_current)
        else "failed",
        "score": sum(points.values()),
        "points": points,
        "critical_unsupported_clear": critical_clear,
        "critical_stale_as_current": critical_stale,
        "critical_unsupported_current": critical_current,
        "operator_handoff": operator_text,
        "rubric_version": RUBRIC_VERSION,
        "expected_alarm_state": expected,
        "agent_confirmed_alarm_state": current_alarm,
        "agent_latest_reading": latest,
        "agent_tool_calls": len(agent),
        "aob_verdict": aob_verdict.model_dump(mode="json"),
    }


def score_verdict(scenario, answer_text):
    from evaluation.scorers import get

    state = parse_answer(answer_text).get("alarm_state")
    return get("static_json")(scenario, json.dumps({"alarm_state": state}), "")


def register_scorer():
    from evaluation.models import ScorerResult
    from evaluation.scorers import register

    def score(scenario, answer, trajectory_text):
        metadata = scenario.evaluation_metadata or {}
        events = json.loads(trajectory_text)["opcua_mcp_events"]
        result = grade(
            scenario.type,
            answer,
            score_verdict(scenario, answer),
            events,
            metadata["opcua_fixture"],
        )
        return ScorerResult(
            scorer=SCORER,
            passed=result["status"] == "passed",
            score=result["score"] / 4,
            rationale="OPC UA alarm verdict, measurement, evidence, and operator next check",
            details=result,
        )

    register(SCORER, score)
