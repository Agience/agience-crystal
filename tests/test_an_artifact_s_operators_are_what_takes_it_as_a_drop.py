"""An artifact's operators: the members of the collections holding it whose type takes it as a
drop and that the caller may invoke. Running one is that operator's drop with the artifact."""
import asyncio
import pathlib

import pytest

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
COLL = "application/vnd.agience.collection+json"
PDF_ONLY = "application/vnd.test.pdf-reader+json"
ANY = "application/vnd.test.any-runner+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    reg.register({"content_type": PDF_ONLY, "inherits": ["*/*"],
                       "drop": {"accepts": ["application/pdf"], "op": "read", "label": "Read it"}})
    reg.register({"content_type": ANY, "inherits": ["*/*"],
                       "drop": {"accepts": ["*/*"], "op": "read", "label": "Run on it"}})
    return reg


def node(aid, ct, actions=("read", "invoke"), name=None):
    return {"id": aid, "content_type": ct, "allowed_actions": list(actions), "name": name or aid}


class World:
    """Note `n1` sits in collection `c1`. `c1` holds a runner of any type, one that takes only
    PDFs, one the caller may only read, and a nested collection. `c2`, which does not hold `n1`,
    holds another runner."""

    def __init__(self):
        self.nodes = {"n1": node("n1", "text/markdown")}
        self.held = {"n1": ["c1"]}
        self.members = {
            "c1": [node("n1", "text/markdown"), node("any", ANY, name="Summarize"),
                   node("pdf", PDF_ONLY), node("ro", ANY, actions=("read",)),
                   node("sub", COLL)],
            "c2": [node("elsewhere", ANY)],
        }

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.nodes.get(aid)

    async def holders(self, aid, *, token=None):
        return self.held.get(aid, [])

    async def children(self, cid, *, state="live", token=None):
        return self.members.get(cid, [])


def offered(registry, world, aid="n1"):
    d = Dispatcher(world, registry, Topology())
    return asyncio.run(d.dispatch(aid, "operators", {}, token="t"))["operators"]


def test_an_artifact_lists_what_in_its_collections_takes_it_as_a_drop(registry):
    ops = offered(registry, World())
    assert ops == [{"id": "any", "title": "Summarize", "content_type": ANY, "label": "Run on it"}]


def test_an_operator_held_by_a_collection_that_does_not_hold_it_is_not_listed(registry):
    assert "elsewhere" not in [o["id"] for o in offered(registry, World())]


def test_an_operator_whose_drop_does_not_accept_its_type_is_not_listed(registry):
    world = World()
    assert "pdf" not in [o["id"] for o in offered(registry, world)]
    world.nodes["p1"] = node("p1", "application/pdf")
    world.held["p1"] = ["c1"]
    assert "pdf" in [o["id"] for o in offered(registry, world, "p1")]


def test_an_operator_the_caller_may_not_invoke_is_not_listed(registry):
    assert "ro" not in [o["id"] for o in offered(registry, World())]


def test_a_collection_whose_drop_adds_members_is_no_operator(registry):
    """A collection's drop adds a member in the person's own session, not here, so it is not run
    as an operator."""
    assert "sub" not in [o["id"] for o in offered(registry, World())]
