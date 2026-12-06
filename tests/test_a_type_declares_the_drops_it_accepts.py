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


def test_a_collection_adds_what_is_dropped_on_it(registry):
    m = DropMantle()
    got = asyncio.run(make(registry, m).dispatch("c1", "drop", {"ids": ["n1", "p1", "c1", "gone"]},
                                                 token="t"))
    assert got["accepted"] == ["n1", "p1"]
    assert got["refused"] == ["gone"]
    assert got["result"] == {"added": ["n1", "p1"], "refused": []}
    assert m.posts == [{"container_id": "c1", "source_artifact_id": "n1"},
                       {"container_id": "c1", "source_artifact_id": "p1"}]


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
