"""Drops: what an artifact does with the artifacts dropped on it, as its type declares.

A type declares under `drop`:

- `accepts`: the content types it takes (`*/*`, `text/*` or exact); without it, it takes no drops.
- `op`: the operation run on it with the accepted ids as `artifacts`.
- `label`: what the drop zone says.

Dropping sends the ids; this keeps those whose type is accepted and runs the op with them. An id
the caller cannot read, or of a type not accepted, is refused and named in the answer.

An artifact's operators are the other side of a drop: the members of the containers holding it
whose type takes it as a drop, that the caller may invoke (`offered`). Running one is that
operator's `drop` op with the artifact's id, so it keeps every check a drop keeps.

A drop whose op is the native `members.add` is not run here. That op writes on Crystal's own
delegation, which Origin allows only as a link that conducts nothing, so a person's drop written
here would list the artifact to a collaborator who cannot open it. The person's client adds such a
drop in their own session, through the one membership call every other add uses, and this answers
409 to a drop sent for it.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, List, Optional

import httpx

from fastapi import HTTPException

from crystal.type_registry import TypeRegistry


def spec(types: TypeRegistry, content_type: str) -> dict:
    """The `drop` declaration for `content_type`, its own keys winning over inherited ones."""
    out: dict = {}
    for td in reversed(types._lineage(content_type)):
        block = td.raw.get("drop") if isinstance(td.raw, dict) else None
        if isinstance(block, dict):
            out.update(block)
    return out


def accepted(content_type: str, accepts: List[str]) -> bool:
    """Whether `content_type` matches one of the `accepts` patterns."""
    ct = (content_type or "").split(";")[0].strip().lower()
    for pattern in accepts:
        p = str(pattern).strip().lower()
        if p == "*/*" or (p.endswith("/*") and ct.startswith(p[:-1])) or p == ct:
            return True
    return False


def _ids(body: dict) -> List[str]:
    raw = (body or {}).get("ids")
    seen: List[str] = []
    for i in raw if isinstance(raw, list) else []:
        s = str(i or "")
        if s and s not in seen:
            seen.append(s)
    return seen


async def receive(mantle: Any, types: TypeRegistry, content_type: str, artifact_id: str,
                  body: dict, token: Optional[str],
                  run_op: Callable[[str, dict], Awaitable[Any]]) -> dict:
    """Runs the declared op on `artifact_id` with the dropped `ids` its type accepts."""
    s = spec(types, content_type)
    accepts = [str(a) for a in s.get("accepts") or []]
    op = str(s.get("op") or "")
    if not accepts or not op:
        raise HTTPException(status_code=422, detail="This artifact takes no drops")
    me = await mantle.get_artifact(artifact_id, token=token)
    if (me or {}).get("state") == "archived":
        raise HTTPException(status_code=409, detail="An archived artifact takes no drops")
    if _adds_members(types, content_type, op):
        raise HTTPException(status_code=409, detail=(
            "A drop that adds members is written in your own session: add them through the "
            "collection's membership call"))
    keep: List[str] = []
    refused: List[str] = []
    for aid in _ids(body):
        if aid == artifact_id or aid == str((me or {}).get("root_id") or ""):
            continue
        item = await mantle.get_artifact(aid, token=token)
        if item is not None and accepted(str(item.get("content_type") or ""), accepts):
            keep.append(aid)
        else:
            refused.append(aid)
    out: dict = {"accepted": keep, "refused": refused, "accepts": accepts}
    if not keep:
        return out
    payload: dict = {"artifacts": keep}
    if (body or {}).get("workspace_id"):
        payload["workspace_id"] = str(body["workspace_id"])
    out["result"] = await run_op(op, payload)
    return out


def _adds_members(types: TypeRegistry, content_type: str, op: str) -> bool:
    """Whether the drop op `op` of `content_type` is the native `members.add`."""
    declared = types.resolve_operation(content_type, op)
    return declared is not None and declared.kind == "native" and declared.target == "members.add"


async def offered(mantle: Any, types: TypeRegistry, artifact_id: str,
                  token: Optional[str]) -> dict:
    """`artifact_id`'s operators: each live member of a container holding it, that the caller
    reads and may invoke, whose type's drop accepts the artifact's type and runs here. Answers
    `{operators}`, each with its `id`, `title`, `content_type` and drop `label`, in the order the
    containers hold them."""
    me = await mantle.get_artifact(artifact_id, token=token)
    if me is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    content_type = str(me.get("content_type") or "")
    seen = {artifact_id}
    out: List[dict] = []
    for container in await mantle.holders(artifact_id, token=token):
        for item in await mantle.children(container, token=token):
            oid = str(item.get("id") or "")
            if oid in seen:
                continue
            seen.add(oid)
            item_type = str(item.get("content_type") or "")
            s = spec(types, item_type)
            op = str(s.get("op") or "")
            if (op and "invoke" in (item.get("allowed_actions") or [])
                    and accepted(content_type, [str(a) for a in s.get("accepts") or []])
                    and not _adds_members(types, item_type, op)):
                out.append({"id": oid, "title": item.get("name") or "", "content_type": item_type,
                            "label": str(s.get("label") or "")})
    return {"operators": out}


async def add_members(mantle: Any, container_id: str, body: dict, token: Optional[str]) -> dict:
    """Adds each of `artifacts` to `container_id` as a member. Answers `{added, refused}`: the ids
    Mantle added, and each it refused with its reason, so a retry sends only the refused ones."""
    added: List[str] = []
    refused: List[dict] = []
    for aid in [str(a) for a in (body or {}).get("artifacts") or [] if a]:
        try:
            await mantle.place(container_id, aid, token=token)
        except httpx.HTTPStatusError as exc:
            refused.append({"id": aid, "reason": _reason(exc)})
            continue
        added.append(aid)
    return {"added": added, "refused": refused}


def _reason(exc: "httpx.HTTPStatusError") -> str:
    """Mantle's `detail` for a refused write, else its status."""
    try:
        detail = exc.response.json().get("detail")
    except Exception:                                                 # noqa: BLE001
        detail = None
    return str(detail) if detail else f"refused ({exc.response.status_code})"
