"""MCP over Streamable HTTP for the operations a type declares.

`POST /mcp` takes JSON-RPC 2.0 and offers one tool, `invoke_operation`: run a named operation of an
artifact's type (a saved view's `view`, a work item's transition) with arguments, as the caller. It
runs through the same dispatcher as `POST /artifacts/{id}/op/{op}`, under the caller's own bearer, so
the grant each operation requires is checked as it is there. The store's own tools (read, write,
search) are Mantle's MCP server; this server adds only what Crystal runs.

It originates nothing, so `GET /mcp` answers 405.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter()

PROTOCOL_VERSION = "2025-06-18"
#: The most messages one batch may carry; a larger batch is refused whole, before any runs.
MAX_BATCH = 32
SERVER_INFO = {"name": "agience-crystal", "title": "Agience operations", "version": "1"}

TOOLS = [{
    "name": "invoke_operation",
    "title": "Run an operation of an artifact's type",
    "description": (
        "Run `operation` on the artifact `artifact_id`, with `arguments` as its body: the "
        "operations its type declares, such as `view` on a saved view or a transition on a work "
        "item. Each operation needs the grant its type names. A saved view's `view` takes its "
        "choices (`where`, `order`, `top`) over the ones it saved, and with `top` names the first "
        "item you hold that action on."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "artifact_id": {"type": "string"},
            "operation": {"type": "string"},
            "arguments": {"type": "object"},
        },
        "required": ["artifact_id", "operation"],
        "additionalProperties": False,
    },
}]


def _result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _text(payload: Any, *, error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str)}], "isError": error}


async def _invoke(request: Request, bearer: str, args: dict) -> Dict[str, Any]:
    from crystal import caller_token
    artifact_id = str(args.get("artifact_id") or "")
    operation = str(args.get("operation") or "")
    if not artifact_id or not operation:
        return _text({"error": "artifact_id and operation are required", "status": 400}, error=True)
    body = args.get("arguments") or {}
    if not isinstance(body, dict):
        return _text({"error": "arguments must be an object", "status": 400}, error=True)
    try:
        caller = await caller_token.resolve(bearer)
        out = await request.app.state.dispatcher.dispatch(
            artifact_id, operation, body, token=await caller_token.for_mantle(caller.raw),
            persona_token=caller.for_persona_hop, caller=caller)
    except HTTPException as exc:
        return _text({"error": exc.detail, "status": exc.status_code}, error=True)
    return _text(out)


async def _one(request: Request, bearer: str, msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
    req_id, method = msg.get("id"), msg["method"]
    if "id" not in msg:
        return None                                 # a notification: nothing to answer
    params = msg.get("params") or {}
    if method == "initialize":
        return _result(req_id, {"protocolVersion": PROTOCOL_VERSION, "serverInfo": SERVER_INFO,
                                "capabilities": {"tools": {}}})
    if method == "ping":
        return _result(req_id, {})
    if method == "tools/list":
        return _result(req_id, {"tools": TOOLS})
    if method == "tools/call":
        if params.get("name") != "invoke_operation":
            return _error(req_id, -32602, f"Unknown tool: {params.get('name')}")
        return _result(req_id, await _invoke(request, bearer, params.get("arguments") or {}))
    return _error(req_id, -32601, f"Method not found: {method}")


@router.post("/mcp")
async def mcp(request: Request):
    auth = request.headers.get("Authorization", "")
    bearer = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not bearer:
        raise HTTPException(status_code=401, detail="Bearer token required")
    try:
        msg = await request.json()
    except ValueError:
        return JSONResponse(_error(None, -32700, "Parse error"))
    if isinstance(msg, list):
        if len(msg) > MAX_BATCH:
            return JSONResponse(_error(None, -32600, f"A batch carries at most {MAX_BATCH} messages"))
        answers = [a for a in [await _one(request, bearer, m) for m in msg] if a is not None]
        return JSONResponse(answers) if answers else Response(status_code=202)
    answer = await _one(request, bearer, msg)
    return JSONResponse(answer) if answer is not None else Response(status_code=202)


@router.get("/mcp")
async def mcp_stream():
    return Response(status_code=405, headers={"Allow": "POST"})
