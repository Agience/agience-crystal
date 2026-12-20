"""Kept artifacts: the ones a type declares are never trashed or deleted.

A type declares under `kept`:

- `which`: which of its artifacts are kept. `first_made` is the first artifact of the type each
  person made: among the artifacts of the type the caller sees, the oldest with the same
  `created_by`.
- `named`: when declared, only an artifact listed under this name (ignoring case) is kept, so an
  older one named otherwise or not at all is not.
- `refuses`: the operations refused on a kept artifact, answered 409 whatever the caller's grant.
- `detail`: the refusal's text.
- `mark`: a key set to true on a kept artifact where its type's artifacts are listed.

A type's own keys win over inherited ones. Mantle stores what it is given; the rule is the type's.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional, Set

from fastapi import HTTPException

from crystal.marks import shown_name
from crystal.type_registry import TypeRegistry

DETAIL = "This artifact is kept: it is not trashed or deleted."


def spec(types: TypeRegistry, content_type: str) -> dict:
    """The `kept` declaration for `content_type`, its own keys winning over inherited ones."""
    out: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("kept") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.update(block)
    return out


def first_made(docs: Iterable[dict], named: str = "") -> Set[str]:
    """The id of each person's first artifact among `docs`: the oldest by `created_time`, then id,
    among those listed under `named` when it is given."""
    first: dict = {}
    for d in docs:
        who, aid = d.get("created_by"), d.get("id")
        if not who or not aid or (named and shown_name(d).casefold() != named.casefold()):
            continue
        key = (str(d.get("created_time") or ""), str(aid))
        if who not in first or key < first[who][0]:
            first[who] = (key, aid)
    return {aid for _, aid in first.values()}


async def kept_ids(mantle: Any, types: TypeRegistry, content_type: str,
                   token: Optional[str], docs: Optional[list] = None) -> Set[str]:
    """The ids of the kept artifacts of `content_type` the caller sees; empty when the type keeps none.
    `docs` is the caller's listing of the type when it is already in hand."""
    declared = spec(types, content_type)
    if declared.get("which") != "first_made":
        return set()
    if docs is None:
        docs = await mantle.visible(content_type, token=token)
    return first_made(docs, str(declared.get("named") or ""))


async def refuse(mantle: Any, types: TypeRegistry, artifact: dict, op_name: str,
                 token: Optional[str]) -> None:
    """Raises 409 when `op_name` is one the artifact's type refuses on a kept artifact and it is one."""
    content_type = artifact.get("content_type") or ""
    declared = spec(types, content_type)
    if op_name not in (declared.get("refuses") or []):
        return
    ids = await kept_ids(mantle, types, content_type, token)
    if {artifact.get("id"), artifact.get("root_id")} & ids:
        raise HTTPException(status_code=409, detail=str(declared.get("detail") or DETAIL))


async def mark(mantle: Any, types: TypeRegistry, content_type: str, docs: list,
               token: Optional[str]) -> list:
    """`docs` (the caller's listing of `content_type`) with each kept one marked, as the type
    declares under `mark`, and the refused ops taken out of its `allowed_actions`."""
    declared = spec(types, content_type)
    ids = await kept_ids(mantle, types, content_type, token, docs)
    if not ids:
        return docs
    key = str(declared.get("mark") or "kept")
    refused = set(declared.get("refuses") or [])
    for d in docs:
        if d.get("id") in ids:
            d[key] = True
            if isinstance(d.get("allowed_actions"), list):
                d["allowed_actions"] = [a for a in d["allowed_actions"] if a not in refused]
    return docs
