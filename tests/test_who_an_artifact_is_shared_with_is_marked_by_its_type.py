"""Who an artifact is shared with: the grants the caller listed, each marked as the types declare."""
import asyncio
import pathlib

import pytest

from crystal import views
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
NOTE = "text/markdown"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class OneArtifact:
    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return {"id": aid, "content_type": NOTE}

    async def my_access(self, rid, action, *, token=None):
        return True


def grant(gid, kind, state="active", claims=0, most=None):
    return {"id": gid, "grantee_type": kind, "state": state, "claims_count": claims, "max_claims": most}


def marked(registry, grants):
    got = asyncio.run(Dispatcher(OneArtifact(), registry, Topology()).dispatch(
        "note", "members", {"grants": grants}, token="tok"))
    return [(m["id"], m["mark"]) for m in got["members"]]


def test_each_grant_is_marked_in_the_order_listed(registry):
    grants = [
        grant("person", "user"),
        grant("waiting", "invite", claims=0, most=1),
        grant("declined", "invite", state="retired", claims=0, most=1),
        grant("accepted", "invite", claims=1, most=1),
        grant("revoked", "user", state="retired"),
        grant("used-up", "invite", state="retired", claims=1, most=1),
        grant("link", "anonymous"),
    ]
    assert marked(registry, grants) == [("person", "member"), ("waiting", "invited"),
                                        ("declined", "declined")]


def test_an_invite_with_no_claim_limit_is_waiting_however_often_claimed(registry):
    assert marked(registry, [grant("open", "invite", claims=4, most=None)]) == [("open", "invited")]


def test_a_member_keeps_every_field_it_was_listed_with(registry):
    got = asyncio.run(Dispatcher(OneArtifact(), registry, Topology()).dispatch(
        "note", "members", {"grants": [{**grant("p", "user"), "name": "Pat"}]}, token="tok"))
    assert got["members"] == [{**grant("p", "user"), "name": "Pat", "mark": "member"}]


@pytest.mark.parametrize("value,bound,want", [
    (2, 1, True), (1, 1, True), (0, 1, False), (1, None, False), (None, 1, False), (True, 1, False),
])
def test_reaches_holds_when_a_number_is_at_least_the_other(value, bound, want):
    assert views.holds({"field": "a", "reaches": "b"}, {"a": value, "b": bound}) is want
