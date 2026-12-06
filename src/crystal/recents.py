"""A person's recents: one collection per person, holding what they last opened as typed links.

The recents type declares what it keeps under `recents`:

- `identity`: the identity the person's collection is stored under, so each person has one.
- `name`: the collection's name.
- `link`: the links' relationship. Each visit writes the list under a generation of its own,
  `<link>.<stamp>.<n>`, the most recent `<link>.<stamp>.0`; the newest generation is the list, and
  a list written as `<link>.<n>` reads as the oldest generation.
- `keep`: how many it keeps.

A link holds nothing: trimming one removes only the link, and what it named stays where it lives.
"""
from __future__ import annotations

import time
from typing import Any, List, Optional, Tuple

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


def _rank(item: dict, link: str) -> Tuple[int, int]:
    """Sort key, most recent first: the newest generation, then the place within it."""
    rel = str(item.get("relationship") or "")
    parts = rel[len(link) + 1:].split(".") if rel.startswith(link + ".") else []
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return -int(parts[0]), int(parts[1])
    if len(parts) == 1 and parts[0].isdigit():
        return 0, int(parts[0])
    return 1, 1 << 30


async def listed(mantle: Any, link: str, recents_id: str, token: Optional[str]) -> List[dict]:
    """The linked artifacts the caller may read, most recent first, each once."""
    return _ordered(await mantle.links(recents_id, link, token=token), link)


def _ordered(links: List[dict], link: str) -> List[dict]:
    items = sorted(links, key=lambda i: _rank(i, link))
    seen: set = set()
    out: List[dict] = []
    for item in items:
        key = _key(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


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
    list is trimmed to what the type keeps.

    The visited artifact is linked first, under a new generation: refused, it raises with the old
    list untouched. The rest follow in order under the same generation, and only then are the
    previous generation's links removed."""
    s = spec(types, content_type)
    link = str(s.get("link") or "recent")
    keep = max(1, int(s.get("keep") or 5))
    links = await mantle.links(recents_id, link, token=token)
    current = _ordered(links, link)
    visited = str((body or {}).get("id") or "")
    if not visited:
        return {"items": current[:keep]}
    stale = sorted({str(i.get("relationship") or "") for i in links} - {""})
    rest = [_key(i) for i in current if _key(i) and _key(i) != visited]
    # Newer than every generation held, so a visit within the same millisecond still supersedes.
    newest = max((-_rank(i, link)[0] for i in links), default=0)
    generation = f"{link}.{max(time.time_ns() // 1_000_000, newest + 1)}"
    await mantle.post("/artifacts", {"container_id": recents_id, "source_artifact_id": visited,
                                     "relationship": f"{generation}.0"}, token=token)
    n = 1
    for aid in rest[:keep - 1]:
        try:
            await mantle.post("/artifacts", {"container_id": recents_id, "source_artifact_id": aid,
                                             "relationship": f"{generation}.{n}"}, token=token)
            n += 1
        except httpx.HTTPStatusError:
            pass        # one opened earlier that is gone or archived since is dropped
    for rel in stale:
        if not rel.startswith(generation):
            await mantle.delete(f"/artifacts/{recents_id}/links/{rel}", token=token)
    return {"items": (await listed(mantle, link, recents_id, token))[:keep]}
