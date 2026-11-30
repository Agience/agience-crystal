"""A saved view: an artifact that names a container by a typed link and keeps the choices it is
viewed with.

The view type declares under `saved_view`:

- `link`: the relationship of the link to the container it views.
- `name`: the name a view takes when none is given; `{title}` is the container's name.

Its context holds the saved choices under `choices` (the `view.run` choices: `apart`, `kinds`,
`hidden_kinds`, `sort`). Running it runs the container's view with those choices, the caller's
own choices winning over them.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import HTTPException

from crystal import views
from crystal.type_registry import TypeRegistry


def spec(types: TypeRegistry, content_type: str) -> dict:
    """The `saved_view` declaration for `content_type`, its own keys winning over inherited ones."""
    out: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("saved_view") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.update(block)
    return out


def _context(item: Optional[dict]) -> dict:
    ctx = (item or {}).get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except ValueError:
            return {}
    return ctx if isinstance(ctx, dict) else {}


def _id(item: Any) -> str:
    return str((item or {}).get("id") or "") if isinstance(item, dict) else ""


async def save(mantle: Any, types: TypeRegistry, content_type: str, body: dict,
               token: Optional[str]) -> dict:
    """Makes a view of `target_id` in `container_id`, keeping `choices`, and links its target."""
    body = body or {}
    target_id = str(body.get("target_id") or "")
    if not target_id:
        raise HTTPException(status_code=422, detail="target_id is required")
    target = await mantle.get_artifact(target_id, token=token)
    if target is None:
        raise HTTPException(status_code=404, detail="Target not found")
    s = spec(types, content_type)
    link = str(s.get("link") or "target")
    title = str(_context(target).get("title") or target.get("name") or "")
    name = str(body.get("name") or str(s.get("name") or "{title} view").replace("{title}", title).strip())
    payload: dict = {"content_type": content_type, "name": name,
                     "context": json.dumps({"title": name, "choices": dict(body.get("choices") or {})})}
    if body.get("container_id"):
        payload["container_id"] = str(body["container_id"])
    made = await mantle.post("/artifacts", payload, token=token)
    view_id = _id(made)
    await mantle.post("/artifacts", {"container_id": view_id, "source_artifact_id": target_id,
                                     "relationship": link}, token=token)
    return made


async def run(mantle: Any, types: TypeRegistry, content_type: str, view_id: str, body: dict,
              token: Optional[str]) -> dict:
    """The viewed container's view under the saved choices, with the caller's own over them."""
    link = str(spec(types, content_type).get("link") or "target")
    targets = await mantle.links(view_id, link, token=token)
    target_id = next((str(t.get("root_id") or t.get("id")) for t in targets
                      if t.get("relationship") == link and (t.get("root_id") or t.get("id"))), "")
    if not target_id:
        raise HTTPException(status_code=404, detail="This view names nothing the caller may read")
    me = await mantle.get_artifact(view_id, token=token)
    choices = dict(_context(me).get("choices") or {})
    body = body or {}
    choices.update(dict(body.get("params") or body))
    out = await views.run(mantle, types, target_id, choices, token)
    return {**out, "target_id": target_id}
