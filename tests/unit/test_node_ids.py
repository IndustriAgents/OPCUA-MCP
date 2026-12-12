"""Unit tests for node-id canonicalisation and namespace-URI resolution.

The cases live in ``tests/fixtures/node-id-forms.json`` rather than here,
because the Node server reads the same file (the "node id forms" suite in
packages/server-node/test/unit.test.mjs). Both runtimes parse the *same* policy
file, so a form one canonicalises and the other does not is an allowlist that
authorises different writes depending on which server the operator started.

Neither suite may skip a case, so adding one to the fixture forces both runtimes
to handle it.

No OPC UA server and no MCP transport.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from opcua_mcp_server.node_ids import (
    canonical_node_id,
    namespace_uri_form,
    resolve_argument_node_ids,
    resolve_node_id,
)

CONTRACT = json.loads(
    (Path(__file__).resolve().parents[2] / "contract" / "tools.json").read_text(encoding="utf-8")
)
FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "node-id-forms.json").read_text(
        encoding="utf-8"
    )
)
NAMESPACES = FIXTURE["namespaces"]


@pytest.mark.parametrize("case", FIXTURE["canonical"], ids=lambda case: case["name"])
def test_canonical_spelling(case):
    assert canonical_node_id(case["given"]) == case["expected"]


@pytest.mark.parametrize("case", FIXTURE["resolved"], ids=lambda case: case["name"])
def test_resolution_against_a_namespace_array(case):
    assert resolve_node_id(case["given"], NAMESPACES) == case["expected"]


def test_every_fixture_case_is_exercised():
    """The fixture is the contract; a suite that quietly skipped half of it would pass."""
    assert len(FIXTURE["canonical"]) >= 10
    assert len(FIXTURE["resolved"]) >= 7


def test_the_namespace_uri_form_splits_on_the_first_separator_only():
    """An `s=` identifier may contain ';', and truncating one would repoint it.

    Not in the shared fixture because it asserts on the *parts*, not on a
    canonical string — but it is the reason the split is written the way it is.
    """
    assert namespace_uri_form("nsu=urn:plant:line-a;s=Tag;with;semicolons") == (
        "urn:plant:line-a",
        "s=Tag;with;semicolons",
    )


def test_a_plain_node_id_is_not_the_namespace_uri_form():
    assert namespace_uri_form("ns=2;i=5") is None
    assert namespace_uri_form("i=2253") is None


def test_resolution_without_a_namespace_array_cannot_resolve_a_uri():
    """Unknown is not empty: before a session there is nothing to resolve against.

    The policy treats this as a denial. Resolving optimistically would authorise
    a write to whatever node happened to sit at the guessed index.
    """
    assert resolve_node_id("nsu=urn:plant:line-a;i=5", []) is None
    # ...while an index form needs no server to be understood.
    assert resolve_node_id("ns=2;i=5", []) == "ns=2;i=5"


@pytest.mark.parametrize("case", FIXTURE["arguments"], ids=lambda case: case["name"])
def test_tool_arguments_resolve_namespace_uri_node_ids(case):
    before = copy.deepcopy(case["given"])
    resolved, unresolved = resolve_argument_node_ids(case["given"], case["paths"], NAMESPACES)
    if "unresolved" in case:
        assert resolved is None
        assert unresolved == (case["unresolved"]["node_id"], case["unresolved"]["uri"])
    else:
        assert unresolved is None
        assert resolved == case["expected"]
    assert case["given"] == before, "the caller's arguments were modified"


def test_argument_resolution_fixture_is_exercised():
    assert len(FIXTURE["arguments"]) >= 6


def _schema_has(schema, path):
    """Whether an argument path (``field``, ``array[]``, ``array[].field``) is in a schema."""
    for part in path.split("."):
        many = part.endswith("[]")
        schema = schema.get("properties", {}).get(part[:-2] if many else part)
        if schema is None:
            return False
        if many:
            schema = schema.get("items")
            if schema is None:
                return False
    return True


@pytest.mark.parametrize("tool", CONTRACT["tools"], ids=lambda tool: tool["name"])
def test_every_node_id_argument_is_declared(tool):
    """A node id the policy checks but dispatch does not resolve fails as an unparseable id.

    So every path a guard or read guard names must also be a nodeIdArguments
    path, and every nodeIdArguments path must exist in the tool's input schema.
    """
    declared = set(tool.get("nodeIdArguments", []))
    guarded = set(tool.get("readGuard", {}).get("nodeIdPaths", []))
    guard = tool.get("guard", {})
    guarded |= set(guard.get("nodeIdPaths", []))
    for pair in guard.get("methodPaths", []):
        guarded |= {pair["objectPath"], pair["methodPath"]}
    assert guarded <= declared, f"guarded but not resolved: {sorted(guarded - declared)}"
    for path in declared:
        assert _schema_has(tool["inputSchema"], path), f"{path} is not an argument"
    # Any argument called node_id or *_node_id(s) names a node, guarded or not.
    named = {
        name + ("[]" if prop.get("type") == "array" else "")
        for name, prop in tool["inputSchema"].get("properties", {}).items()
        if name in ("node_id", "node_ids") or name.endswith(("_node_id", "_node_ids"))
    }
    assert named <= declared, f"node-id arguments not declared: {sorted(named - declared)}"
