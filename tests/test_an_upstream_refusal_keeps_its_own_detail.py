"""An operation Mantle refuses comes back with Mantle's own status and `detail`, so the person sees
why it was refused; a refusal without a detail is named by its status and path."""
from __future__ import annotations

import httpx

from crystal.dispatcher import _upstream


def _refusal(status, **kw):
    request = httpx.Request("PUT", "http://mantle/core/nodes/a")
    return httpx.HTTPStatusError("refused", request=request,
                                 response=httpx.Response(status, request=request, **kw))


def test_the_detail_mantle_gives_is_kept():
    got = _upstream(_refusal(409, json={"detail": "This was made here."}))
    assert (got.status_code, got.detail) == (409, "This was made here.")


def test_a_structured_detail_is_kept_whole():
    got = _upstream(_refusal(422, json={"detail": [{"loc": ["body", "name"], "msg": "required"}]}))
    assert got.detail == [{"loc": ["body", "name"], "msg": "required"}]


def test_without_a_detail_the_status_and_path_are_named():
    assert _upstream(_refusal(502, text="bad gateway")).detail == "upstream 502 from /core/nodes/a"
    assert _upstream(_refusal(500, json={"error": "x"})).detail == "upstream 500 from /core/nodes/a"
