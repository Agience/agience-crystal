"""A queue is a saved view: it filters a collection by field, orders it by priority then age, and
answers the top item the caller may update. An agent runs it over MCP (`POST /mcp`,
`invoke_operation`), as itself."""
import asyncio
import json
import pathlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from crystal import mcp_server
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
VIEW = "application/vnd.agience.view+json"
COLL = "application/vnd.agience.collection+json"
ITEM = "text/markdown"

QUEUE = {
    "where": {"all": [{"field": "context.state", "equals": "open"},
                      {"field": "context.role", "equals": "dev"}]},
    "order": [{"by": ["context.priority"]}, {"by": ["created_time"]}],
    "top": "update",
}


def item(iid, state, role, priority, created):
    return {"id": iid, "content_type": ITEM, "state": "live", "created_time": created,
            "context": {"content_type": ITEM, "title": iid, "state": state, "role": role,
                        "priority": priority}}


class World:
    """One work collection `q1` and its items; two principals, each a key, each with update on
    some of the items. Both read the collection and the view."""

    ITEMS = [
        item("i1", "open", "dev", "P2", "2026-12-01T00:00:01Z"),
        item("i2", "open", "dev", "P1", "2026-12-01T00:00:03Z"),
        item("i3", "open", "dev", "P1", "2026-12-01T00:00:02Z"),
        item("i4", "working", "dev", "P0", "2026-12-01T00:00:00Z"),
        item("i5", "open", "tester", "P0", "2026-12-01T00:00:00Z"),
    ]
    UPDATE = {"alice-key": {"i1", "i2", "i4"}, "bob-key": {"i3", "i5"}, "carol-key": set()}

    def __init__(self):
        self.made = {"q1": {"id": "q1", "content_type": COLL, "name": "Work"}}
        self.held = {}

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.made.get(aid)

    async def my_access(self, rid, action, *, token=None):
        if action == "read":
            return token in self.UPDATE
        return rid in self.UPDATE.get(token, set())

    async def links(self, aid, name, *, token=None):
        return [{"id": t, "relationship": r} for (v, r), t in self.held.items()
                if v == aid and r == name]

    async def children(self, aid, *, state="live", token=None):
        return [dict(i) for i in self.ITEMS] if aid == "q1" and state == "live" else []

    async def link(self, aid, relationship, target, *, token=None):
        self.held[(aid, relationship)] = target
        return {"id": target, "relationship": relationship}

    async def create(self, body, *, token=None):
        vid = f"v{len(self.made)}"
        self.made[vid] = {"id": vid, **body, "context": json.dumps(body.get("context") or {})}
        return self.made[vid]


@pytest.fixture()
def world():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    w = World()
    d = Dispatcher(w, reg, Topology())
    view = asyncio.run(d.create(VIEW, {"target_id": "q1", "name": "Dev queue", "choices": QUEUE},
                                token="alice-key"))
    app = FastAPI()
    app.state.dispatcher = d
    app.include_router(mcp_server.router)
    return TestClient(app), view["id"]


def call(client, key, view_id, arguments=None):
    r = client.post("/mcp", headers={"Authorization": f"Bearer {key}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "invoke_operation",
                   "arguments": {"artifact_id": view_id, "operation": "view",
                                 "arguments": arguments or {}}}})
    assert r.status_code == 200
    result = r.json()["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


def test_the_queue_shows_only_its_state_and_role_by_priority_then_age(world):
    client, view_id = world
    out, failed = call(client, "alice-key", view_id)
    assert not failed
    assert [a["id"] for a in out["artifacts"]] == ["i3", "i2", "i1"]


def test_each_principal_is_answered_the_top_item_it_may_update(world):
    client, view_id = world
    assert call(client, "alice-key", view_id)[0]["top"]["id"] == "i2"
    assert call(client, "bob-key", view_id)[0]["top"]["id"] == "i3"
    assert call(client, "carol-key", view_id)[0]["top"] is None


def test_the_caller_s_choices_win_over_the_saved_ones(world):
    client, view_id = world
    out, _ = call(client, "bob-key", view_id,
                  {"where": {"field": "context.role", "equals": "tester"}})
    assert [a["id"] for a in out["artifacts"]] == ["i5"]
    assert out["top"]["id"] == "i5"


def test_the_server_lists_its_tool_and_refuses_what_it_does_not_offer(world):
    client, view_id = world
    h = {"Authorization": "Bearer alice-key"}
    tools = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in tools.json()["result"]["tools"]] == ["invoke_operation"]
    unknown = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                                   "params": {"name": "nope", "arguments": {}}})
    assert unknown.json()["error"]["code"] == -32602
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "ping"}).status_code == 401
    out, failed = call(client, "alice-key", "nope")
    assert failed and out["status"] == 404
