"""Titles: what an artifact is called when its writer names it nowhere, as its type declares.

A type declares under `naming`:

- `new`: the title of a new empty artifact its writer named nowhere. `{label}` is the type's
  `ui.label`. It is numbered against the titles beside it ("Untitled Markdown",
  "Untitled Markdown 2", ...): the members of the container it is created in, or, for a top-level
  workspace, the workspaces the caller sees. Its context carries `titled_by: "type"`, so the
  web app's editor names it from its content's first line on save, unless the person names it first.
- `blank_from_content`: a save that blanks the title keeps a name: the first line of the content,
  headings unmarked, else the title it had.

A type's own keys win over inherited ones. Mantle stores what it is given.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, Optional

from crystal.type_registry import TypeRegistry

WORKSPACE = "application/vnd.agience.workspace+json"
#: What a title taken from content is cut to.
FROM_CONTENT_MAX = 80
#: The context key a title `new` gave carries, valued TITLED_BY_TYPE: the title is a placeholder,
#: not one the writer gave, so the editor replaces it with the content's first line once there is one.
TITLED_BY = "titled_by"
TITLED_BY_TYPE = "type"


def spec(types: TypeRegistry, content_type: str) -> dict:
    """The `naming` declaration for `content_type`, its own keys winning over inherited ones."""
    out: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("naming") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.update(block)
    return out


def label(types: TypeRegistry, content_type: str) -> str:
    """The nearest `ui.label` in the type's lineage."""
    for td in types._lineage(content_type):
        ui = td.raw.get("ui") if isinstance(td.raw, dict) else None
        text = str((ui or {}).get("label") or "").strip() if isinstance(ui, dict) else ""
        if text:
            return text
    return "Artifact"


def base(types: TypeRegistry, content_type: str) -> str:
    """The unnumbered title of a new artifact of `content_type`; empty when its type declares none."""
    pattern = str(spec(types, content_type).get("new") or "").strip()
    return pattern.replace("{label}", label(types, content_type)) if pattern else ""


def context_dict(context: Any) -> Optional[Dict[str, Any]]:
    """A context as a dict, or None when it is not a JSON object."""
    if isinstance(context, dict):
        return context
    if not context:
        return {}
    try:
        parsed = json.loads(context)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def shown(doc: Dict[str, Any]) -> str:
    """The title a document is shown by: its context's title, else its filename, else `name`."""
    ctx = context_dict(doc.get("context")) or {}
    return str(ctx.get("title") or ctx.get("filename") or doc.get("name") or "").strip()


def next_free(title: str, existing: Iterable[str]) -> str:
    """`title` if nothing in `existing` takes it, else `title 2`, `title 3`, ...: the first free one."""
    pattern = re.compile(rf"^{re.escape(title)}(?: (\d+))?$", re.IGNORECASE)
    taken = set()
    for t in existing:
        m = pattern.match(str(t or "").strip())
        if m:
            taken.add(int(m.group(1)) if m.group(1) else 1)
    n = 1
    while n in taken:
        n += 1
    return title if n == 1 else f"{title} {n}"


def unnamed(payload: dict) -> bool:
    """A create its writer named nowhere: no name, no title or filename, no content, and not a
    link or an identity."""
    if payload.get("identity") or payload.get("source_artifact_id"):
        return False
    if str(payload.get("name") or "").strip() or str(payload.get("content") or "").strip():
        return False
    ctx = context_dict(payload.get("context"))
    if ctx is None:
        return False
    return not str(ctx.get("title") or ctx.get("filename") or "").strip()


def _with_title(context: Any, title: str, titled_by: Optional[str] = None) -> Any:
    ctx = dict(context_dict(context) or {})
    ctx["title"] = title
    if titled_by:
        ctx[TITLED_BY] = titled_by
    return ctx if isinstance(context, dict) else json.dumps(ctx)


async def _beside(mantle: Any, content_type: str, payload: dict, token: Optional[str]) -> list:
    container = payload.get("container_id")
    if container:
        return [shown(d) for d in await mantle.children(container, token=token)]
    if content_type == WORKSPACE:
        return [shown(d) for d in await mantle.visible(content_type, token=token)]
    return []


async def name_new(mantle: Any, types: TypeRegistry, content_type: str, payload: dict,
                   token: Optional[str]) -> dict:
    """`payload` with a title and name when it is unnamed and its type declares `new`.

    `beside` in `payload` is the titles its caller shows beside the new one. Crystal reads on its
    own server delegation, which opens no person's content key, so the members it reads carry no
    title; it numbers against both. `beside` is the naming's alone and is not passed on."""
    payload = dict(payload)
    shown_beside = [t for t in (payload.pop("beside", None) or []) if isinstance(t, str)]
    title = base(types, content_type)
    if not title or not unnamed(payload):
        return payload
    title = next_free(title, shown_beside + await _beside(mantle, content_type, payload, token))
    out = dict(payload)
    out["name"] = title
    out["context"] = _with_title(payload.get("context"), title, titled_by=TITLED_BY_TYPE)
    return out


def from_content(content: Any, previous: str) -> str:
    """The first line of the content, headings unmarked, else `previous`, else "Untitled"."""
    text = content if isinstance(content, str) else ""
    for line in text.splitlines():
        line = re.sub(r"^#+\s*", "", line).strip()
        if line:
            return line[:FROM_CONTENT_MAX]
    return previous.strip() or "Untitled"


async def save(mantle: Any, types: TypeRegistry, content_type: str, artifact_id: str,
               body: dict, token: Optional[str]) -> Any:
    """Saves `body` to the artifact. When it blanks the title and the type declares
    `blank_from_content`, the title is the content's first line, else the title it had."""
    payload = dict(body or {})
    ctx = context_dict(payload.get("context"))
    blanked = bool(ctx) and "title" in ctx and not str(ctx.get("title") or "").strip()
    if blanked and spec(types, content_type).get("blank_from_content"):
        stored = await mantle.get_artifact(artifact_id, token=token) or {}
        content = payload["content"] if "content" in payload else stored.get("content")
        payload["context"] = _with_title(payload["context"], from_content(content, shown(stored)))
    return await mantle.update(artifact_id, payload, token=token)
