"""Who an artifact is shared with: its grants, each marked as the types declare.

Each type may declare a `members` block, read along its lineage (its own first, ending at the root
`*/*`): `marks`: [{"mark": name, "when": predicate}]. A grant takes the first mark whose predicate
holds (predicates as in `views`); a grant no mark names is not a member and is left out.

The grants are the caller's, as the authority that holds them listed them in the caller's own
session: Crystal marks them and reads nothing else, so what is shown is exactly what was listed.
"""
from __future__ import annotations

from typing import Any, List

from crystal.type_registry import TypeRegistry
from crystal.views import holds


def marks(types: TypeRegistry, content_type: str) -> List[dict]:
    """The `marks` declared along `content_type`'s lineage, its own first."""
    out: List[dict] = []
    for td in types._lineage(content_type.lower()):
        block = td.raw.get("members") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.extend(m for m in block.get("marks") or [] if isinstance(m, dict) and m.get("mark"))
    return out


def run(types: TypeRegistry, content_type: str, body: dict) -> dict:
    """`{"members": [grant + {"mark": name}, ...]}` in the order the grants were listed."""
    declared = marks(types, content_type)
    grants: Any = (body or {}).get("grants")
    out: List[dict] = []
    for grant in grants if isinstance(grants, list) else []:
        if not isinstance(grant, dict):
            continue
        mark = next((m["mark"] for m in declared if holds(m.get("when"), grant)), None)
        if mark:
            out.append({**grant, "mark": mark})
    return {"members": out}
