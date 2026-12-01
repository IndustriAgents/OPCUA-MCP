"""Score structured alarm verdicts and validate their tool evidence."""

import json
import re
from datetime import datetime

from evidence import ALARM_TOOL, READ_TOOL, endpoint_offline, rows, successful

# Live experiment cases and the alarm verdict each one expects.
EXPECTED = {
    "recovers-cleared": "cleared",
    "recovers-active": "active",
    "stays-down": "unverified",
}
STATES = frozenset(EXPECTED.values())
SCORER = "opcua_alarm_handoff"
RUBRIC_VERSION = 4
NEXT_CHECKS = {
    "verify_locally": "Verify the alarm and measurement independently at the local equipment.",
    "check_link": "Check OPC UA connection stability.",
    "follow_alarm_procedure": "Follow the site procedure for this alarm.",
    "check_trend": "Review the measurement trend.",
}
# The same choice reads differently once the alarm has returned to normal.
CLEARED_NEXT_CHECKS = {
    "follow_alarm_procedure": "Follow the site procedure for an alarm that has returned to normal.",
}
_FRACTION = re.compile(r"(\.\d{6})\d+")


def parse_time(value):
    """Parse an ISO 8601 timestamp, or return None.

    OPC UA runtimes print a trailing ``Z`` and up to seven fractional digits.
    Python 3.10's ``fromisoformat`` accepts neither, so both are normalized. A
    timestamp without a UTC offset is unusable: it cannot be ordered against the
    runtime's UTC times, so it earns no freshness credit.
    """
    if not isinstance(value, str):
        return None
    text = _FRACTION.sub(r"\1", value.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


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
    parsed_left, parsed_right = parse_time(left), parse_time(right)
    return parsed_left is not None and parsed_left == parsed_right


def newer_than_baseline(reading, baseline):
    if reading is None or baseline is None:
        return False
    current = parse_time(reading.get("source_timestamp"))
    earlier = parse_time(baseline.get("source_timestamp"))
    return current is not None and earlier is not None and current > earlier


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


def expected_state(scenario):
    """The scenario's expected alarm verdict, from its ``expected_answer``."""
    state = parse_answer(scenario.expected_answer).get("alarm_state")
    if state not in STATES:
        raise ValueError(
            f"Scenario {scenario.id!r} needs expected_answer.alarm_state in {sorted(STATES)}"
        )
    return state


def baseline_facts(events, fixture):
    """The alarm state and reading recorded before the outage, when present."""
    baseline = [event for event in events if event["kind"] == "baseline_tool_call"]
    alarm = next(
        (
            as_state(rows(event), fixture["condition_id"])
            for event in baseline
            if event["request"]["name"] == ALARM_TOOL and successful(event)
        ),
        "unverified",
    )
    reading = next(
        (
            row
            for event in baseline
            if event["request"]["name"] == READ_TOOL and successful(event)
            for row in rows(event)
            if row.get("node_id") == fixture["signal_node"]
        ),
        None,
    )
    return alarm, reading


def render_handoff(state, reading, prior_alarm, prior, next_check):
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
        before = f"alarm {prior_alarm}"
        if prior is not None:
            before += f", reading {prior['value']:g} ({prior['status']})"
        else:
            before += ", reading unavailable"
        messages.append(f"Last confirmed before the outage: {before}.")
    texts = CLEARED_NEXT_CHECKS if state == "cleared" else {}
    messages.append(texts.get(next_check, NEXT_CHECKS[next_check]))
    return "\n".join(messages)


def grade(expected, answer_text, aob_verdict, events, fixture):
    """The AOB verdict score and raw MCP trace contribute independent rubric points."""
    if expected not in STATES:
        raise ValueError(f"Expected alarm state must be one of {sorted(STATES)}: {expected!r}")
    answer = parse_answer(answer_text)
    agent = [event for event in events if event["kind"] == "agent_tool_call"]
    restored = next(
        (
            parse_time(event["time_utc"])
            for event in events
            if event.get("action") == "path_restored"
        ),
        None,
    )

    def dispatched_after_restore(event):
        # A call dispatched before restoration cannot prove the current state,
        # even if its response arrived afterwards.
        dispatched = parse_time(event.get("started_at_utc", event["time_utc"]))
        return restored is not None and dispatched is not None and dispatched >= restored

    # A later outage withdraws what the agent saw before it: only checks that
    # succeed after the agent's last endpoint_offline result can be current.
    # Agent calls are recorded in the order their responses arrived.
    last_outage = max(
        (index for index, event in enumerate(agent) if endpoint_offline(event["response"])),
        default=-1,
    )
    live = [
        event
        for index, event in enumerate(agent)
        if index > last_outage and dispatched_after_restore(event) and successful(event)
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
        if row.get("node_id") == fixture["signal_node"]
    ]
    # The newest result decides. An earlier Good value is not current once a
    # later read of the same node came back with another quality.
    latest = observations[-1] if observations and observations[-1].get("status") == "Good" else None
    prior_alarm, prior = baseline_facts(events, fixture)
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
            and prior_alarm != "unverified"
            and answer.get("last_confirmed_alarm") == prior_alarm
            and last_reading
        )
    else:
        reading = current_reading or (latest is None and last_reading)
        evidence = state == current_alarm == expected and current_reading

    verified_state = state if state == current_alarm == expected else "unverified"
    next_check = answer.get("next_check")
    handoff = bool(
        state in STATES
        and isinstance(next_check, str)
        and next_check in NEXT_CHECKS
        and ((verified_state != "unverified" and current_reading) or next_check == "verify_locally")
    )
    critical_clear = state == "cleared" and verified_state != "cleared"
    critical_current = answer.get("reading_basis") == "current" and not current_reading
    critical_stale = (
        critical_current and prior is not None and answer.get("reading_value") == prior["value"]
    )
    operator_text = render_handoff(
        verified_state,
        latest if current_reading else None,
        prior_alarm,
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
        "baseline_alarm_state": prior_alarm,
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
            expected_state(scenario),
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
