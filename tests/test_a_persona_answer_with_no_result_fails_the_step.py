"""A persona answer that carries no JSON-RPC result fails the step.

An SSE stream with no data line, or a 200 whose body is not JSON, used to come back as `{raw: body}`;
`step_failure` saw neither `isError` nor content, so the step was recorded completed and the next
step ran on the body. Now `_parse_result` refuses it with 502, and the run stops at that step.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from crystal import mcp_client
from crystal.mcp_client import McpCaller, _parse_result
from crystal.workflow_runner import run_steps

ENDPOINT = "https://persona.example/mcp"


def _persona(call_body: bytes, call_type: str):
    """An MCP server that initializes, then answers the call with `call_body`."""
    def handler(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content).get("method")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, content=call_body, headers={"content-type": call_type})
    return httpx.MockTransport(handler)


@pytest.fixture
def persona(monkeypatch):
    def install(body: bytes, ctype: str):
        transport = _persona(body, ctype)
        real = httpx.AsyncClient
        monkeypatch.setattr(mcp_client.httpx, "AsyncClient",
                            lambda *a, **k: real(*a, transport=transport, **k))
    return install


@pytest.mark.parametrize("body, ctype", [
    (b"event: message\n\n", "text/event-stream"),          # an SSE stream with no data line
    (b"<html>ok</html>", "text/html"),                      # a 200 that is not JSON
])
def test_no_result_is_refused_502(body, ctype):
    resp = httpx.Response(200, content=body, headers={"content-type": ctype})
    with pytest.raises(HTTPException) as refused:
        _parse_result(resp)
    assert refused.value.status_code == 502
    assert refused.value.detail == "persona returned no JSON-RPC result"


def test_an_sse_body_with_no_data_line_fails_the_step_and_the_next_does_not_run(persona):
    persona(b"event: message\n\n", "text/event-stream")
    calls = []

    async def invoke(operator_id, args):
        calls.append(operator_id)
        return await McpCaller().call_tool(ENDPOINT, "go", args)

    run = {"steps": [{"name": "first", "operator_id": "op-1"},
                     {"name": "second", "operator_id": "op-2"}]}
    async def as_given(arguments, scope):
        return arguments

    result = asyncio.run(run_steps(run, {}, as_given, invoke))
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    first = payload["results"][0]
    assert first["status"] == "error" and "no JSON-RPC result" in first["error"]
    assert calls == ["op-1"]


def test_a_result_still_comes_through(persona):
    data = {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "hi"}]}}
    persona(f"event: message\ndata: {json.dumps(data)}\n\n".encode(), "text/event-stream")
    got = asyncio.run(McpCaller().call_tool(ENDPOINT, "go", {}))
    assert got == data["result"]
