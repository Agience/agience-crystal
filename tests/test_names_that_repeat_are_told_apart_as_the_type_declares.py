"""Crystal tells apart artifacts listed under one name, as each type declares in `view.tell_apart`.

Workspaces are told apart by when each was made; collections by the collection holding each and
whether the caller made it. The marks are worked out over every artifact of the type the caller
can reach, read from Mantle, so they do not change with the page.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from crystal import marks
from crystal.main import app
from crystal.type_registry import TypeRegistry

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types" / "application"
WORKSPACE = "application/vnd.agience.workspace+json"
COLLECTION = "application/vnd.agience.collection+json"


def _registry() -> TypeRegistry:
    registry = TypeRegistry()
    for name in ("vnd.agience.collection+json", "vnd.agience.workspace+json"):
        assert registry.register(json.loads((TYPES / name / "type.json").read_text("utf-8")))
    return registry


def _w(aid, name, made=None):
    return {"id": aid, "name": name, "created_time": made}


def _c(aid, name, by=None, held_in=None):
    return {"id": aid, "name": name, "created_by": by, "collection_id": held_in}


def test_a_name_held_once_needs_no_mark():
    assert marks.by_made([_w("a", "Notes"), _w("b", "Plans")]) == {}
    assert marks.by_place([_c("a", "Notes"), _c("b", "Plans")], "me") == {}


def test_workspaces_are_told_apart_by_the_least_part_of_when_each_was_made():
    got = marks.by_made([
        _w("a", "Notes", "2026-11-01T10:00:00Z"),
        _w("b", "notes", "2026-11-02T10:00:00Z"),
        _w("c", "Notes", "2026-11-03T09:00:00Z"),
        _w("d", "Notes", "2026-11-03T09:01:00Z"),
        _w("e", "Notes", "2026-11-03T09:01:05Z"),
    ])
    assert got == {"a": {"label_at": "day"}, "b": {"label_at": "day"},
                   "c": {"label_at": "minute"}, "d": {"label_at": "minute"},
                   "e": {"label_at": "minute", "label_n": 2}}


def test_workspaces_made_in_one_minute_are_numbered_from_two_and_never_shown_by_the_second():
    got = marks.by_made([_w("a", "Notes", "2026-11-03T09:01:05Z"),
                         _w("b", "Notes", "2026-11-03T09:01:40Z"), _w("c", "Notes")])
    assert got == {"a": {"label_at": "minute"}, "b": {"label_at": "minute", "label_n": 2}}
    assert "second" not in json.dumps(got)


def test_an_unnamed_workspace_shares_the_name_the_type_gives_it():
    got = marks.by_made([_w("a", "", "2026-11-01T10:00:00Z"),
                         _w("b", "New workspace", "2026-11-02T10:00:00Z")], "New workspace")
    assert set(got) == {"a", "b"}


def test_a_shared_collection_name_is_marked_with_its_holder_and_whose():
    got = marks.by_place([_c("p", "Research", "me"), _c("a", "Notes", "me", "p"),
                          _c("b", " notes ", "you")], "me")
    assert got == {"a": {"name_shared": True, "place_in": "Research", "place_yours": True},
                   "b": {"name_shared": True, "place_yours": False}}


def test_whose_is_left_out_when_it_is_not_known():
    assert marks.by_place([_c("a", "Notes"), _c("b", "Notes", "me")], None) == {
        "a": {"name_shared": True}, "b": {"name_shared": True}}


def test_the_title_in_context_is_the_name_shown():
    docs = [{"id": "a", "name": "x", "context": json.dumps({"title": "Notes"})},
            {"id": "b", "name": "Notes", "context": "{}"}]
    assert set(marks.by_place(docs, None)) == {"a", "b"}


def test_each_type_tells_apart_as_it_declares_its_own_winning():
    registry = _registry()
    assert marks.declared(registry, WORKSPACE) == {"by": "made", "unnamed": "New workspace"}
    assert marks.declared(registry, COLLECTION) == {"by": "place"}
    assert marks.declared(registry, "text/plain") is None
    assert marks.marks_for(registry, "text/plain", [_c("a", "N"), _c("b", "N")], "me") == {}


class _Mantle:
    def __init__(self, docs):
        self.docs = docs
        self.asked = []

    async def visible(self, content_type, *, token=None):
        self.asked.append((content_type, token))
        return self.docs

    async def aclose(self):
        pass


def test_the_route_marks_every_reachable_artifact_of_the_type():
    app.state.types = _registry()
    mantle = _Mantle([_c("a", "Notes", "u1"), _c("b", "Notes", "u2"), _c("c", "Plans")])
    app.state.mantle = mantle
    body = TestClient(app).get("/marks", params={"content_type": COLLECTION},
                               headers={"Authorization": "Bearer opaque"}).json()
    assert body == {"marks": {"a": {"name_shared": True}, "b": {"name_shared": True}}}
    assert mantle.asked == [(COLLECTION, "opaque")]


def test_the_route_refuses_a_caller_without_a_token():
    app.state.types = _registry()
    app.state.mantle = _Mantle([])
    assert TestClient(app).get("/marks", params={"content_type": COLLECTION}).status_code == 401
