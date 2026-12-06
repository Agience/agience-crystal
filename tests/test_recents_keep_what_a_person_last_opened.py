"""A person's recents are links in their own recents collection, most recent first."""
import asyncio
import pathlib

import httpx
import pytest

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
RECENTS = "application/vnd.agience.recents+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class LinkMantle:
    """Mantle's link surface for one recents collection: a link names an artifact by root."""

    def __init__(self, gone=()):
        self.held = {}
        self.gone = set(gone)
        self.posts = []
        self.deletes = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return {"id": aid, "content_type": RECENTS}

    async def my_access(self, rid, action, *, token=None):
        return True

    async def links(self, aid, name, *, token=None):
        return [{"id": a, "relationship": r} for r, a in self.held.items()
                if r == name or r.startswith(name + ".")]

    async def delete(self, path, *, token=None):
        name = path.rsplit("/", 1)[1]
        self.deletes.append(name)
        for r in [r for r in self.held if r == name or r.startswith(name + ".")]:
            del self.held[r]
        return {"removed": 1}

    async def post(self, path, body, *, token=None):
        self.posts.append(body)
        if "source_artifact_id" not in body:
            return {"id": "mine", "content_type": body["content_type"]}
        if body["source_artifact_id"] in self.gone:
            raise httpx.HTTPStatusError("409", request=httpx.Request("POST", "http://m"),
                                        response=httpx.Response(409))
        self.held[body["relationship"]] = body["source_artifact_id"]
        return {"id": body["source_artifact_id"]}


def visit(d, aid):
    got = asyncio.run(d.dispatch("mine", "visit", {"id": aid}, token="tok"))
    return [i["id"] for i in got["items"]]


def test_a_visit_puts_the_artifact_first_once_and_keeps_five(registry):
    d = Dispatcher(LinkMantle(), registry, Topology())
    for aid in ["a", "b", "c", "d", "e", "f"]:
        visit(d, aid)
    assert visit(d, "c") == ["c", "f", "e", "d", "b"]
    got = asyncio.run(d.dispatch("mine", "view", {"id": "z"}, token="tok"))
    assert [i["id"] for i in got["items"]] == ["c", "f", "e", "d", "b"]


def test_one_opened_earlier_and_gone_since_is_dropped(registry):
    m = LinkMantle()
    d = Dispatcher(m, registry, Topology())
    visit(d, "a")
    visit(d, "b")
    m.gone.add("a")
    assert visit(d, "c") == ["c", "b"]


def test_the_visited_artifact_must_link(registry):
    d = Dispatcher(LinkMantle(gone={"x"}), registry, Topology())
    with pytest.raises(Exception):
        visit(d, "x")


def test_a_person_s_recents_are_found_by_the_type_s_identity(registry):
    m = LinkMantle()
    got = asyncio.run(Dispatcher(m, registry, Topology()).create(RECENTS, {}, token="tok"))
    assert got["id"] == "mine"
    assert m.posts == [{"content_type": RECENTS, "identity": "recents", "name": "Recents"}]


def test_a_refused_visit_leaves_the_old_recents_intact(registry):
    m = LinkMantle()
    d = Dispatcher(m, registry, Topology())
    for aid in ["a", "b", "c"]:
        visit(d, aid)
    m.gone.add("x")
    deletes = len(m.deletes)
    with pytest.raises(Exception, match="409"):
        visit(d, "x")
    assert len(m.deletes) == deletes, "nothing was removed before the visited artifact linked"
    got = asyncio.run(d.dispatch("mine", "view", {}, token="tok"))
    assert [i["id"] for i in got["items"]] == ["c", "b", "a"]


def test_a_list_written_the_old_way_reads_as_the_oldest_and_is_replaced(registry):
    m = LinkMantle()
    m.held.update({"recent.0": "b", "recent.1": "a"})
    d = Dispatcher(m, registry, Topology())
    assert visit(d, "c") == ["c", "b", "a"]
    assert not any(r in m.held for r in ("recent.0", "recent.1"))
