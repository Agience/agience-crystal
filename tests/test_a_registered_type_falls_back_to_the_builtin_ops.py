"""A persona that registers a type with no `operations` (chorus Sage's Search) still answers the
ops the builtin of the same content type declares: `invoke` on a Search resolves to `search.run`."""
from __future__ import annotations

import pathlib

from crystal.type_registry import TypeRegistry

SEARCH = "application/vnd.agience.search+json"
BUILTIN = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"


def _registry() -> TypeRegistry:
    reg = TypeRegistry()
    reg.load_builtin(BUILTIN)
    reg.register({"content_type": SEARCH, "version": 1, "inherits": ["application/json"],
                  "ui": {"label": "Search"}}, server="sage")
    return reg


def test_invoke_resolves_to_the_builtin_search_run():
    op = _registry().resolve_operation(SEARCH, "invoke")
    assert op is not None and (op.kind, op.target) == ("native", "search.run")


def test_operations_of_lists_the_builtin_invoke():
    assert _registry().operations_of(SEARCH)["invoke"].target == "search.run"


def test_a_registered_op_still_wins_over_the_builtin():
    reg = _registry()
    reg.register({"content_type": SEARCH, "operations": {"invoke": {
        "dispatch": {"kind": "mcp_tool", "target": "sage.search"}}}}, server="sage")
    assert reg.resolve_operation(SEARCH, "invoke").target == "sage.search"
