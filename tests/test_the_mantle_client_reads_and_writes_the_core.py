"""Crystal's Mantle client reads and writes Mantle's core (`/core`), and answers each node in
Crystal's artifact shape. Mantle is a transport that records each request and answers as the core
does."""
import asyncio
import json

import httpx

from crystal.dispatcher import Dispatcher
from crystal.mantle import MantleClient, as_artifact
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry


def node(nid, **over):
    out = {"id": nid, "content_type": "text/markdown", "created_at": 1767225600.0,
           "updated_at": 1767229200.5, "context": {"title": f"T {nid}"}, "content": None,
           "allowed_actions": ["read", "update"], "state": "live", "version": f"v-{nid}"}
    out.update(over)
    return out


class Core:
    """Records `(method, path, params, json body, headers)` and answers by `answer`."""

    def __init__(self, answer):
        self.answer, self.seen = answer, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.seen.append((request.method, request.url.path, dict(request.url.params), body,
                          request.headers))
        return self.answer(request, body)


def client(core):
    m = MantleClient.__new__(MantleClient)      # no real transport is built, only the mock
    m._base, m._api_key = "https://mantle.test", ""
    m._client = httpx.AsyncClient(base_url="https://mantle.test", transport=httpx.MockTransport(core))
    return m


def run(coro):
    return asyncio.run(coro)


def test_a_core_node_reads_as_an_artifact():
    n = node("a1", context={"title": "Plan", "description": "next", "k": 1},
             content={"x": [1]}, allowed_actions=["read"], version="7", created_by="ann")
    core = Core(lambda r, b: httpx.Response(200, json=n) if r.url.path == "/core/nodes/a1"
                else httpx.Response(404))
    got = run(client(core).get_artifact("a1", token="tok"))
    assert got == {
        "id": "a1", "root_id": "a1", "collection_id": None, "state": "live",
        "content": '{"x": [1]}', "context": json.dumps({"title": "Plan", "description": "next", "k": 1}),
        "created_time": "2026-01-01T00:00:00Z", "modified_time": "2026-01-01T01:00:00Z",
        "name": "Plan", "description": "next", "content_type": "text/markdown",
        "allowed_actions": ["read"], "created_by": "ann", "version": '"7"'}
    assert core.seen[0][4]["authorization"] == "Bearer tok"
    assert run(client(core).get_artifact("gone", token="tok")) is None


def test_a_node_s_shape_is_kept_for_what_it_does_not_carry():
    got = as_artifact({"id": "b", "context": {"title": 3}, "content": "text", "created_at": 0,
                       "updated_at": 0, "version": "1", "relationship": "runs", "direction": "out"})
    assert got["state"] == "live" and got["name"] is None and got["content"] == "text"
    assert (got["relationship"], got["direction"]) == ("runs", "out")


def test_children_are_read_a_page_at_a_time_by_cursor():
    pages = {"": ([node("a"), node("b")], "c1"), "c1": ([node("c")], None)}

    def answer(request, _):
        items, nxt = pages[request.url.params["after"]]
        return httpx.Response(200, json={"items": items, "next": nxt, "order_version": 1})
    core = Core(answer)
    got = run(client(core).children("box", state="archived", token="t"))
    assert [a["id"] for a in got] == ["a", "b", "c"]
    assert [(s[1], s[2]["after"], s[2]["state"]) for s in core.seen] == [
        ("/core/nodes/box/children", "", "archived"), ("/core/nodes/box/children", "c1", "archived")]


def test_a_create_names_its_container_and_takes_its_title_from_its_name():
    core = Core(lambda r, b: httpx.Response(201, json=node("new", context=b["context"],
                                                           content_type=b["content_type"])))
    made = run(client(core).create({"content_type": "x/y", "name": "Notes", "container_id": "ws",
                                    "before_id": "m2", "context": '{"k": 1}'}, token="t"))
    method, path, _, body, _ = core.seen[0]
    assert (method, path) == ("POST", "/core/nodes")
    assert body == {"content_type": "x/y", "context": {"k": 1, "title": "Notes"}, "content": None,
                    "parent": "ws", "before": "m2"}
    assert made["id"] == "new" and made["name"] == "Notes"

    run(client(core).create({"name": "Other", "context": {"title": "Kept"}}, token="t"))
    body = core.seen[1][3]
    assert body["parent"] is None and body["content_type"] == "text/markdown"
    assert body["context"] == {"title": "Kept"}, "a title the context names is kept"


def _dispatcher(core):
    return Dispatcher(client(core), TypeRegistry(), Topology())


def test_a_create_naming_a_source_with_a_relationship_links_it():
    core = Core(lambda r, b: httpx.Response(201, json=node("src", relationship="runs")))
    run(_dispatcher(core).create("x/y", {"container_id": "wf", "source_artifact_id": "src",
                                         "relationship": "runs"}, token="t"))
    assert [(s[0], s[1], s[3]) for s in core.seen] == [
        ("POST", "/core/nodes/wf/links", {"relationship": "runs", "target": "src"})]


def test_a_create_naming_a_source_with_no_relationship_places_it():
    core = Core(lambda r, b: httpx.Response(201, json=node("src")))
    run(_dispatcher(core).create("x/y", {"container_id": "box", "source_artifact_id": "src"},
                                 token="t"))
    assert [(s[0], s[1], s[3]) for s in core.seen] == [
        ("POST", "/core/nodes/box/children", {"node": "src"})]


def test_links_keep_the_name_and_its_sub_names():
    items = [node("a", relationship="recent.5.0", direction="out"),
             node("b", relationship="recent", direction="out"),
             node("c", relationship="recently", direction="out"),
             node("d", relationship="target", direction="out")]
    core = Core(lambda r, b: httpx.Response(200, json={"items": items}))
    m = client(core)
    got = run(m.links("r1", "recent", token="t"))
    assert [(a["id"], a["relationship"]) for a in got] == [("a", "recent.5.0"), ("b", "recent")]
    assert core.seen[0][1:3] == ("/core/nodes/r1/links", {"direction": "out"})
    assert [a["id"] for a in run(m.links("r1", "*", token="t"))] == ["a", "b", "c", "d"]


def test_visible_lists_what_the_caller_reads_oldest_first():
    items = [node("late", created_at=200.0), node("early", created_at=100.0)]
    core = Core(lambda r, b: httpx.Response(200, json={"items": items}))
    got = run(client(core).visible("x/y", token="t"))
    assert [a["id"] for a in got] == ["early", "late"]
    assert core.seen[0][1:3] == ("/core/visible", {"content_type": "x/y", "action": "read"})


def test_an_update_writes_the_context_whole_and_names_the_version_it_read():
    def answer(request, body):
        if request.method == "GET":
            return httpx.Response(200, json=node("a1", context={"title": "Old", "k": 1}))
        return httpx.Response(200, json=node("a1", context=body.get("context") or {}))
    core = Core(answer)
    m = client(core)
    run(m.update("a1", {"context": '{"status": "running"}'}, token="t", if_match="v-a1"))
    method, path, _, body, headers = core.seen[0]
    assert (method, path, body) == ("PUT", "/core/nodes/a1", {"context": {"status": "running"}})
    assert headers["if-match"] == '"v-a1"'

    run(m.update("a1", {"name": "New"}, token="t"))
    assert [s[0] for s in core.seen[1:]] == ["GET", "PUT"]
    assert core.seen[2][3] == {"context": {"title": "New", "k": 1}}, "a name is written into its context"


def test_a_stale_update_is_refused_as_the_core_refuses_it():
    core = Core(lambda r, b: httpx.Response(412, json={"detail": {"current": "v2"}}))
    try:
        run(client(core).update("a1", {"context": {}}, token="t", if_match="v1"))
        raise AssertionError("a stale write should raise")
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == 412


def test_search_answers_in_recall_s_shape():
    items = [node("a", covers=2.0), node("b", covers=1.0)]
    core = Core(lambda r, b: httpx.Response(200, json={"items": items}))
    got = run(client(core).search({"query_text": "plan", "size": 500}, token="t"))
    assert core.seen[0][1:3] == ("/core/search", {"q": "plan", "limit": "100"})
    assert [(h["id"], h["score"], h["title"]) for h in got["hits"]] == [("a", 2.0, "T a"),
                                                                         ("b", 1.0, "T b")]
    assert got["total"] == 2 and [a["id"] for a in got["artifacts"]] == ["a", "b"]


def test_a_write_under_an_identity_finds_the_caller_s_own_before_making_one():
    roots = [node("theirs", context={"identity": "recents"}, allowed_actions=["read"]),
             node("mine", context={"identity": "recents"}, allowed_actions=["admin", "read"])]

    def answer(request, body):
        if request.url.path == "/core/roots":
            return httpx.Response(200, json={"items": roots})
        return httpx.Response(201, json=node("made", context=body["context"]))
    core = Core(answer)
    got = run(client(core).create_once({"content_type": "x/r", "name": "Recents"}, "recents",
                                       token="t"))
    assert got["id"] == "mine" and [s[0] for s in core.seen] == ["GET"]

    roots[:] = roots[:1]
    got = run(client(core).create_once({"content_type": "x/r", "name": "Recents"}, "recents",
                                       token="t"))
    assert got["id"] == "made"
    assert core.seen[-1][3]["context"] == {"identity": "recents", "title": "Recents"}


def test_trash_delete_and_unlink_reach_the_core():
    core = Core(lambda r, b: httpx.Response(200, json=node("a1", state="archived"))
                if r.url.path.endswith("/trash") else httpx.Response(200, json={"ok": True}))
    m = client(core)
    assert run(m.trash("a1", token="t"))["state"] == "archived"
    run(m.delete_artifact("a1", token="t"))
    run(m.unlink("a1", "recent.1.0", token="t"))
    assert [(s[0], s[1]) for s in core.seen] == [
        ("POST", "/core/nodes/a1/trash"), ("DELETE", "/core/nodes/a1"),
        ("DELETE", "/core/nodes/a1/links/recent.1.0")]


def test_a_context_that_is_not_a_json_object_is_refused_as_unprocessable():
    import pytest
    from fastapi import HTTPException

    from crystal.mantle import context_object
    assert context_object('{"title": "x"}') == {"title": "x"} and context_object("") == {}
    for bad in ("[1]", "not json"):
        with pytest.raises(HTTPException) as e:
            context_object(bad)
        assert e.value.status_code == 422
