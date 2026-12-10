"""With the core on, `/marks` and `/types/visible` read core nodes through `/core/visible`, never
`/artifacts/visible`: two core collections with one name are told apart, and the core Inbox
workspace (each person's first) is marked (B-6888)."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from crystal.main import app
from crystal.mantle import MantleClient
from crystal.type_registry import TypeRegistry

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types" / "application"
WORKSPACE = "application/vnd.agience.workspace+json"
COLLECTION = "application/vnd.agience.collection+json"


def _registry() -> TypeRegistry:
    registry = TypeRegistry()
    for name in ("vnd.agience.collection+json", "vnd.agience.workspace+json"):
        assert registry.register(json.loads((TYPES / name / "type.json").read_text("utf-8")))
    return registry


def _node(nid, content_type, title, by, made):
    return {"id": nid, "content_type": content_type, "context": {"title": title}, "created_by": by,
            "created_at": made, "updated_at": made, "state": "live", "version": 1,
            "allowed_actions": ["read", "update", "trash", "delete"]}


def _core(nodes):
    """A MantleClient whose Mantle answers only the core: each path asked is kept."""
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path != "/core/visible":
            return httpx.Response(404, json={"detail": "not on the core"})
        want = request.url.params.get("content_type")
        return httpx.Response(200, json={"items": [n for n in nodes if n["content_type"] == want]})

    client = MantleClient("http://mantle.test")
    client._client = httpx.AsyncClient(base_url="http://mantle.test", transport=httpx.MockTransport(answer))
    return client, asked


def _get(path, content_type):
    return TestClient(app).get(path, params={"content_type": content_type},
                               headers={"Authorization": "Bearer opaque"})


def test_marks_tell_apart_two_core_collections_with_one_name():
    app.state.types = _registry()
    app.state.mantle, asked = _core([_node("a", COLLECTION, "Notes", "u1", 100),
                                     _node("b", COLLECTION, "Notes", "u2", 200),
                                     _node("c", COLLECTION, "Plans", "u1", 300)])
    r = _get("/marks", COLLECTION)
    assert r.status_code == 200, r.text
    marks = r.json()["marks"]
    assert set(marks) == {"a", "b"} and all(m.get("name_shared") for m in marks.values())
    assert asked and set(asked) == {"/core/visible"}


def test_types_visible_marks_the_core_inbox_workspace():
    app.state.types = _registry()
    app.state.mantle, asked = _core([_node("w2", WORKSPACE, "Later", "u1", 200),
                                     _node("w1", WORKSPACE, "Inbox", "u1", 100)])
    r = _get("/types/visible", WORKSPACE)
    assert r.status_code == 200, r.text
    items = {i["id"]: i for i in r.json()["items"]}
    assert items["w1"].get("inbox") is True and not items["w2"].get("inbox")
    assert asked and set(asked) == {"/core/visible"}
