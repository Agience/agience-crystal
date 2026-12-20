"""A type declares which of its artifacts are kept; the ops it names are refused on those (409)."""
import asyncio
import pathlib

import pytest
from fastapi import HTTPException

from crystal import kept
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
WS = "application/vnd.agience.workspace+json"
COL = "application/vnd.agience.collection+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class KeptMantle:
    """Ann made her Inbox w1, then w2; Bob made w0, named nothing, then his Inbox w3. Collection c1
    is Ann's first collection."""

    def __init__(self):
        self.calls = []
        self.docs = {
            "w1": {"id": "w1", "content_type": WS, "created_by": "ann", "created_time": "2026-01-01",
                   "context": {"title": "Inbox"}},
            "w2": {"id": "w2", "content_type": WS, "created_by": "ann", "created_time": "2026-02-01",
                   "context": {"title": "Projects"}},
            "w0": {"id": "w0", "content_type": WS, "created_by": "bob", "created_time": "2025-11-09",
                   "context": {"title": ""}},
            "w3": {"id": "w3", "content_type": WS, "created_by": "bob", "created_time": "2026-03-01",
                   "name": "inbox"},
            "c1": {"id": "c1", "content_type": COL, "created_by": "ann", "created_time": "2026-01-01"},
        }

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.docs.get(aid)

    async def visible(self, content_type, *, token=None):
        return [dict(d) for d in self.docs.values() if d["content_type"] == content_type]

    async def my_access(self, rid, action, *, token=None):
        return True

    async def trash(self, aid, *, token=None):
        self.calls.append(("trash", aid))
        return {"id": aid, "state": "archived"}

    async def delete_artifact(self, aid, *, token=None):
        self.calls.append(("delete", aid))
        return {"deleted": [aid]}


def run(registry, m, aid, op):
    return asyncio.run(Dispatcher(m, registry, Topology()).dispatch(aid, op, {}, token="t"))


@pytest.mark.parametrize("op", ["trash", "delete"])
def test_each_person_s_first_workspace_is_refused_trash_and_delete(registry, op):
    m = KeptMantle()
    for aid in ("w1", "w3"):
        with pytest.raises(HTTPException) as e:
            run(registry, m, aid, op)
        assert e.value.status_code == 409 and e.value.detail == "Your Inbox is not trashed or deleted."
    assert m.calls == []


def test_a_version_of_a_kept_artifact_is_kept(registry):
    m = KeptMantle()
    m.docs["v1"] = {"id": "v1", "root_id": "w1", "content_type": WS, "created_by": "ann",
                    "created_time": "2026-04-01"}
    with pytest.raises(HTTPException) as e:
        run(registry, m, "v1", "trash")
    assert e.value.status_code == 409 and m.calls == []


@pytest.mark.parametrize("aid", ["w2", "w0"])
def test_a_later_workspace_and_an_older_one_not_named_inbox_are_trashed_and_deleted(registry, aid):
    m = KeptMantle()
    run(registry, m, aid, "trash")
    run(registry, m, aid, "delete")
    assert m.calls == [("trash", aid), ("delete", aid)]


def test_a_type_that_declares_nothing_kept_keeps_nothing(registry):
    m = KeptMantle()
    assert kept.spec(registry, COL) == {}
    run(registry, m, "c1", "trash")
    assert m.calls == [("trash", "c1")]


def test_the_listing_marks_the_kept_and_drops_what_it_refuses(registry):
    m = KeptMantle()
    docs = [dict(d, allowed_actions=["read", "update", "delete"])
            for d in asyncio.run(m.visible(WS))]
    out = {d["id"]: d for d in asyncio.run(kept.mark(m, registry, WS, docs, "t"))}
    assert out["w1"]["inbox"] and out["w3"]["inbox"]
    assert "inbox" not in out["w2"] and "inbox" not in out["w0"]
    assert out["w1"]["allowed_actions"] == ["read", "update"]
    assert out["w2"]["allowed_actions"] == ["read", "update", "delete"]


def test_first_made_takes_the_oldest_then_the_lowest_id():
    docs = [{"id": "b", "created_by": "x", "created_time": "1"},
            {"id": "a", "created_by": "x", "created_time": "1"},
            {"id": "c", "created_by": "x", "created_time": "0"},
            {"id": "d", "created_time": "0"}]
    assert kept.first_made(docs) == {"c"}
    assert kept.first_made(docs[:2]) == {"a"}


def test_first_made_named_takes_the_oldest_under_that_name():
    docs = [{"id": "a", "created_by": "x", "created_time": "0", "context": {"title": ""}},
            {"id": "b", "created_by": "x", "created_time": "1", "context": {"title": "Desk"}},
            {"id": "c", "created_by": "x", "created_time": "2", "context": {"title": "INBOX"}}]
    assert kept.first_made(docs, "Inbox") == {"c"}
    assert kept.first_made(docs[:2], "Inbox") == set()
