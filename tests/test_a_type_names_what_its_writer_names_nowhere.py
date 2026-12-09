"""A type names a new artifact its writer named nowhere, and keeps a title a save blanks."""
import asyncio
import json
import pathlib

import pytest

from crystal import titles
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
WS = "application/vnd.agience.workspace+json"
MD = "text/markdown"


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    return reg


class TitleMantle:
    """Container `c1` holding "Untitled Markdown"; the caller sees one "New workspace"; note `n1`
    stored as "Plan" with content."""

    def __init__(self):
        self.posts, self.patches = [], []
        self.members = {"c1": [{"id": "a", "context": json.dumps({"title": "Untitled Markdown"})},
                               {"id": "b", "name": "Other"}]}
        self.workspaces = [{"id": "w1", "name": "New workspace"}]
        self.stored = {"n1": {"id": "n1", "content_type": MD, "content": "# Goals\nship",
                              "context": json.dumps({"title": "Plan"})}}

    async def children(self, aid, *, state="live", token=None):
        return self.members.get(aid, [])

    async def visible(self, content_type, *, token=None):
        return self.workspaces if content_type == WS else []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return self.stored.get(aid)

    async def my_access(self, rid, action, *, token=None):
        return True

    async def create(self, body, *, token=None):
        self.posts.append(("create", body))
        return {"id": "new", **body}

    async def place(self, container_id, aid, *, before=None, token=None):
        self.posts.append(("place", {"container_id": container_id, "source_artifact_id": aid}))
        return {"id": aid}

    async def update(self, aid, body, *, token=None, if_match=None):
        self.patches.append((aid, body))
        return {"id": aid, **body}


def make(registry, mantle):
    return Dispatcher(mantle, registry, Topology())


def _title(body):
    ctx = body["context"]
    return (json.loads(ctx) if isinstance(ctx, str) else ctx)["title"]


def test_a_blank_create_is_named_by_its_type_and_numbered_beside_its_siblings(registry):
    m = TitleMantle()
    asyncio.run(make(registry, m).create(MD, {"container_id": "c1"}, token="t"))
    kind, body = m.posts[0]
    assert kind == "create"
    assert body["name"] == "Untitled Markdown 2" and _title(body) == "Untitled Markdown 2"


def test_a_workspace_with_no_name_gets_the_type_default_numbered_among_the_caller_s(registry):
    m = TitleMantle()
    asyncio.run(make(registry, m).create(WS, {}, token="t"))
    assert m.posts[0][1]["name"] == "New workspace 2"
    m.workspaces = []
    asyncio.run(make(registry, m).create(WS, {"context": "{}"}, token="t"))
    assert m.posts[1][1]["name"] == "New workspace"
    assert _title(m.posts[1][1]) == "New workspace"


def test_a_named_or_filled_create_is_stored_as_given(registry):
    m = TitleMantle()
    for given in ({"container_id": "c1", "name": "Mine"},
                  {"container_id": "c1", "content": "text"},
                  {"container_id": "c1", "context": {"title": "Kept"}},
                  {"container_id": "c1", "source_artifact_id": "x"}):
        asyncio.run(make(registry, m).create(MD, dict(given), token="t"))
    assert [k for k, _ in m.posts] == ["create", "create", "create", "place"]
    sent = [b for _, b in m.posts]
    assert sent[0]["name"] == "Mine"
    assert "name" not in sent[1] and "name" not in sent[3]
    assert sent[2]["context"] == {"title": "Kept"}


def test_a_save_that_blanks_the_title_takes_the_content_s_first_line(registry):
    m = TitleMantle()
    asyncio.run(make(registry, m).dispatch("n1", "update", {"context": json.dumps({"title": " "})},
                                           token="t"))
    path, body = m.patches[0]
    assert path == "n1" and _title(body) == "Goals"
    asyncio.run(make(registry, m).dispatch("n1", "update", {"content": "", "context": {"title": ""}},
                                           token="t"))
    assert m.patches[1][1]["context"] == {"title": "Plan"}


def test_a_save_with_a_title_is_sent_as_given(registry):
    m = TitleMantle()
    body = {"content": "x", "context": json.dumps({"title": "Mine"})}
    asyncio.run(make(registry, m).dispatch("n1", "update", dict(body), token="t"))
    assert m.patches == [("n1", body)]


def test_next_free_takes_the_first_free_number():
    assert titles.next_free("New workspace", []) == "New workspace"
    assert titles.next_free("New workspace", ["new workspace", "New workspace 3"]) == "New workspace 2"


def test_from_content_unmarks_headings_and_cuts_long_lines():
    assert titles.from_content("\n## Notes\n", "x") == "Notes"
    assert titles.from_content("", "") == "Untitled"
    assert len(titles.from_content("a" * 200, "")) == titles.FROM_CONTENT_MAX


def test_a_refused_write_carries_the_store_s_own_detail(registry):
    import httpx
    from fastapi import HTTPException

    class Refusing(TitleMantle):
        async def update(self, aid, body, *, token=None, if_match=None):
            req = httpx.Request("PUT", f"http://mantle/core/nodes/{aid}")
            raise httpx.HTTPStatusError("409", request=req, response=httpx.Response(
                409, json={"detail": "The Inbox cannot be renamed."}, request=req))

    with pytest.raises(HTTPException) as e:
        asyncio.run(make(registry, Refusing()).dispatch("n1", "update", {"content": "x"}, token="t"))
    assert e.value.status_code == 409 and e.value.detail == "The Inbox cannot be renamed."
