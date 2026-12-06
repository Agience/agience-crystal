"""A workflow step's arguments go through the resolver operators use (`Dispatcher._resolve_mapping`
and its link placement): a `$.path` that is not there fails the step naming the path unless it ends
in `?`, and a link listing that fails is the run's answer with its status, not a link gone missing.
"""
import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from .test_crystal_runs_a_workflow import OPERATOR, PLATFORM, TRANSFORM, Mantle, Mcp, _dispatcher, _hops

DOCS = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
        "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
        "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"}}


def _run(steps, mantle=None, params=None):
    mcp, (_, hop) = Mcp(), _hops()
    body = {"context": {"run": {"type": "workflow", "steps": steps}}, "params": params or {}}
    out = asyncio.run(_dispatcher(mantle or Mantle(DOCS, PLATFORM), mcp).dispatch(
        "wf", "invoke", body, token="app", persona_token=hop))
    return out, mcp


def test_a_missing_required_path_fails_the_step_naming_it():
    out, mcp = _run([{"name": "List", "operator_id": "op-list", "arguments": {"limit": "$.limit"}}])
    text = out["content"][0]["text"]
    assert out["isError"] is True and "Step 0 (List) failed" in text and "$.limit" in text
    assert mcp.calls == [], "the step is not sent with an argument left out"


def test_an_optional_path_is_left_out_and_a_present_one_is_sent():
    out, mcp = _run([{"name": "List", "operator_id": "op-list",
                      "arguments": {"limit": "$.limit", "kind": "$.kind?", "first": "$.ids[0]"}}],
                    params={"limit": 3, "ids": ["a", "b"]})
    assert out["isError"] is False
    assert mcp.calls[0][2] == {"limit": 3, "first": "a"}


class _Down(Mantle):
    async def links(self, aid, name, *, token=None):
        request = httpx.Request("GET", "http://mantle/links")
        raise httpx.HTTPStatusError("down", request=request, response=httpx.Response(503, request=request))


def test_a_link_listing_that_fails_is_reported_with_its_status():
    steps = [{"name": "Tell", "operator_id": "op-tell", "arguments": {"to": "@link.s1.evidence"}}]
    with pytest.raises(HTTPException) as raised:
        _run(steps, mantle=_Down(DOCS, PLATFORM))
    assert raised.value.status_code == 503


def test_a_link_is_read_by_either_spelling_and_a_missing_one_is_named():
    links = [{"relationship": "s1.evidence", "root_id": "ev-1"}]
    out, mcp = _run([{"name": "Tell", "operator_id": "op-tell",
                      "arguments": {"a": "@link.s1.evidence", "b": "@relationship.s1.evidence",
                                    "c": "@link.other?"}}], mantle=Mantle(DOCS, PLATFORM, links=links))
    assert out["isError"] is False and mcp.calls[0][2] == {"a": "ev-1", "b": "ev-1"}
    out, mcp = _run([{"name": "Tell", "operator_id": "op-tell", "arguments": {"a": "@link.other"}}],
                    mantle=Mantle(DOCS, PLATFORM, links=links))
    assert out["isError"] is True and "other" in json.loads(out["content"][0]["text"])["error"]


def test_the_first_step_s_previous_is_the_run_s_input():
    out, mcp = _run([{"name": "Tell", "operator_id": "op-tell", "arguments": {"what": "$.previous"}}],
                    params={"q": 1})
    assert out["isError"] is False and mcp.calls[0][2] == {"what": {"q": 1}}
