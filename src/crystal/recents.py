"""A person's recents: one collection per person, holding what they last opened as typed links.

The recents type declares what it keeps under `recents`:

- `identity`: the identity the person's collection is stored under, so each person has one.
- `name`: the collection's name.
- `link`: the links' relationship; the most recent is `<link>.0`.
- `keep`: how many it keeps.

A link holds nothing: trimming one removes only the link, and what it named stays where it lives.
"""
from __future__ import annotations

from typing import Any, List, Optional

import httpx

from crystal.type_registry import TypeRegistry


def spec(types: TypeRegistry, content_type: str) -> dict:
    """The `recents` declaration for `content_type`, its own keys winning over inherited ones."""
    out: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("recents") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.update(block)
    return out


def _rank(item: dict, link: str) -> int:
    rel = str(item.get("relationship") or "")
    tail = rel[len(link) + 1:] if rel.startswith(link + ".") else ""
    return int(tail) if tail.isdigit() else 1 << 30


async def listed(mantle: Any, link: str, recents_id: str, token: Optional[str]) -> List[dict]:
    """The linked artifacts the caller may read, most recent first."""
    items = await mantle.links(recents_id, link, token=token)
    return sorted(items, key=lambda i: _rank(i, link))


def _key(item: dict) -> str:
    return str(item.get("root_id") or item.get("id") or "")


async def mine(mantle: Any, types: TypeRegistry, content_type: str, token: Optional[str]) -> Any:
    """The caller's recents collection. Stored under the type's identity, so the first call creates
    it and every later one finds it; a write that changes nothing stores nothing."""
    s = spec(types, content_type)
    return await mantle.post("/artifacts", {"content_type": content_type,
                                            "identity": str(s.get("identity") or "recents"),
                                            "name": str(s.get("name") or "Recents")}, token=token)


async def run(mantle: Any, types: TypeRegistry, content_type: str, recents_id: str, body: dict,
              token: Optional[str]) -> dict:
    """The recents, most recent first. With `id` in the body, that artifact is put first and the
    list is trimmed to what the type keeps."""
    s = spec(types, content_type)
    link = str(s.get("link") or "recent")
    keep = max(1, int(s.get("keep") or 5))
    current = await listed(mantle, link, recents_id, token)
    visited = str((body or {}).get("id") or "")
    if not visited:
        return {"items": current[:keep]}
    rest = [_key(i) for i in current if _key(i) and _key(i) != visited]
    order = [visited, *rest][:keep]
    await mantle.delete(f"/artifacts/{recents_id}/links/{link}", token=token)
    for n, aid in enumerate(order):
        try:
            await mantle.post("/artifacts", {"container_id": recents_id, "source_artifact_id": aid,
                                             "relationship": f"{link}.{n}"}, token=token)
        except httpx.HTTPStatusError:
            # The visited artifact must be linked; one opened earlier that is gone or archived
            # since is dropped.
            if aid == visited:
                raise
    return {"items": await listed(mantle, link, recents_id, token)}
