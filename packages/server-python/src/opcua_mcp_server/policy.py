"""Deployment policy for the MCP tool catalog and control operations.

Tool visibility is a usability feature; :meth:`ToolPolicy.authorize` is the
security boundary and is called for every invocation before OPC UA is touched.
"""

from __future__ import annotations

import json
import math
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .contract import CONTRACT
from .errors import ApplicationRefusal, message
from .node_ids import namespace_uri_form, resolve_argument_node_ids, resolve_node_id
from .numeric import js_number, json_text, parse_numeric_string

_POLICY_CHECK = CONTRACT["policyCheck"]
#: The writable_subtrees walk's node cap: a rule's default, and the most it may ask for.
DEFAULT_SUBTREE_NODES: int = _POLICY_CHECK["defaultSubtreeNodes"]
MAX_SUBTREE_NODES: int = _POLICY_CHECK["maxSubtreeNodes"]
#: How many nodes deny_read may hide in total, across every entry.
MAX_DENY_NODES: int = _POLICY_CHECK["maxDenyNodes"]
#: OPC UA severities run from 1 to 1000 (Part 9 §5.5.2).
MAX_ALARM_SEVERITY = 1000

PROFILES = ("observe", "operator", "full")
ACCESS_CLASSES = ("read", "monitor", "alarm-action", "control")

#: What the control gate can say, and the one word every surface uses for it:
#: the startup line, ``get_server_status`` and every audit record. Named apart
#: because "control is on" is not one fact — a verified server and a lab
#: override both turn it on, and a reviewer has to be able to tell which did.
CONTROL_GATES = ("secured", "INSECURE-OVERRIDE", "UNVERIFIED-OVERRIDE", "blocked")


def _value(env: Mapping[str, str], name: str) -> str | None:
    raw = env.get(name, "").strip()
    return raw or None


def _boolean(raw: str | None, name: str, fallback: bool) -> bool:
    if raw is None:
        return fallback
    normalized = raw.lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f'{name} must be true or false, got "{raw}"')


def _csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _profile(raw: str | None) -> str:
    normalized = (raw or "observe").lower()
    if normalized in {"read-only", "readonly"}:
        return "observe"
    if normalized not in PROFILES:
        raise ValueError(
            f'Invalid OPCUA_PROFILE: "{raw}". Use one of: observe, read-only, operator, full'
        )
    return normalized


def _not_json(constant: str) -> Any:
    """Refuse ``NaN``, ``Infinity`` and ``-Infinity``, which are not JSON.

    Python's parser accepts them and JavaScript's does not, so a bound of
    ``Infinity`` was a policy file one runtime started with and the other refused.
    """
    raise ValueError(f"{constant} is not valid JSON")


def _load_policy_file(path: str | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=_not_json)
    except Exception as exc:
        raise ValueError(f"Cannot read OPCUA_POLICY_FILE {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"OPCUA_POLICY_FILE {path} must contain a JSON object")
    _check_policy_file(data)
    return data


def _check_policy_file(file: dict[str, Any]) -> None:
    """Refuse a policy file whose fields are the wrong shape, before any is used.

    Every field, whether or not an environment variable overrides it: a broken
    file must not start working-looking the day the override is removed. The
    checks run in one fixed order so a file with two faults reports the same one
    on both runtimes, and ``null`` means "not set" throughout — as it already did
    for ``min`` and ``max``.

    This used to be whatever each runtime's code happened to do with a surprise.
    ``bool("false")`` is True, so ``"allow_insecure_control": "false"`` *enabled*
    insecure control; a ``callable_methods`` entry missing its ids was a
    ``KeyError`` traceback here and the allowlist entry ``undefined|undefined``
    in Node; ``"version": true`` passed because ``True == 1`` (#157).
    ``tests/fixtures/policy-file-validation.json`` pins every rule for both.
    """
    version = file.get("version")
    if version is not None and (
        isinstance(version, bool) or not isinstance(version, (int, float)) or version != 1
    ):
        raise ValueError(f"Unsupported OPC UA policy version {_json(version)}; expected 1")
    profile = file.get("profile")
    if profile is not None and not isinstance(profile, str):
        raise ValueError("OPCUA_POLICY_FILE profile must be a string")
    tools = file.get("allowed_tools")
    if tools is not None and not (
        isinstance(tools, list) and all(isinstance(name, str) for name in tools)
    ):
        raise ValueError("OPCUA_POLICY_FILE allowed_tools must be a list of tool names")
    _require_flag(file, "allow_insecure_control", "allow_insecure_control")
    _require_flag(file, "allow_unverified_server_control", "allow_unverified_server_control")
    _require_flag(file, "allow_out_of_range_writes", "allow_out_of_range_writes")
    # Before `control`, and outside it: deny_read applies under every profile, so
    # a file with no control section at all may still carry one.
    deny = file.get("deny_read")
    if deny is not None and not _entry_list(deny):
        raise ValueError("OPCUA_POLICY_FILE deny_read must be a list of node IDs or browse paths")

    control = file.get("control")
    if control is None:
        return
    if not isinstance(control, dict):
        raise ValueError("OPCUA_POLICY_FILE control must be an object")
    writable = control.get("writable_nodes")
    if writable is not None:
        if not isinstance(writable, list):
            raise ValueError("OPCUA_POLICY_FILE control.writable_nodes must be a list")
        for entry in writable:
            _value_bound(entry)
    methods = control.get("callable_methods")
    if methods is not None:
        if not isinstance(methods, list):
            raise ValueError("OPCUA_POLICY_FILE control.callable_methods must be a list")
        for entry in methods:
            if not (
                isinstance(entry, dict)
                and _non_empty(entry.get("object_id"))
                and _non_empty(entry.get("method_id"))
            ):
                raise ValueError(
                    "A control.callable_methods entry must be an object with a non-empty "
                    "object_id and method_id"
                )
    _require_flag(control, "acknowledge_alarms", "control.acknowledge_alarms")
    subtrees = control.get("writable_subtrees")
    if subtrees is not None:
        if not isinstance(subtrees, list):
            raise ValueError("OPCUA_POLICY_FILE control.writable_subtrees must be a list")
        for entry in subtrees:
            _subtree_rule(entry)
    sources = control.get("alarm_sources")
    if sources is not None and not _entry_list(sources):
        raise ValueError(
            "OPCUA_POLICY_FILE control.alarm_sources must be a list of node IDs or browse paths"
        )
    severity = control.get("alarm_max_severity")
    if severity is not None and _whole_number(severity, 1, MAX_ALARM_SEVERITY) is None:
        raise ValueError(
            "OPCUA_POLICY_FILE control.alarm_max_severity must be a whole number from 1 to "
            f"{MAX_ALARM_SEVERITY}"
        )
    preconditions = control.get("preconditions")
    if preconditions is not None:
        if not isinstance(preconditions, list):
            raise ValueError("OPCUA_POLICY_FILE control.preconditions must be a list")
        for entry in preconditions:
            _precondition(entry)


def _entry_list(value: Any) -> bool:
    """A list of node ids or browse paths: every element a non-empty string."""
    return isinstance(value, list) and all(_non_empty(item) for item in value)


def _finite_number(value: Any) -> bool:
    """A JSON number that is a number: not a boolean, and not past a double's range.

    ``1e400`` parses to infinity here, and an integer literal that long would be
    one in JavaScript; neither is a bound anyone wrote.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _whole_number(value: Any, low: int, high: int) -> int | None:
    """``value`` as an integer within [low, high], or None.

    A whole number written with a fraction (``1000.0``) is that number:
    ``JSON.parse`` cannot tell the two apart, so refusing it here would refuse a
    file the Node runtime accepts.
    """
    if not _finite_number(value) or not float(value).is_integer():
        return None
    number = int(value)
    return number if low <= number <= high else None


def _require_flag(section: dict[str, Any], key: str, name: str) -> None:
    value = section.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"OPCUA_POLICY_FILE {name} must be true or false")


def _non_empty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _json(value: Any) -> str:
    """A value as ``JSON.stringify`` spells it, for a message both runtimes share."""
    return json_text(value)


@dataclass(frozen=True)
class ValueBound:
    """What an allowlisted node may be written, beyond being the right node.

    Node identity was the whole of write authorization, and it is the weakest
    link in the safety story: a model that correctly identified the right
    setpoint and hallucinated ``9999`` instead of ``99.9`` was fully authorized.
    The variant codec range-checks integers and refuses a lossy Int64, but that
    is *type* safety — ``9999`` is a perfectly good Double.

    ``minimum``, ``maximum`` and ``allowed`` are checked by
    :meth:`ToolPolicy.authorize`, before the OPC UA network is touched at all.
    ``max_change`` cannot be: it is a bound on the *move*, so it needs the node's
    current value, and it is enforced in the write path where that read already
    happens.
    """

    minimum: float | None = None
    maximum: float | None = None
    #: The only values this node accepts. Numbers, strings or booleans — a
    #: discrete node is usually the latter two.
    allowed: tuple[Any, ...] | None = None
    #: The largest absolute difference from the node's current value one write
    #: may make.
    max_change: float | None = None

    @property
    def is_empty(self) -> bool:
        return (
            self.minimum is None
            and self.maximum is None
            and self.allowed is None
            and self.max_change is None
        )


_BOUND_KEYS = {"node", "min", "max", "enum", "max_change"}


def _value_bound(entry: Any) -> tuple[str, ValueBound]:
    """One ``writable_nodes`` entry as (node id, bound).

    A bare string stays legal and carries no bound, so every policy file written
    before this existed keeps working and means exactly what it meant.
    """
    if isinstance(entry, str):
        return entry, ValueBound()
    if not isinstance(entry, Mapping):
        # No "got <type>": that named a Python type, which the Node runtime
        # cannot, and the refusal is shared.
        raise ValueError("writable_nodes entry must be a node id or an object")
    unknown = set(entry) - _BOUND_KEYS
    if unknown:
        # Loud, because the failure it prevents is silent: an operator who writes
        # "minimum" instead of "min" believes a bound is in force and none is.
        raise ValueError(
            f"Unknown key in a writable_nodes entry: {sorted(unknown)[0]}. "
            f"Use one of: {', '.join(sorted(_BOUND_KEYS))}"
        )
    node = entry.get("node")
    if not isinstance(node, str) or not node.strip():
        raise ValueError("A writable_nodes entry must name a node")
    return node, _bound_of(entry, f'writable_nodes entry "{node}"')


def _bound_of(entry: Mapping[str, Any], label: str) -> ValueBound:
    """The ``min``/``max``/``enum``/``max_change`` keys of one entry, checked.

    Shared by a writable_nodes entry and a writable_subtrees rule, which bound a
    value the same way and differ only in what names the entry in a refusal.
    """
    bound = ValueBound(
        minimum=_bound_number(entry, "min", label),
        maximum=_bound_number(entry, "max", label),
        allowed=_bound_enum(entry, label),
        max_change=_bound_number(entry, "max_change", label),
    )
    if bound.minimum is not None and bound.maximum is not None and bound.minimum > bound.maximum:
        raise ValueError(f"{label} has min above max")
    if bound.max_change is not None and bound.max_change < 0:
        raise ValueError(f"{label} has a negative max_change")
    return bound


def _bound_number(entry: Mapping[str, Any], key: str, label: str) -> float | None:
    value = entry.get(key)
    if value is None:
        return None
    # Finite as well: `1e400` parses to infinity, which is not a bound anyone wrote.
    if not _finite_number(value):
        raise ValueError(f"{label} has a non-numeric {key}")
    return float(value)


def _bound_enum(entry: Mapping[str, Any], label: str) -> tuple[Any, ...] | None:
    values = entry.get("enum")
    if values is None:
        return None
    if not isinstance(values, list) or not values:
        raise ValueError(f"{label} has an empty or non-list enum")
    return tuple(values)


@dataclass(frozen=True)
class SubtreeRule:
    """One ``control.writable_subtrees`` rule: every matching Variable under a root.

    An allowlist that names each node is what an operator can review, and on a
    line with two hundred identical tags it is also what nobody keeps up to date.
    A rule says "the AnalogItems under Line1, between 0 and 100", and is expanded
    against the server on every session (``policy_resolution.py``) — never by
    subtype, never past ``max_nodes``, and to nothing at all when it would match
    more than that, so a root written one level too high cannot quietly allow a
    plant.
    """

    root: str
    #: A node id; only Variables whose HasTypeDefinition is exactly this match.
    #: None matches every Variable under the root.
    type_definition: str | None
    max_nodes: int
    bound: ValueBound


_SUBTREE_KEYS = {"root", "type_definition", "max_nodes", "min", "max", "enum", "max_change"}


def _subtree_rule(entry: Any) -> SubtreeRule:
    """One ``writable_subtrees`` entry, checked in the order the shared table pins."""
    if not isinstance(entry, Mapping):
        raise ValueError("A control.writable_subtrees entry must be an object")
    unknown = set(entry) - _SUBTREE_KEYS
    if unknown:
        raise ValueError(
            f"Unknown key in a writable_subtrees entry: {sorted(unknown)[0]}. "
            f"Use one of: {', '.join(sorted(_SUBTREE_KEYS))}"
        )
    root = entry.get("root")
    if not _non_empty(root):
        raise ValueError("A control.writable_subtrees entry must name a root")
    label = f'writable_subtrees entry "{root}"'
    type_definition = entry.get("type_definition")
    if type_definition is not None and not _non_empty(type_definition):
        raise ValueError(f"{label} has an empty or non-string type_definition")
    max_nodes = entry.get("max_nodes")
    nodes = DEFAULT_SUBTREE_NODES
    if max_nodes is not None:
        checked = _whole_number(max_nodes, 1, MAX_SUBTREE_NODES)
        if checked is None:
            raise ValueError(f"{label} has max_nodes outside 1 to {MAX_SUBTREE_NODES}")
        nodes = checked
    return SubtreeRule(
        root=root,
        type_definition=type_definition,
        max_nodes=nodes,
        bound=_bound_of(entry, label),
    )


@dataclass(frozen=True)
class Precondition:
    """One ``control.preconditions`` rule: an interlock the policy ties to targets.

    "Only write the setpoint while the permit is set" is a rule every plant has
    and no allowlist can say: the permit is a different node, and its state is a
    reading, not configuration. Each requirement is checked against a fresh Read
    right before the guarded write or call is sent (``policy_check.py``).
    """

    targets: tuple[str, ...]
    #: (object_id, method_id) pairs, as written.
    methods: tuple[tuple[str, str], ...]
    #: Each ``{"node", and one of "equals" | "in" | "min"/"max"}``, with the
    #: keys that were null dropped.
    require: tuple[Mapping[str, Any], ...]
    description: str | None = None


_PRECONDITION_KEYS = {"targets", "methods", "require", "description"}
_REQUIREMENT_KEYS = {"node", "equals", "in", "min", "max"}


def _scalar(value: Any) -> bool:
    """A value a requirement may compare with: a string, a finite number or a boolean."""
    return isinstance(value, (str, bool)) or _finite_number(value)


def _precondition(entry: Any) -> Precondition:
    """One ``preconditions`` entry, checked in the order the shared table pins."""
    if not isinstance(entry, Mapping):
        raise ValueError("A control.preconditions entry must be an object")
    unknown = set(entry) - _PRECONDITION_KEYS
    if unknown:
        raise ValueError(
            f"Unknown key in a control.preconditions entry: {sorted(unknown)[0]}. "
            f"Use one of: {', '.join(sorted(_PRECONDITION_KEYS))}"
        )
    targets = entry.get("targets")
    if targets is not None and not _entry_list(targets):
        raise ValueError(
            "A control.preconditions entry's targets must be a list of node IDs or browse paths"
        )
    methods = entry.get("methods")
    if methods is not None and not (
        isinstance(methods, list)
        and all(
            isinstance(item, Mapping)
            and _non_empty(item.get("object_id"))
            and _non_empty(item.get("method_id"))
            for item in methods
        )
    ):
        raise ValueError(
            "A control.preconditions entry's methods must be a list of objects with a "
            "non-empty object_id and method_id"
        )
    if not targets and not methods:
        raise ValueError("A control.preconditions entry must name at least one target or method")
    require = entry.get("require")
    if not isinstance(require, list) or not require:
        raise ValueError("A control.preconditions entry must have a non-empty require list")
    description = entry.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError("A control.preconditions entry's description must be a string")
    return Precondition(
        targets=tuple(targets or ()),
        methods=tuple((item["object_id"], item["method_id"]) for item in methods or ()),
        require=tuple(_requirement(item) for item in require),
        description=description,
    )


def _requirement(item: Any) -> Mapping[str, Any]:
    """One requirement of a precondition, checked; the keys that were null dropped."""
    if not isinstance(item, Mapping):
        raise ValueError("A precondition requirement must be an object")
    unknown = set(item) - _REQUIREMENT_KEYS
    if unknown:
        raise ValueError(
            f"Unknown key in a precondition requirement: {sorted(unknown)[0]}. "
            f"Use one of: {', '.join(sorted(_REQUIREMENT_KEYS))}"
        )
    node = item.get("node")
    if not _non_empty(node):
        raise ValueError("A precondition requirement must name a node")
    label = f'Precondition requirement on "{node}"'
    kinds = [
        item.get("equals") is not None,
        item.get("in") is not None,
        item.get("min") is not None or item.get("max") is not None,
    ]
    if sum(kinds) != 1:
        raise ValueError(f"{label} must have exactly one of equals, in, or min/max")
    if item.get("equals") is not None and not _scalar(item["equals"]):
        raise ValueError(f"{label} has an equals that is not a string, number or boolean")
    candidates = item.get("in")
    if candidates is not None and not (
        isinstance(candidates, list) and candidates and all(_scalar(value) for value in candidates)
    ):
        raise ValueError(
            f"{label} has an in that is not a non-empty list of strings, numbers or booleans"
        )
    for key in ("min", "max"):
        if item.get(key) is not None and not _finite_number(item[key]):
            raise ValueError(f"{label} has a non-numeric {key}")
    if item.get("min") is not None and item.get("max") is not None and item["min"] > item["max"]:
        raise ValueError(f"{label} has min above max")
    return MappingProxyType({key: value for key, value in item.items() if value is not None})


@dataclass(frozen=True)
class ServerIdentity:
    """What this process can prove about the other end of the channel (#134).

    Two properties that used to be one boolean. *Secured* means the traffic is
    signed (and, under SignAndEncrypt, encrypted): nobody can read or forge it in
    transit. *Authenticated* means the peer has been shown to be the intended
    server. The control gate used to check the first while its safety meaning
    needs the second — both client libraries encrypt happily to whatever
    certificate the endpoint presents, so an attacker who can answer for the
    endpoint gets an encrypted channel, and with it the control tools.

    Derived from configuration alone, and that is sound rather than optimistic: a
    pinned certificate (``OPCUA_SERVER_CERT``) is the key the client encrypts the
    handshake to, so a server without the matching private key cannot complete
    it, and a pin outside its validity window refuses to connect at all (see
    ``security.pinned_certificate_problem``). Whenever there is a session, a pin
    means the peer is the pinned server.

    ``server_identity`` in ``policy.ts`` is the other half, and
    ``tests/fixtures/control-gate.json`` holds both to the same answers.
    """

    #: A SecurityPolicy other than None: mode Sign or SignAndEncrypt.
    channel_secured: bool
    server_authenticated: bool
    #: ``pin``, ``trust-store`` or ``none``. Connections enforce configured
    #: authentication before a live session can carry control.
    authentication_method: str


def server_identity(env: Mapping[str, str]) -> ServerIdentity:
    """The channel's identity guarantees, from the security variables."""
    secured = (_value(env, "OPCUA_SECURITY_POLICY") or "None").lower() != "none"
    # `secured and`: a pin on an unsecured channel is refused at startup by
    # security.py, but this must not read it as authentication if it ever gets
    # here — with no channel security the server presents no certificate at all.
    pinned = secured and _value(env, "OPCUA_SERVER_CERT") is not None
    trusted = secured and _value(env, "OPCUA_SERVER_TRUST_STORE") is not None
    return ServerIdentity(
        channel_secured=secured,
        server_authenticated=pinned or trusted,
        authentication_method="pin" if pinned else "trust-store" if trusted else "none",
    )


@dataclass(frozen=True)
class PolicyConfig:
    profile: str
    allowed_tools: frozenset[str] | None
    writable_nodes: frozenset[str]
    #: Per-node value bounds, keyed by the allowlist entry exactly as written.
    #: Resolved against the live NamespaceArray at check time, the same way the
    #: identity allowlist is, so an ``nsu=`` entry follows a renumbered server.
    value_bounds: Mapping[str, ValueBound]
    callable_methods: frozenset[str]
    acknowledge_alarms: bool
    #: Control over a channel with no security at all (SecurityPolicy None).
    allow_insecure_control: bool
    #: Control over a secured channel to a server whose identity is unverified.
    #: Deliberately not folded into ``allow_insecure_control``: encryption and
    #: peer authentication are independent properties, and an operator who
    #: accepted the one for a lab has not thereby accepted the other.
    allow_unverified_server_control: bool
    server_identity: ServerIdentity
    #: Whether a write outside the range the OPC UA server itself published
    #: (``EURange``) is allowed through. Refused by default: a bound the
    #: equipment declares is worth more than one a human retyped, and it is the
    #: only value bound that exists on a deployment with no policy file at all.
    allow_out_of_range_writes: bool
    #: ``callable_methods`` as written, in order and deduplicated. The frozenset
    #: above is what authorizes; this is what the policy check walks, so its
    #: findings come out in the order the file lists them.
    callable_method_entries: tuple[str, ...] = ()
    #: Node ids or browse paths whose whole subtree no read may reach, under
    #: every profile — a confidentiality rule, not a control one.
    deny_read: tuple[str, ...] = ()
    writable_subtrees: tuple[SubtreeRule, ...] = ()
    #: The only sources whose alarms an operator agent may acknowledge or change.
    #: Empty is no restriction.
    alarm_sources: tuple[str, ...] = ()
    #: The most severe alarm an operator agent may acknowledge or change.
    alarm_max_severity: int | None = None
    preconditions: tuple[Precondition, ...] = ()


def parse_policy_config(env: Mapping[str, str]) -> PolicyConfig:
    """Parse policy, with environment variables overriding the optional JSON file."""
    file = _load_policy_file(_value(env, "OPCUA_POLICY_FILE"))
    # `_load_policy_file` has checked every shape; what is left is `None` for "not set".
    control = file.get("control") or {}

    profile = _profile(_value(env, "OPCUA_PROFILE") or file.get("profile"))
    allowed = _csv(_value(env, "OPCUA_ALLOWED_TOOLS"))
    if allowed is None:
        allowed = file.get("allowed_tools")
    known = {tool["name"] for tool in CONTRACT["tools"]}
    if allowed is not None:
        # The first one as listed, not the first alphabetically: the Node runtime
        # has always named that one, and it is the one the operator wrote first.
        unknown = [name for name in allowed if name not in known]
        if unknown:
            raise ValueError(f"Unknown tool in allowed_tools: {unknown[0]}")
        allowed_tools = frozenset(allowed)
    else:
        allowed_tools = None

    # The environment variable is a comma-separated list of node ids and can
    # carry no bounds; a bounded node needs the policy file. Setting it replaces
    # the file's list outright rather than merging, as every other override here
    # does — a half-overridden allowlist is the kind of thing nobody can reason
    # about at three in the morning.
    writable = _csv(_value(env, "OPCUA_ALLOWED_WRITE_NODES"))
    if writable is None:
        writable = control.get("writable_nodes") or []
    bounds: dict[str, ValueBound] = {}
    for entry in writable:
        node, bound = _value_bound(entry)
        bounds[node] = bound
    writable = list(bounds)

    method_env = _csv(_value(env, "OPCUA_ALLOWED_METHODS"))
    if method_env is None:
        method_env = [
            f"{item['object_id']}|{item['method_id']}"
            for item in control.get("callable_methods") or []
        ]
    for method in method_env:
        if "|" not in method:
            raise ValueError(
                f'Invalid OPCUA_ALLOWED_METHODS entry "{method}"; use object_node_id|method_node_id'
            )

    # The policy file is the only place these can be said: a comma-separated
    # variable cannot carry a subtree's bounds or a requirement's condition.
    severity = control.get("alarm_max_severity")

    acknowledge = _boolean(
        _value(env, "OPCUA_ALLOW_ACKNOWLEDGE_ALARMS"),
        "OPCUA_ALLOW_ACKNOWLEDGE_ALARMS",
        control.get("acknowledge_alarms") is True,
    )
    allow_insecure = _boolean(
        _value(env, "OPCUA_ALLOW_INSECURE_CONTROL"),
        "OPCUA_ALLOW_INSECURE_CONTROL",
        file.get("allow_insecure_control") is True,
    )
    allow_unverified = _boolean(
        _value(env, "OPCUA_ALLOW_UNVERIFIED_SERVER_CONTROL"),
        "OPCUA_ALLOW_UNVERIFIED_SERVER_CONTROL",
        file.get("allow_unverified_server_control") is True,
    )
    allow_out_of_range = _boolean(
        _value(env, "OPCUA_ALLOW_OUT_OF_RANGE_WRITES"),
        "OPCUA_ALLOW_OUT_OF_RANGE_WRITES",
        file.get("allow_out_of_range_writes") is True,
    )
    return PolicyConfig(
        profile=profile,
        allowed_tools=allowed_tools,
        writable_nodes=frozenset(writable),
        value_bounds=MappingProxyType(bounds),
        callable_methods=frozenset(method_env),
        acknowledge_alarms=acknowledge,
        allow_insecure_control=allow_insecure,
        allow_unverified_server_control=allow_unverified,
        server_identity=server_identity(env),
        allow_out_of_range_writes=allow_out_of_range,
        callable_method_entries=tuple(dict.fromkeys(method_env)),
        deny_read=tuple(file.get("deny_read") or ()),
        writable_subtrees=tuple(
            _subtree_rule(entry) for entry in control.get("writable_subtrees") or ()
        ),
        alarm_sources=tuple(control.get("alarm_sources") or ()),
        alarm_max_severity=None if severity is None else int(severity),
        preconditions=tuple(_precondition(entry) for entry in control.get("preconditions") or ()),
    )


def control_gate(config: PolicyConfig) -> str:
    """Whether control may be offered over this connection, and why: one of
    :data:`CONTROL_GATES`.

    The profile and allowlists apply on top of this; it only answers whether the
    channel is one control may travel over at all. Each override covers exactly
    one missing property, so neither can stand in for the other — and a secured
    channel is judged on the server's identity even when
    ``OPCUA_ALLOW_INSECURE_CONTROL`` is set, because that override was never
    about identity.
    """
    identity = config.server_identity
    if not identity.channel_secured:
        return "INSECURE-OVERRIDE" if config.allow_insecure_control else "blocked"
    if identity.server_authenticated:
        return "secured"
    return "UNVERIFIED-OVERRIDE" if config.allow_unverified_server_control else "blocked"


def control_refusal(config: PolicyConfig) -> str | None:
    """The contract error a blocked gate refuses control with, or None if open.

    Two messages rather than one, because the fix differs: an unsecured channel
    needs a security policy, an unverified server needs its certificate pinned.
    Each names the variables that would open it.
    """
    if control_gate(config) != "blocked":
        return None
    if config.server_identity.channel_secured:
        return "controlNeedsVerifiedServer"
    return "controlNeedsSecureChannel"


def server_identity_record(config: PolicyConfig) -> dict[str, Any]:
    """``serverStatus.server_identity``: the identity, and what it means for control."""
    identity = config.server_identity
    return {
        "channel_secured": identity.channel_secured,
        "server_authenticated": identity.server_authenticated,
        "authentication_method": identity.authentication_method,
        "control": control_gate(config),
    }


def values_at(arguments: Mapping[str, Any], path: str) -> list[str]:
    """Every value a guard path selects out of a call's arguments.

    Supports ``field``, ``array[].field`` and a trailing ``array[]`` — every
    string element of a list of ids, which is how ``readGuard`` names
    ``read_opcua_nodes``' ``node_ids``. A path that selects nothing yields
    nothing, and the caller treats that as a denial rather than a pass: an
    argument the guard expected and did not find means the call does not look
    like what the contract declared.
    """
    head, _, rest = path.partition(".")
    if head.endswith("[]"):
        items = arguments.get(head[:-2])
        if not isinstance(items, list):
            return []
        if not rest:
            return [item for item in items if isinstance(item, str)]
        found: list[str] = []
        for item in items:
            if isinstance(item, Mapping):
                found.extend(values_at(item, rest))
        return found
    if rest:
        nested = arguments.get(head)
        return values_at(nested, rest) if isinstance(nested, Mapping) else []
    value = arguments.get(head)
    return [value] if isinstance(value, str) else []


def pairs_at(arguments: Mapping[str, Any], spec: Mapping[str, str]) -> list[tuple[str, Any]]:
    """Every (node id, value) a ``valuePaths`` declaration selects, element-wise.

    Unlike :func:`values_at`, which flattens because it only has to *collect*
    ids, this has to keep each target with the value aimed at it: a batch write
    is a list of independent (where, what) pairs and checking them crosswise
    would authorise a value against the wrong node's bound.

    An element carrying no node id yields nothing. That is not a hole — the node
    id is ``required`` by the contract schema and the identity allowlist has
    already refused a write whose target cannot be located.
    """
    items = arguments.get(spec["array"])
    if not isinstance(items, list):
        return []
    found: list[tuple[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        node_id = item.get(spec["nodeIdField"])
        if isinstance(node_id, str):
            found.append((node_id, item.get(spec["valueField"])))
    return found


def as_number(value: Any) -> float | None:
    """``value`` as a number for comparison, or None if it is not one.

    A string is parsed, because the write path accepts one for a numeric node
    and parses it — ``"42.5"`` reaches the plant as 42.5, so a bound that did not
    look inside the string would be trivially bypassed by quoting the number.

    A boolean is not a number here even though Python says it is. ``True`` is not
    1 to an operator writing a bound, and letting it compare as one is the same
    coercion the typed-argument work removed from method calls.

    The string is read with the one numeric grammar the write codec also uses
    (``numeric.py``), not ``float()``. ``float()`` takes ``"1_000"``, ``"inf"``
    and ``"nan"`` — and a NaN compares false against every bound, so it passed
    all of them — while the Node runtime's ``Number()`` took ``"0x10"`` instead
    (#157). A string the codec would not write cannot be compared either.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        return parse_numeric_string(value)
    return None


def format_number(value: float) -> str:
    """A number as a refusal should read it: 100 rather than 100.0.

    ``format_number`` in ``policy.ts`` is the other half, and the two must agree
    character for character — the refusals they build are compared by
    ``tests/e2e/test_runtime_differential.py``.
    """
    if value == float("inf"):
        return "infinity"
    if value == float("-inf"):
        return "-infinity"
    return js_number(value)


def _same_json_value(value: Any, candidate: Any) -> bool:
    """Whether a written value is one of an ``enum`` entry.

    Booleans and numbers are kept apart deliberately (``True`` is not 1), and a
    numeric string matches a numeric entry, because the write path parses it and
    the plant sees the number.
    """
    if isinstance(value, bool) or isinstance(candidate, bool):
        return value is candidate
    if isinstance(candidate, (int, float)):
        number = as_number(value)
        return number is not None and number == float(candidate)
    return value == candidate


class ToolPolicy:
    def __init__(self, config: PolicyConfig):
        self.config = config
        self._tools = {tool["name"]: tool for tool in CONTRACT["tools"]}
        #: The server's NamespaceArray, once a session has reported it. ``None``
        #: means "not yet known", which is not the same as "empty": an ``nsu=``
        #: allowlist entry cannot be resolved before the server has said what
        #: its namespaces are, and resolving it wrongly would authorise a write
        #: to whatever node happens to sit at that index. Unknown denies.
        self._namespaces: list[str] | None = None
        #: What each browse-path entry resolved to on this session, or None for
        #: one that did not resolve. Empty until the first resolution, so a path
        #: entry matches nothing until the server has said what it names.
        self._paths: dict[str, str | None] = {}
        #: Every node a writable_subtrees rule matched, with that rule's bound —
        #: the first rule to match a node wins.
        self._subtree_bounds: dict[str, ValueBound] = {}
        #: Every node deny_read hides, as expanded on this session.
        self._deny: frozenset[str] = frozenset()
        #: False while the deny set is known to be short of what deny_read names
        #: — a walk past the cap or one that failed — and every guarded read is
        #: then refused, with this reason. A confidentiality rule that could not
        #: be applied in full must not be applied in part.
        self._deny_complete = True
        self._deny_reason: str | None = None

    def forget_resolution(self) -> None:
        self._paths.clear()
        self._subtree_bounds.clear()
        self._deny = frozenset()
        self._deny_complete = not bool(self.config.deny_read)
        self._deny_reason = "namespace mapping changed"

    def bind_namespaces(self, uris: Sequence[str]) -> None:
        """Bind the live NamespaceArray, re-read on every (re)connect.

        Every connect, not just the first: a server that restarted may have
        loaded its namespaces in a different order, and an allowlist pinned by
        URI has to follow it there. That is the whole reason the ``nsu=`` form
        exists.
        """
        self._namespaces = list(uris)
        for entry in self.config.writable_nodes:
            if namespace_uri_form(entry) and resolve_node_id(entry, self._namespaces) is None:
                # Loud, because the failure it prevents is silent: the operator
                # believes a node is writable and every attempt is denied.
                print(
                    f'WARNING: policy entry "{entry}" names a namespace URI this server does '
                    f"not publish, so nothing can match it. Check the NamespaceArray with "
                    f"get_server_status.",
                    file=sys.stderr,
                )

    def bind_paths(self, resolved: Mapping[str, str | None]) -> None:
        """Bind what each browse-path entry names on this session.

        Every session, like the NamespaceArray: a path is a name, and a server
        that restarted may have put a different node behind it — which is the
        reason to write a path rather than a node id that may be renumbered.
        """
        self._paths = dict(resolved)

    def bind_subtrees(self, matched: Mapping[str, ValueBound]) -> None:
        """Bind every node the writable_subtrees rules matched on this session."""
        self._subtree_bounds = dict(matched)

    def bind_deny(self, nodes: Iterable[str], complete: bool, reason: str | None) -> None:
        """Bind the deny_read set expanded on this session, and whether it is whole."""
        self._deny = frozenset(nodes)
        self._deny_complete = complete
        self._deny_reason = reason

    @property
    def read_policy(self) -> tuple[int, bool]:
        """How many nodes deny_read hides, and whether that is all of them."""
        return len(self._deny), self._deny_complete

    def _class_visible(self, tool: dict[str, Any]) -> bool:
        """Whether a tool is offered at all, from its access class and its guard.

        Exhaustive over :data:`ACCESS_CLASSES` and closed by default. The
        previous version ended in ``return bool(self.config.writable_nodes)``, so
        an access class it did not recognise — a typo, or one added to the
        contract later — fell into the *write* branch and became visible.
        Anything unrecognised is now denied, and ``full`` does not exempt it: a
        profile meaning "no allowlists" must not also mean "no idea what this
        is, so yes".
        """
        access_class = tool["accessClass"]
        if access_class not in ACCESS_CLASSES:
            return False
        if access_class == "read":
            return True
        if access_class == "monitor":
            # Deliberately not behind the secure-channel gate, and this is the
            # place to say why. That gate exists to stop *control* over a channel
            # anyone can read or forge. A subscription costs the server resources
            # and delivers values, but changes nothing in the plant — it is read,
            # arriving by a different route. Gating it would deny the default
            # profile (``observe``) its main tool on exactly the deployments that
            # need to watch something before they are allowed to touch it.
            return True

        # A control tool must declare what needs authorising. Without that the
        # policy has nothing to check, and "nothing to check" must never read as
        # "nothing to stop it".
        guard = tool.get("guard")
        if not guard:
            return False

        if control_gate(self.config) == "blocked":
            return False
        if self.config.profile == "full":
            return True
        if self.config.profile != "operator":
            return False

        # Under ``operator``, a tool is offered only if its allowlist could ever
        # say yes. Derived from the guard, so a new control tool needs no code
        # here.
        if guard.get("flag") == "acknowledgeAlarms":
            return self.config.acknowledge_alarms
        if guard.get("methodPaths"):
            return bool(self.config.callable_methods)
        if guard.get("nodeIdPaths"):
            # Configured, not resolved: whether a rule matches anything is a fact
            # about the session, and the catalogue does not move with the plant.
            return bool(self.config.writable_nodes) or bool(self.config.writable_subtrees)
        return False

    def is_visible(self, tool: dict[str, Any]) -> bool:
        allowed = self.config.allowed_tools
        return self._class_visible(tool) and (allowed is None or tool["name"] in allowed)

    def authorize(self, name: str, arguments: Mapping[str, Any] | None = None) -> None:
        """Authorize one call, or raise. The security boundary.

        Walks the tool's declared ``guard`` rather than switching on its name, so
        a control tool added to the contract is checked by this code without it
        changing — and is denied outright if it declares no guard.
        """
        arguments = arguments or {}
        tool = self._tools.get(name)
        if tool is None:
            raise ValueError(message("unknownTool", tool=name))
        if not self.is_visible(tool):
            raise PermissionError(self._refusal(tool))
        # Before the profile returns, because deny_read binds every profile. Not
        # strict: this runs before the connection is up, on whatever the last
        # session resolved, and the dispatcher asks again strictly once it is.
        self.authorize_read(name, arguments, strict=False)
        if self.config.profile != "operator":
            return

        # ``is_visible`` has already refused a guardless control tool; this is
        # the same refusal stated where the arguments are checked, so neither
        # half can be removed on the assumption that the other covers it.
        guard = tool.get("guard")
        if not guard:
            if tool["accessClass"] in {"read", "monitor"}:
                return
            raise PermissionError(message("guardMissing", tool=name))

        for path in guard.get("nodeIdPaths", []):
            found = values_at(arguments, path)
            if not found:
                # The guard named an argument the call does not carry. Denying is
                # the only safe reading: a write whose target cannot be located
                # is a write whose target cannot be checked.
                raise PermissionError(
                    f"{name} requires {path.replace('[]', '')} to authorize the write"
                )
            for node_id in found:
                self._require_writable(node_id)

        # And what is being written, not only where. Node identity was the whole
        # of write authorization, and a model that correctly identified the right
        # setpoint and hallucinated 9999 instead of 99.9 was fully authorized.
        for spec in guard.get("valuePaths", []):
            for node_id, value in pairs_at(arguments, spec):
                self._require_value_allowed(node_id, value)

        for pair in guard.get("methodPaths", []):
            objects = values_at(arguments, pair["objectPath"])
            methods = values_at(arguments, pair["methodPath"])
            if not objects or not methods:
                raise PermissionError(
                    f"{name} requires {pair['objectPath']} and {pair['methodPath']} "
                    f"to authorize the call"
                )
            wanted_object = self._resolve(objects[0])
            wanted_method = self._resolve(methods[0])
            allowed = self.callable_pairs()
            if (
                wanted_object is None
                or wanted_method is None
                or f"{wanted_object}|{wanted_method}" not in allowed
            ):
                raise PermissionError(
                    message(
                        "methodNotAllowed",
                        object_node_id=objects[0],
                        method_node_id=methods[0],
                    )
                )

    def _refusal(self, tool: dict[str, Any]) -> str:
        """Why a hidden tool is hidden, worded so the reader knows what to change.

        The channel gate is named only where it is the reason: a control tool
        the profile would otherwise offer and the allowlist does not exclude.
        Telling an ``observe`` deployment to pin a certificate would be advice
        that changes nothing.
        """
        allowed = self.config.allowed_tools
        refusal = control_refusal(self.config)
        if (
            refusal is not None
            and tool["accessClass"] in {"control", "alarm-action"}
            and tool.get("guard")
            and self.config.profile in {"operator", "full"}
            and (allowed is None or tool["name"] in allowed)
        ):
            return message(refusal, tool=tool["name"])
        return message("toolDisabled", tool=tool["name"], profile=self.config.profile)

    def authorize_read(self, name: str, arguments: Mapping[str, Any], strict: bool) -> None:
        """Refuse a read that reaches a node deny_read hides. Every profile.

        Walks the tool's ``readGuard`` the way :meth:`authorize` walks ``guard``,
        so a read tool added to the contract is covered by declaring what it
        reads. ``strict`` is the check made once the connection is up, on the
        session's own resolution: only then does an incomplete deny set refuse
        everything, because before it the set may simply be a session old.
        """
        if not self.config.deny_read:
            return
        tool = self._tools.get(name) or {}
        guard = tool.get("readGuard")
        if not guard:
            return
        if not self._deny_complete:
            if strict:
                raise PermissionError(
                    message("readPolicyIncomplete", reason=self._deny_reason or "unknown")
                )
            return
        for path in guard.get("nodeIdPaths", []):
            for node_id in values_at(arguments, path):
                if self.read_denied(node_id):
                    raise PermissionError(message("readDenied", node_id=node_id))

    def read_denied(self, node_id: str) -> bool:
        """Whether deny_read hides ``node_id``.

        A plain node-id entry hides its own node from the start, resolved through
        the namespace binding like any allowlist entry; its subtree, and anything
        a browse path names, join once the session has expanded them.
        """
        if not self.config.deny_read:
            return False
        wanted = self._resolve(node_id)
        if wanted is None:
            return False
        if wanted in self._deny:
            return True
        return any(
            not entry.startswith("/") and self._resolve(entry) == wanted
            for entry in self.config.deny_read
        )

    def resolve(self, entry: str) -> str | None:
        """A policy entry as the node it names on this session, or None. See :meth:`_resolve`."""
        return self._resolve(entry)

    def _resolve(self, node_id: str) -> str | None:
        """One node id in the spelling this policy compares by, or None if it has none.

        None means "names a namespace this server does not publish". Callers must
        treat that as a denial and must not substitute a placeholder: two
        *different* unresolvable ids sharing one placeholder would compare equal,
        so an allowlist entry for an unknown URI would authorise a request naming
        a different unknown URI. The first draft did exactly that, and a test
        caught it.

        A browse path (``/Objects/Plant/Pump``) is whatever this session resolved
        it to, and None before the first resolution or when it named no node, or
        more than one: an entry that cannot be tied to one node allows nothing.
        """
        if node_id.startswith("/"):
            return self._paths.get(node_id)
        return resolve_node_id(node_id, self._namespaces or [])

    def sendable_arguments(
        self, tool: Mapping[str, Any], arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        """A call's arguments as they are sent to the server: ``nsu=`` node ids resolved.

        Against the NamespaceArray this session reported, the same one the policy
        authorised the call against — so the node the caller was allowed to touch
        and the node the request names are the same node. Authorisation and the
        audit record see the arguments as the caller wrote them; only the request
        sent to the server is rewritten. A URI this server does not publish
        refuses the call here, before anything is sent.
        """
        resolved, unresolved = resolve_argument_node_ids(
            arguments, tool.get("nodeIdArguments", []), self._namespaces or []
        )
        if unresolved is not None:
            node_id, uri = unresolved
            raise ApplicationRefusal(message("namespaceUriUnknown", node_id=node_id, uri=uri))
        assert resolved is not None
        return resolved

    def uri_form(self, node_id: str) -> str | None:
        """``node_id`` as ``nsu=<uri>;<identifier>``, or None where it cannot be said.

        For the audit trail: a namespace index is per session and a URI is not,
        so a record that says ``ns=2;i=41`` alone names a different node after
        the server reorders its namespaces, and one that also says the URI does
        not. None when the index is not in the bound NamespaceArray, or before a
        session has bound one.
        """
        if self._namespaces is None:
            return None
        resolved = self._resolve(node_id)
        if resolved is None:
            return None
        prefix, separator, identifier = resolved.partition(";")
        if not separator or not prefix.startswith("ns=") or not prefix[3:].isdigit():
            return None
        index = int(prefix[3:])
        if index >= len(self._namespaces):
            return None
        return f"nsu={self._namespaces[index]};{identifier}"

    def _resolved_set(self, entries: Iterable[str]) -> set[str]:
        """Every allowlist entry that resolves, in comparable form.

        Entries that do not resolve are dropped rather than kept — an entry
        naming a namespace this server does not publish can match nothing, and
        that is the whole of what it should do.
        """
        resolved = (self._resolve(entry) for entry in entries)
        return {entry for entry in resolved if entry is not None}

    def writable_set(self) -> set[str]:
        """Every node the operator profile may write, resolved on this session.

        The writable_nodes entries that resolve, and everything the
        writable_subtrees rules matched.
        """
        return self._resolved_set(self.config.writable_nodes) | set(self._subtree_bounds)

    def callable_pairs(self) -> set[str]:
        """Every ``object|method`` the operator profile may call, resolved."""
        allowed = set()
        for entry in self.config.callable_methods:
            entry_object, _, entry_method = entry.partition("|")
            resolved_object = self._resolve(entry_object)
            resolved_method = self._resolve(entry_method)
            # An entry naming a namespace this server does not publish is
            # dropped rather than kept as some placeholder. Keeping it would
            # let two *different* unresolvable ids compare equal to each
            # other, which is how an unknown URI could authorise an unknown
            # request.
            if resolved_object is not None and resolved_method is not None:
                allowed.add(f"{resolved_object}|{resolved_method}")
        return allowed

    def is_allowlisted(self, node_id: str) -> bool:
        """Whether the operator allowlist covers ``node_id`` on this session."""
        wanted = self._resolve(node_id)
        return wanted is not None and wanted in self.writable_set()

    def write_refusal(self) -> str | None:
        """Why write_opcua_nodes cannot be called at all here, or None if it can."""
        tool = self._tools["write_opcua_nodes"]
        return None if self.is_visible(tool) else self._refusal(tool)

    def _require_writable(self, node_id: str) -> None:
        if not self.is_allowlisted(node_id):
            raise PermissionError(message("nodeNotWritable", node_id=node_id))

    def bound_for(self, node_id: str) -> ValueBound | None:
        """The operator's value bound for ``node_id``, or None if it has none.

        Resolved rather than compared literally, for the same reason
        :meth:`_require_writable` is: ``nsu=…;i=5`` and ``ns=2;i=5`` are the same
        node on a server that publishes that URI at index 2, and a bound that
        only matched one spelling would be a bound an operator believes is in
        force and is not.

        Public because the write path needs it too: ``max_change`` is a bound on
        the *move*, so it can only be checked against the node's current value,
        which is a read and does not belong in the authorization layer.
        """
        wanted = self._resolve(node_id)
        if wanted is None:
            return None
        explicit = [
            bound
            for entry, bound in self.config.value_bounds.items()
            if self._resolve(entry) == wanted
        ]
        if explicit:
            # A node named outright is bounded as it was named, even when a
            # writable_subtrees rule matches it too: the narrower statement wins.
            return next((bound for bound in explicit if not bound.is_empty), None)
        bound = self._subtree_bounds.get(wanted)
        return None if bound is None or bound.is_empty else bound

    def preconditions_for_write(self, node_ids: Iterable[str]) -> list[tuple[str, list]]:
        """The interlocks guarding each written node: (node id as written, requirements).

        Only nodes some precondition targets, in the order given; each with every
        matching precondition's requirements, in policy order. Operator only, as
        every other control rule in the policy file is.
        """
        if self.config.profile != "operator" or not self.config.preconditions:
            return []
        guarded = []
        for node_id in node_ids:
            wanted = self._resolve(node_id)
            if wanted is None:
                continue
            requirements = [
                dict(requirement)
                for rule in self.config.preconditions
                if any(self._resolve(target) == wanted for target in rule.targets)
                for requirement in rule.require
            ]
            if requirements:
                guarded.append((node_id, requirements))
        return guarded

    def unresolved_precondition(self) -> str | None:
        """The first precondition target or method pair that names no node now, or None.

        As written; a pair as ``object_id|method_id``. While there is one, every
        write and every method call is refused (``preconditionUnresolved``): an
        interlock whose target cannot be tied to a node guards nothing, and the
        node it was meant for may well be allowlisted by a plain id — so letting
        control through would be writing it with the interlock silently off.
        Operator only, as every other control rule in the policy file is.
        """
        if self.config.profile != "operator":
            return None
        for rule in self.config.preconditions:
            for target in rule.targets:
                if self._resolve(target) is None:
                    return target
            for object_id, method_id in rule.methods:
                if self._resolve(object_id) is None or self._resolve(method_id) is None:
                    return f"{object_id}|{method_id}"
        return None

    def preconditions_for_call(self, object_node_id: str, method_node_id: str) -> list:
        """The requirements guarding one method call, in policy order. Operator only."""
        if self.config.profile != "operator" or not self.config.preconditions:
            return []
        wanted = (self._resolve(object_node_id), self._resolve(method_node_id))
        if None in wanted:
            return []
        return [
            dict(requirement)
            for rule in self.config.preconditions
            if any(
                (self._resolve(entry_object), self._resolve(entry_method)) == wanted
                for entry_object, entry_method in rule.methods
            )
            for requirement in rule.require
        ]

    def alarm_scope(self) -> tuple[list[str] | None, int | None] | None:
        """The operator policy's alarm scope: (resolved sources or None, max severity).

        None when there is nothing to check — another profile, or neither key
        set. A source entry that does not resolve is dropped, which narrows: a
        scope whose every entry is unresolved allows no source at all.
        """
        config = self.config
        if config.profile != "operator" or not (
            config.alarm_sources or config.alarm_max_severity is not None
        ):
            return None
        sources = None
        if config.alarm_sources:
            sources = sorted(self._resolved_set(config.alarm_sources))
        return sources, config.alarm_max_severity

    def _require_value_allowed(self, node_id: str, value: Any) -> None:
        """Check one write against the operator's bound for its target.

        Everything here is decidable without touching the network, which is what
        keeps it in the authorization layer: a refusal happens before a single
        byte is sent, so a batch can never end up partially applied — the same
        property the identity allowlist already had.
        """
        bound = self.bound_for(node_id)
        if bound is None:
            return
        # An array write is checked element by element. Writing [0, 9999] to a
        # bounded node is writing 9999 to it.
        for element in value if isinstance(value, list) else [value]:
            self._check_one(node_id, element, bound)

    def _check_one(self, node_id: str, value: Any, bound: ValueBound) -> None:
        if bound.allowed is not None and not any(
            _same_json_value(value, candidate) for candidate in bound.allowed
        ):
            raise PermissionError(
                message(
                    "valueNotAllowed",
                    value=json.dumps(value),
                    node_id=node_id,
                    allowed=", ".join(json.dumps(item) for item in bound.allowed),
                )
            )
        if bound.minimum is None and bound.maximum is None:
            return
        number = as_number(value)
        if number is None:
            raise PermissionError(
                message("valueNotComparable", node_id=node_id, value=json.dumps(value))
            )
        low = bound.minimum if bound.minimum is not None else float("-inf")
        high = bound.maximum if bound.maximum is not None else float("inf")
        if not low <= number <= high:
            raise PermissionError(
                message(
                    "valueOutOfRange",
                    value=format_number(number),
                    node_id=node_id,
                    low=format_number(low),
                    high=format_number(high),
                    unit="",
                    source="the operator policy",
                )
            )


def tool_policy() -> ToolPolicy:
    """A policy read from the environment.

    A *factory*, not a singleton. This was an ``lru_cache(maxsize=1)``, which made
    two unrelated callers share a policy by accident rather than by wiring — and
    since the connection re-binds that policy's namespace mapping while
    ``call_tool`` authorizes against it, "the same object" is a correctness
    requirement and not a convenience. ``ServerState`` now owns one and passes it
    to both; ``policy.ts``'s ``toolPolicy()`` is the other half and is likewise
    uncached (#116).
    """
    return ToolPolicy(parse_policy_config(os.environ))


def describe_policy(policy: ToolPolicy) -> str:
    """One-line summary for the startup log.

    Every state is named apart. The old version printed
    ``insecure-control=enabled`` both for a properly secured deployment and for
    an active lab override, which made the override the opposite of conspicuous
    — the one line an operator might scan for it said the same thing either way.
    ``server-identity`` is here for the same reason: ``control=blocked`` on a
    secured channel is otherwise a puzzle.
    """
    config = policy.config
    identity = config.server_identity
    if identity.server_authenticated:
        who = identity.authentication_method
    elif identity.channel_secured:
        who = "unverified"
    else:
        who = "none"
    return f"profile={config.profile} control={control_gate(config)} server-identity={who}"
