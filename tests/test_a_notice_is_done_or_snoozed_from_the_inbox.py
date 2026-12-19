"""A notice in a person's Inbox is done, and the artifact it is about records it when they may update
it, or snoozed until a time (Pharos design/reminders.md, 'Done, snooze and open')."""
import asyncio
import json
import pathlib

import pytest
from fastapi import HTTPException

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
NOTICE = "application/vnd.agience.notice+json"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class World:
    def __init__(self, may_update=True):
        self.nodes = {
            "n1": {"id": "n1", "content_type": NOTICE, "created_by": "bo", "allowed_actions": ["read", "update"],
                   "context": json.dumps({"title": "Furnace filter", "about": "todo-1", "state": "due",
                                          "status": "open"})},
            "todo-1": {"id": "todo-1", "content_type": "text/markdown",
                       "allowed_actions": ["read", "update"] if may_update else ["read"],
                       "context": json.dumps({"title": "Home to-dos"})},
        }
        self.writes = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.nodes.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def update(self, aid, body, *, token=None, if_match=None):
        self.writes.append((aid, body["context"]))
        self.nodes[aid] = {**self.nodes[aid], "context": json.dumps(body["context"])}
        return self.nodes[aid]


def run(registry, world, op, body=None):
    return asyncio.run(Dispatcher(world, registry, Topology()).dispatch("n1", op, body or {}, token="t"))


def test_done_closes_the_notice_and_the_artifact_records_it(registry):
    w = World()
    assert run(registry, w, "done") == {"done": "n1", "recorded": True}
    last = json.loads(w.nodes["todo-1"]["context"])["last_done"]
    assert last["by"] == "bo" and last["at"].endswith("Z")
    assert json.loads(w.nodes["n1"]["context"])["status"] == "done"


def test_done_without_update_on_the_artifact_closes_only_the_notice(registry):
    w = World(may_update=False)
    assert run(registry, w, "done")["recorded"] is False
    assert [aid for aid, _ in w.writes] == ["n1"]


def test_snooze_puts_it_away_until_a_time(registry):
    w = World()
    run(registry, w, "snooze", {"until": "2026-12-19T09:00:00-05:00"})
    ctx = json.loads(w.nodes["n1"]["context"])
    assert (ctx["status"], ctx["snoozed_until"]) == ("snoozed", "2026-12-19T09:00:00-05:00")
    with pytest.raises(HTTPException):
        run(registry, w, "snooze", {"until": "tomorrow"})


def test_the_notice_type_comes_back_open_when_its_snooze_ends(registry):
    flow = json.loads((TYPES / "application" / "vnd.agience.notice+json" / "type.json").read_text())["workflow"]
    assert {"on": "due", "due": {"field": "snoozed_until", "to": "open"}} in flow["rules"]
