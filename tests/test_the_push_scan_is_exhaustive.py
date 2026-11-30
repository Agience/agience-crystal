"""The operator push reads EVERY page, because its index scan is find-then-create.

`_index` builds the operator-id to existing-artifact map the upsert depends on, so a truncated read
would leave every operator past the page invisible and re-create it on every push. Mantle's default
page is 100 rows, and the failure would be silent on both sides, so the scan follows `has_more`.
The definitions live in the platform operators' collection, which Mantle seeds; the push never
scans for it or creates it.
"""
from __future__ import annotations

from crystal import push as push_mod


class _FakeGet:
    """Serves `{items, total, has_more}` in pages, and records what it was asked for."""

    def __init__(self, rows, page):
        self.rows, self.page, self.calls = rows, page, []

    def __call__(self, path, params=None):
        params = params or {}
        self.calls.append(dict(params))
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", self.page))
        window = self.rows[offset:offset + limit]
        return {"items": window, "total": None,
                "has_more": offset + len(window) < len(self.rows)}


def _pusher(get):
    p = push_mod._MantleArtifactClient.__new__(push_mod._MantleArtifactClient)
    p._get = get
    return p


def test_every_page_is_read():
    rows = [{"id": "a%d" % i} for i in range(450)]
    get = _FakeGet(rows, push_mod._PAGE)
    out = _pusher(get)._list("/artifacts/visible")
    assert [r["id"] for r in out] == [r["id"] for r in rows], (
        "read %d of %d rows — the scan stopped early" % (len(out), len(rows)))
    assert len(get.calls) > 1, "one request for 450 rows means pagination was not followed"


def test_the_row_past_the_first_page_is_found():
    """A row at 300 is read, so `_index` does not re-create an operator stored past page one."""
    rows = [{"id": "filler%d" % i, "name": "x"} for i in range(300)]
    rows.append({"id": "the-row", "name": "late"})
    out = _pusher(_FakeGet(rows, push_mod._PAGE))._list("/artifacts/visible")
    assert any(r.get("id") == "the-row" for r in out)


def test_a_bare_list_from_an_older_node_still_works():
    """The compatibility path the original helper had, kept."""
    out = _pusher(lambda path, params=None: [{"id": "a"}, {"id": "b"}])._list("/x")
    assert [r["id"] for r in out] == ["a", "b"]


def test_has_more_with_an_empty_page_terminates():
    """A server that cannot make progress must end the scan, not hang the boot."""
    def stuck(path, params=None):
        return {"items": [], "total": None, "has_more": True}

    assert _pusher(stuck)._list("/x") == []


def test_the_filter_is_preserved_across_pages():
    """`_index` scans with `content_type`; dropping it on page two would pull in every artifact."""
    rows = [{"id": "a%d" % i} for i in range(300)]
    get = _FakeGet(rows, push_mod._PAGE)
    _pusher(get)._list("/artifacts/visible", {"content_type": "application/x-op"})
    assert len(get.calls) > 1
    assert all(c.get("content_type") == "application/x-op" for c in get.calls), get.calls


def test_the_definitions_go_into_the_platform_operators_collection(monkeypatch):
    """The collection is the one Mantle seeds under the instance namespace; the push finds no
    catalog and creates none."""
    import uuid
    from prism.trust import service_identity as si
    ns = uuid.UUID("6f1c3a52-9b1e-4d8e-a1b2-0c0ffee00045")
    monkeypatch.setattr(si, "get_instance_namespace", lambda: ns)
    posted = []
    p = _pusher(lambda path, params=None: (_ for _ in ()).throw(AssertionError("no scan")))
    p._catalog_id = None
    p._post = lambda path, body: posted.append((path, body)) or {"id": "x"}
    assert p._ensure_catalog() == str(uuid.uuid5(ns, "platform/platform-operators"))
    assert posted == []
