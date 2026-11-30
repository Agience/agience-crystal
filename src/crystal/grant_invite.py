"""An invite as an artifact (FR-004): the record of an invite Origin made, kept in the inviter's own
container and read by the person it names.

Origin makes the invite, in the inviter's Origin session, and answers its id. Creating this artifact
names that id and the container it goes in. What it records about the invite (the resource and the
actions) is read from the invite's own grant row in Mantle with the inviter's token, never from the
request, so the role the invitee is offered is the one Origin holds. The inviter's session then asks
Origin to let the invitee read it (`POST /auth/me/authority/invites/{id}/record`).

Accepting and declining change authority, so they are carried out in the invitee's own Origin
session, never here: the type declares them as `origin_session` operations with the Origin path
they take, and Crystal answers a request for one with that path.

The Inbox shows `offered`: the invites the caller may read but not change, which are the ones made
for them rather than by them.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import HTTPException

from crystal.type_registry import TypeRegistry

#: The invite type.
CONTENT_TYPE = "application/vnd.agience.grant-invite+json"

#: The CRUDEASIO actions, in the order a grant row carries them as `can_<action>`.
ACTIONS = ("create", "read", "update", "delete", "evict", "invoke", "add", "share", "admin")


def _context(item: Optional[dict]) -> dict:
    ctx = (item or {}).get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except ValueError:
            return {}
    return ctx if isinstance(ctx, dict) else {}


def actions_of(grant: dict) -> list:
    """The actions a grant row carries."""
    return [a for a in ACTIONS if grant.get(f"can_{a}")]


async def create(mantle: Any, types: TypeRegistry, content_type: str, body: dict,
                 token: Optional[str]) -> dict:
    """The invite `invite_id` recorded as an artifact in `container_id`, from Origin's own row."""
    body = body or {}
    invite_id = str(body.get("invite_id") or "")
    container_id = str(body.get("container_id") or "")
    if not invite_id or not container_id:
        raise HTTPException(status_code=422, detail="invite_id and container_id are required")
    grant = await mantle.grant(invite_id, token=token)
    if grant is None or grant.get("grantee_type") != "invite":
        raise HTTPException(status_code=404, detail="no invite with this id that you made")
    if grant.get("state") != "active" or grant.get("effect", "allow") != "allow":
        raise HTTPException(status_code=409, detail="this invite is no longer live")
    resource_id = str(grant.get("resource_id") or "")
    resource = await mantle.get_artifact(resource_id, token=token) if resource_id else None
    if resource is None:
        raise HTTPException(status_code=404, detail="the invite's resource is not one you can read")
    resource_name = str(_context(resource).get("title") or resource.get("name") or "a shared item")
    title = f"Invite to {resource_name}"
    record = {"title": title, "invite_id": invite_id, "resource_id": resource_id,
              "resource_name": resource_name, "actions": actions_of(grant),
              "expires_at": grant.get("expires_at")}
    return await mantle.post("/artifacts", {"content_type": content_type, "name": title,
                                            "container_id": container_id,
                                            "context": json.dumps(record)}, token=token)


def _offered_item(item: dict) -> dict:
    ctx = _context(item)
    return {"id": item.get("id"), "invite_id": ctx.get("invite_id"),
            "resource_id": ctx.get("resource_id"), "resource_name": ctx.get("resource_name"),
            "actions": list(ctx.get("actions") or []), "expires_at": ctx.get("expires_at"),
            "from": item.get("created_by")}


async def offered(mantle: Any, content_type: str, token: Optional[str]) -> dict:
    """The invites the caller may read and not change: those made for them, not by them."""
    readable = await mantle.listed(content_type, action="read", token=token)
    theirs = {str(i.get("id")) for i in await mantle.listed(content_type, action="update",
                                                            token=token)}
    return {"items": [_offered_item(i) for i in readable if str(i.get("id")) not in theirs]}


def session_op(op: Any, artifact: dict) -> dict:
    """What an `origin_session` operation is: the Origin path the person's own session takes,
    filled from what the artifact records."""
    ctx = _context(artifact)
    path = str(op.target or "")
    for key in ("invite_id", "resource_id"):
        value = str(ctx.get(key) or "")
        if "{" + key + "}" in path and not value:
            raise HTTPException(status_code=409, detail=f"this artifact records no {key}")
        path = path.replace("{" + key + "}", value)
    return {"origin_session": {"method": "POST", "path": path}}
