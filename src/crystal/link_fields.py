"""Link fields: a field a type declares with `"editor": "link"` holds another artifact's id.

The field may name its vocabulary as `x-content-types`, the content types it may point to (`*/*`,
`text/*` or exact). A write through the type's `create` or `update` operation is checked here:
each link field it sets must name an artifact the caller can read and, when the field names a
vocabulary, one of those types. Otherwise the write is refused with 422 naming the field, and
nothing is written. An empty value clears the link and is not checked.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx
from fastapi import HTTPException

from crystal.drop import accepted
from crystal.type_registry import TypeRegistry


def declared(types: TypeRegistry, content_type: str) -> Dict[str, List[str]]:
    """Each link field of `content_type` as a dotted path, with its vocabulary (empty: any type)."""
    schema: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("context_schema") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            schema.update(block)
    return dict(_walk(schema, ""))


def _walk(props: dict, prefix: str) -> Iterator[Tuple[str, List[str]]]:
    for name, field in props.items():
        if not isinstance(field, dict):
            continue
        path = f"{prefix}{name}"
        if field.get("editor") == "link":
            yield path, [str(c) for c in field.get("x-content-types") or []]
        inner = field.get("properties")
        if isinstance(inner, dict):
            yield from _walk(inner, path + ".")


def _context_of(body: dict) -> dict:
    out: dict = {}
    raw = (body or {}).get("context")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if isinstance(raw, dict):
        out.update(raw)
    patch = (body or {}).get("context_patch")
    if isinstance(patch, dict):
        out.update(patch)
    return out


def _value(ctx: dict, path: str) -> Optional[Any]:
    node: Any = ctx
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


async def _readable(mantle: Any, value: Any, token: Optional[str]) -> Optional[dict]:
    if not isinstance(value, str):
        return None
    try:
        return await mantle.get_artifact(value, token=token)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403, 404):
            return None
        raise


async def check(mantle: Any, types: TypeRegistry, content_type: str, body: dict,
                token: Optional[str]) -> None:
    """Refuses with 422 a write that sets a link field outside its vocabulary."""
    fields = declared(types, content_type)
    if not fields:
        return
    ctx = _context_of(body)
    for path, vocabulary in fields.items():
        value = _value(ctx, path)
        if value in (None, ""):
            continue
        target = await _readable(mantle, value, token)
        if target is None:
            raise HTTPException(status_code=422, detail={
                "field": path, "error": "The linked artifact does not exist or you cannot read it"})
        ct = str(target.get("content_type") or "")
        if vocabulary and not accepted(ct, vocabulary):
            raise HTTPException(status_code=422, detail={
                "field": path, "error": f"This field links to {', '.join(vocabulary)}, not {ct}",
                "accepts": vocabulary})
