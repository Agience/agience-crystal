"""An invite is an artifact (FR-004): recorded from Origin's own invite row, shown in the invitee's
Inbox, and accepted or declined only in the person's own Origin session."""
import asyncio
import json
import pathlib

import pytest
from fastapi import HTTPException

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
INVITE = "application/vnd.agience.grant-invite+json"
WS = "application/vnd.agience.workspace+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


def row(**changes):
    base = {"resource_id": "doc1", "grantee_type": "invite", "granted_by": "ann", "effect": "allow",
            "state": "active", "expires_at": "2026-12-01T00:00:00Z", "can_read": True,
            "can_update": True, "can_admin": False}
    base.update(changes)
    return base


class InviteMantle:
    """Ann's document `doc1`, her invite `inv-1` to it, and the invite artifacts each caller sees."""

    def __init__(self, grants=None):
        self.grants = {"inv-1": row()} if grants is None else grants
        self.made = {"doc1": {"id": "doc1", "content_type": "text/plain", "name": "doc1",
                              "context": json.dumps({"title": "Plans"})},
                     "inbox": {"id": "inbox", "content_type": WS, "name": "Inbox"}}
        self.readable = {}   # token -> artifact ids readable
        self.changeable = {}  # token -> artifact ids changeable
        self.posts = []

    async def grant(self, gid, *, token=None):
        return self.grants.get(gid)

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.made.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def listed(self, ct, *, action="read", token=None):
        ids = (self.readable if action == "read" else self.changeable).get(token, ())
        return [self.made[i] for i in ids if self.made[i].get("content_type") == ct]

    async def create(self, body, *, token=None):
        self.posts.append(body)
        aid = f"a{len(self.made)}"
        # The client answers a context as its JSON string; a core node names no author.
        self.made[aid] = {"id": aid, **body, "context": json.dumps(body.get("context") or {})}
        return self.made[aid]


def make(registry, mantle):
    return Dispatcher(mantle, registry, Topology())


def test_an_invite_records_what_origin_holds_not_what_the_request_says(registry):
    m = InviteMantle()
    made = asyncio.run(make(registry, m).create(
        INVITE, {"invite_id": "inv-1", "container_id": "sent", "actions": ["admin"],
                 "resource_id": "elsewhere"}, token="ann"))
    record = json.loads(made["context"])
    assert made["container_id"] == "sent" and made["name"] == "Invite to Plans"
    assert record["resource_id"] == "doc1" and record["actions"] == ["read", "update"]
    assert record["invite_id"] == "inv-1" and record["expires_at"] == "2026-12-01T00:00:00Z"


@pytest.mark.parametrize("grants,status", [
    ({}, 404),
    ({"inv-1": row(grantee_type="user")}, 404),
    ({"inv-1": row(state="revoked")}, 409),
    ({"inv-1": row(effect="deny")}, 409),
])
def test_only_a_live_invite_the_caller_may_see_is_recorded(registry, grants, status):
    m = InviteMantle(grants)
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, m).create(
            INVITE, {"invite_id": "inv-1", "container_id": "sent"}, token="ann"))
    assert e.value.status_code == status and not m.posts


def test_an_invite_needs_its_id_and_its_container(registry):
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, InviteMantle()).create(INVITE, {"invite_id": "inv-1"}, token="ann"))
    assert e.value.status_code == 422


def test_the_inbox_shows_invites_made_for_the_caller_not_by_them(registry):
    m = InviteMantle()
    d = make(registry, m)
    sent = asyncio.run(d.create(INVITE, {"invite_id": "inv-1", "container_id": "sent"}, token="ann"))
    m.readable = {"ann": [sent["id"]], "bob": [sent["id"]]}
    m.changeable = {"ann": [sent["id"]]}
    bob = asyncio.run(d.dispatch("inbox", "invites", {}, token="bob"))
    assert [i["invite_id"] for i in bob["items"]] == ["inv-1"]
    assert bob["items"][0]["resource_name"] == "Plans" and bob["items"][0]["from"] == "ann"
    ann = asyncio.run(d.dispatch("inbox", "invites", {}, token="ann"))
    assert ann["items"] == []


@pytest.mark.parametrize("op,path", [
    ("accept", "/auth/me/authority/invites/inv-1/accept"),
    ("decline", "/auth/me/authority/invites/inv-1/decline"),
])
def test_an_authority_change_is_named_for_the_origin_session_never_made_here(registry, op, path):
    m = InviteMantle()
    d = make(registry, m)
    sent = asyncio.run(d.create(INVITE, {"invite_id": "inv-1", "container_id": "sent"}, token="ann"))
    m.posts.clear()
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.dispatch(sent["id"], op, {"role": "admin"}, token="bob"))
    assert e.value.status_code == 409
    assert e.value.detail["origin_session"] == {"method": "POST", "path": path}
    assert not m.posts


def test_an_invite_is_revoked_as_its_grant_at_mantle_not_through_the_record(registry):
    """The owner revokes an invite as the grant it is, at Mantle on their proof; the record names
    no revoke of its own, so no path leads to Origin's grant routes."""
    m = InviteMantle()
    d = make(registry, m)
    sent = asyncio.run(d.create(INVITE, {"invite_id": "inv-1", "container_id": "sent"}, token="ann"))
    m.posts.clear()
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.dispatch(sent["id"], "revoke", {}, token="ann"))
    assert "is not declared" in str(e.value.detail) and not m.posts


def test_an_artifact_that_records_no_invite_names_no_path(registry):
    m = InviteMantle()
    m.made["bare"] = {"id": "bare", "content_type": INVITE, "context": "{}"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, m).dispatch("bare", "accept", {}, token="bob"))
    assert e.value.status_code == 409 and "invite_id" in e.value.detail
