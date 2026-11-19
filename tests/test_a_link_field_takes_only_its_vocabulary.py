"""A link field a type declares names the types it may point to. A write through the type's
`update` or `create` operation that sets it outside that vocabulary is refused with 422 naming the
field, and nothing reaches Mantle; inside it the write goes through."""
import asyncio
import json
import pathlib

import pytest
from fastapi import HTTPException

from crystal import link_fields
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
TIMER = "application/vnd.example.timer+json"
FLOW = "application/vnd.agience.transform+json"
CRUD = {"enabled": True, "dispatch": {"kind": "artifact_crud"}}
DEF = {
    "content_type": TIMER,
    "operations": {"update": CRUD, "create": CRUD},
    "context_schema": {
        "timer": {"type": "object", "properties": {
            "target": {"type": "object", "properties": {
                "artifact_id": {"type": "string", "editor": "link", "x-content-types": [FLOW]}}},
            "results_to": {"type": "string", "editor": "link"},
        }},
    },
}


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    reg.register(DEF, server="example")
    return reg


class LinkMantle:
    def __init__(self):
        self.made = {
            "t1": {"id": "t1", "content_type": TIMER},
            "w1": {"id": "w1", "content_type": FLOW},
            "n1": {"id": "n1", "content_type": "text/markdown"},
        }
        self.writes = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.made.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def patch(self, path, body, *, token=None):
        self.writes.append(("patch", path, body))
        return {"id": path.rsplit("/", 1)[-1]}

    async def post(self, path, body, *, token=None):
        self.writes.append(("post", path, body))
        return {"id": "new"}


def _update(registry, m, timer):
    body = {"context": json.dumps({"timer": timer})}
    return asyncio.run(Dispatcher(m, registry, Topology()).dispatch("t1", "update", body, token="t"))


def test_the_type_s_link_fields_are_read_from_its_schema(registry):
    assert link_fields.declared(registry, TIMER) == {
        "timer.target.artifact_id": [FLOW], "timer.results_to": []}


def test_a_link_inside_its_vocabulary_is_written(registry):
    m = LinkMantle()
    _update(registry, m, {"target": {"artifact_id": "w1"}, "results_to": "n1"})
    assert [w[:2] for w in m.writes] == [("patch", "/artifacts/t1")]


def test_a_link_outside_its_vocabulary_is_a_422_naming_the_field(registry):
    m = LinkMantle()
    with pytest.raises(HTTPException) as e:
        _update(registry, m, {"target": {"artifact_id": "n1"}})
    assert e.value.status_code == 422
    assert e.value.detail["field"] == "timer.target.artifact_id"
    assert m.writes == []


def test_a_link_to_an_artifact_the_caller_cannot_read_is_a_422(registry):
    m = LinkMantle()
    with pytest.raises(HTTPException) as e:
        _update(registry, m, {"target": {"artifact_id": "w1"}, "results_to": "gone"})
    assert e.value.status_code == 422 and e.value.detail["field"] == "timer.results_to"
    assert m.writes == []


def test_an_empty_link_clears_it_unchecked(registry):
    m = LinkMantle()
    _update(registry, m, {"target": {"artifact_id": ""}})
    assert len(m.writes) == 1


def test_create_is_checked_too(registry):
    m = LinkMantle()
    body = {"container_id": "c", "context": {"timer": {"target": {"artifact_id": "n1"}}}}
    with pytest.raises(HTTPException) as e:
        asyncio.run(Dispatcher(m, registry, Topology()).create(TIMER, body, token="t"))
    assert e.value.status_code == 422 and m.writes == []


def test_a_context_patch_is_checked(registry):
    m = LinkMantle()
    body = {"context_patch": {"timer": {"target": {"artifact_id": "n1"}}}}
    with pytest.raises(HTTPException) as e:
        asyncio.run(Dispatcher(m, registry, Topology()).dispatch("t1", "update", body, token="t"))
    assert e.value.status_code == 422
