"""`POST /types/name`: the create body as its type names it, read only. A top-level artifact is its
person's own root change, so the caller makes it at Mantle; Crystal only names it."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from crystal.main import app
from crystal.type_registry import TypeRegistry

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
WORKSPACE = "application/vnd.agience.workspace+json"


class _Mantle:
    def __init__(self, docs):
        self.docs = docs
        self.writes = []

    async def visible(self, content_type, *, token=None):
        return self.docs

    async def children(self, container, *, token=None):
        assert container == "c1"
        return self.docs

    async def post(self, *a, **k):
        self.writes.append(a)

    async def patch(self, *a, **k):
        self.writes.append(a)

    async def aclose(self):
        pass


def _named(body, docs):
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    app.state.types = reg
    app.state.mantle = mantle = _Mantle(docs)
    r = TestClient(app).post("/types/name", json=body, headers={"Authorization": "Bearer opaque"})
    assert mantle.writes == []
    return r


def _ws(name):
    return {"id": name, "name": name, "context": json.dumps({"title": name})}


def test_an_unnamed_workspace_is_named_against_the_workspaces_seen():
    body = {"name": "", "content_type": WORKSPACE, "context": json.dumps({"content_type": WORKSPACE})}
    got = _named(body, [_ws("New workspace")]).json()
    assert got["name"] == "New workspace 2"
    assert json.loads(got["context"])["title"] == "New workspace 2"


def test_a_named_workspace_comes_back_as_sent():
    body = {"name": "Plans", "content_type": WORKSPACE,
            "context": json.dumps({"content_type": WORKSPACE, "title": "Plans"})}
    assert _named(body, []).json() == body


def test_a_body_with_no_type_comes_back_as_sent():
    assert _named({"name": ""}, []).json() == {"name": ""}


def test_an_unnamed_member_is_named_against_what_its_container_holds():
    note = "text/markdown"
    body = {"container_id": "c1", "context": json.dumps({"content_type": note})}
    got = _named(body, [{"id": "n", "name": "Untitled Note"}]).json()
    assert got["container_id"] == "c1"
    assert json.loads(got["context"])["title"] == got["name"]
    assert got["name"].startswith("Untitled")
