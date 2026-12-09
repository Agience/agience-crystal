"""A type declares the drops it accepts; Crystal keeps those and runs the op the type names."""
import asyncio
import pathlib

import pytest
from fastapi import HTTPException

from crystal import drop
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
COLL = "application/vnd.agience.collection+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class DropMantle:
    """Collection `c1`, an archived collection `c2`, a note `n1` and a plain artifact `p1`."""

    def __init__(self):
        self.made = {
            "c1": {"id": "c1", "content_type": COLL, "state": "live"},
            "c2": {"id": "c2", "content_type": COLL, "state": "archived"},
            "n1": {"id": "n1", "content_type": "text/markdown"},
            "p1": {"id": "p1", "content_type": "application/pdf"},
        }
        self.posts = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.made.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def post(self, path, body, *, token=None):
        self.posts.append(body)
        return {"id": body.get("source_artifact_id")}


def make(registry, mantle):
    return Dispatcher(mantle, registry, Topology())


def test_a_drop_whose_op_is_members_add_writes_no_link(registry):
    """A collection's drop op is the native members.add, written on Crystal's own delegation, so a
    person's drop is refused here and writes nothing: their client adds it in their own session."""
    m = DropMantle()
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, m).dispatch("c1", "drop", {"ids": ["n1", "p1"]}, token="t"))
    assert e.value.status_code == 409
    assert "your own session" in e.value.detail
    assert m.posts == []


def test_a_drop_whose_op_is_not_members_add_still_runs_it():
    """The refusal is for members.add only: a type whose drop names another op still gets it run
    with the accepted ids."""
    class Op:
        kind, target = "native", "view.run"

    class Types:
        def _lineage(self, ct):
            class T:
                raw = {"drop": {"accepts": ["text/*"], "op": "collect"}}
            return [T()]

        def resolve_operation(self, ct, name):
            return Op()

    ran = []

    async def run_op(name, payload):
        ran.append((name, payload))
        return {"ok": True}

    got = asyncio.run(drop.receive(DropMantle(), Types(), "x/y", "c1", {"ids": ["n1", "p1"]}, "t",
                                   run_op))
    assert got["accepted"] == ["n1"] and got["refused"] == ["p1"]
    assert ran == [("collect", {"artifacts": ["n1"]})]
    assert got["result"] == {"ok": True}


def test_an_archived_collection_takes_no_drops(registry):
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, DropMantle()).dispatch("c2", "drop", {"ids": ["n1"]}, token="t"))
    assert e.value.status_code == 409


def test_a_type_without_a_drop_declaration_takes_none(registry):
    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, DropMantle()).dispatch("n1", "drop", {"ids": ["p1"]}, token="t"))
    assert e.value.status_code == 422


def test_accepts_patterns_match_by_family_or_exactly():
    assert drop.accepted("text/markdown; charset=utf-8", ["text/*"])
    assert drop.accepted("application/pdf", ["application/pdf"])
    assert drop.accepted("image/png", ["*/*"])
    assert not drop.accepted("image/png", ["text/*", "application/pdf"])
