"""A saved view is a view-type artifact: a link to the collection it views and the choices it keeps."""
import asyncio
import json
import pathlib

import pytest
from fastapi import HTTPException

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
VIEW = "application/vnd.agience.view+json"
COLL = "application/vnd.agience.collection+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class ViewMantle:
    """One collection `c1` (two notes, one archived) and the views made of it."""

    def __init__(self):
        self.made = {"c1": {"id": "c1", "content_type": COLL, "name": "Notes"}}
        self.held = {}
        self.posts = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.made.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def links(self, aid, name, *, token=None):
        return [{"id": t, "relationship": r} for (v, r), t in self.held.items()
                if v == aid and (r == name or r.startswith(name + "."))]

    async def children(self, aid, *, state="live", token=None):
        if aid != "c1":
            return []
        if state == "archived":
            return [{"id": "n2", "content_type": "text/plain", "state": "archived", "name": "old"}]
        return [{"id": "n1", "content_type": "text/plain", "state": "live", "name": "new"}]

    async def post(self, path, body, *, token=None):
        self.posts.append(body)
        if "source_artifact_id" in body:
            self.held[(body["container_id"], body["relationship"])] = body["source_artifact_id"]
            return {"id": body["source_artifact_id"]}
        vid = f"v{len(self.made)}"
        self.made[vid] = {"id": vid, **body}
        return self.made[vid]


def make(registry, mantle):
    return Dispatcher(mantle, registry, Topology())


def test_saving_a_view_links_its_collection_and_keeps_its_choices(registry):
    m = ViewMantle()
    d = make(registry, m)
    made = asyncio.run(d.create(VIEW, {"target_id": "c1", "container_id": "w1",
                                       "choices": {"apart": ["archived"]}}, token="t"))
    assert made["name"] == "Notes view"
    assert made["container_id"] == "w1"
    assert json.loads(made["context"])["choices"] == {"apart": ["archived"]}
    assert m.held[(made["id"], "target")] == "c1"


def test_a_saved_view_shows_its_collection_under_its_choices(registry):
    m = ViewMantle()
    d = make(registry, m)
    made = asyncio.run(d.create(VIEW, {"target_id": "c1", "choices": {"apart": ["archived"]}}, token="t"))
    got = asyncio.run(d.dispatch(made["id"], "view", {}, token="t"))
    assert got["target_id"] == "c1"
    assert [a["id"] for a in got["artifacts"]] == ["n2"]
    # The caller's own choice wins over the saved one.
    got = asyncio.run(d.dispatch(made["id"], "view", {"apart": []}, token="t"))
    assert [a["id"] for a in got["artifacts"]] == ["n1"]


def test_a_view_needs_something_to_view(registry):
    d = make(registry, ViewMantle())
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.create(VIEW, {"target_id": ""}, token="t"))
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.create(VIEW, {"target_id": "nope"}, token="t"))
    assert e.value.status_code == 404
