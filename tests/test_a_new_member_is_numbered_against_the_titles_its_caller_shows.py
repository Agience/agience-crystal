"""`POST /types/name` numbers a new member against the titles its caller shows beside it. Crystal
reads the container on its own server delegation, which opens no person's content key, so the
members it reads carry no title; the caller, in the person's session, sends the titles it shows."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from crystal.main import app
from crystal.type_registry import TypeRegistry

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"


class _Mantle:
    async def children(self, container, *, token=None):
        assert container == "c1"
        return [{"id": "m1", "context": json.dumps({"content_type": "text/markdown"})}]   # title sealed

    async def aclose(self):
        pass


def _named(body):
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    app.state.types = reg
    app.state.mantle = _Mantle()
    r = TestClient(app).post("/types/name", json=body, headers={"Authorization": "Bearer opaque"})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_second_untitled_member_is_numbered_against_the_first_its_caller_shows():
    got = _named({"container_id": "c1", "content": "", "content_type": "text/markdown",
                  "beside": ["Untitled Markdown"]})
    assert got["name"] == "Untitled Markdown 2"
    assert json.loads(got["context"])["title"] == "Untitled Markdown 2"
    assert "beside" not in got


def test_a_title_its_type_gave_is_marked_as_a_placeholder_for_the_first_line():
    got = _named({"container_id": "c1", "content": "", "content_type": "text/markdown"})
    assert json.loads(got["context"])["titled_by"] == "type"


def test_what_the_caller_shows_goes_no_further_than_the_naming():
    got = _named({"container_id": "c1", "content": "# Mine", "content_type": "text/markdown",
                  "beside": ["Untitled Markdown"]})
    assert "beside" not in got and "name" not in got
