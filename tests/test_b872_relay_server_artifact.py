"""B-872: a relay socket registers its server artifact, a drop marks it offline, and a call reaches
another principal's socket only with an Invoke grant on that artifact.

Everything here is a fake: the registry, the desktop socket, the Mantle lookup and the Invoke check;
the registry's own writes go through a real `MantleClient` to a core held in memory.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from crystal.gateway_middleware import UniversalMCPGatewayMiddleware
from crystal.mantle import MantleClient
from crystal.relay_manager import RelayManager
from crystal.relay_registry import MantleRelayRegistry, relay_identity

SERVER = "11111111-2222-4333-8444-555555555555"
OWNER, FRIEND, STRANGER = "user-owner", "user-friend", "user-stranger"


class FakeRegistry:
    def __init__(self) -> None:
        self.artifacts: dict[str, dict] = {}

    async def register(self, *, user_id: str, token: str):
        self.artifacts[SERVER] = {"owner": user_id, "online": True}
        return SERVER

    async def offline(self, *, server_id: str, user_id: str, token: str) -> None:
        self.artifacts[server_id]["online"] = False


class FakeDesktop:
    """The desktop's socket: answers each mcp_request with a tool result."""

    def __init__(self) -> None:
        self.manager: RelayManager | None = None
        self.session_id = ""
        self.requests: list[dict] = []

    async def accept(self) -> None:
        pass

    async def send_json(self, envelope: dict) -> None:
        self.requests.append(envelope)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [
            {"type": "text", "text": "tool ran on the desktop"}]}}).encode()
        reply = {"type": "mcp_response", "v": 1, "id": envelope["id"], "payload": {
            "ok": True, "status": 200, "headers": {"content-type": "application/json"},
            "body": base64.b64encode(body).decode()}}
        asyncio.get_running_loop().call_soon(
            lambda: asyncio.ensure_future(self.manager.handle_response_envelope(self.session_id,
                                                                                 reply)))


async def read_server_artifact(_scope: dict, artifact_id: str):
    if artifact_id != SERVER:
        return None
    return {"id": SERVER, "context": json.dumps({"mcp_server": {"kind": "relay"}})}


class NoPersonas:
    async def slug_for_uuid(self, _uuid: str):
        return None


async def _inner(scope, receive, send):  # pragma: no cover - never reached on a relay path
    raise AssertionError("relay path fell through to the app")


def _user(scope: dict):
    return dict(scope.get("headers") or []).get(b"x-test-user", b"").decode() or None


async def _connect(manager: RelayManager) -> FakeDesktop:
    desktop = FakeDesktop()
    desktop.manager = manager
    session = await manager.connect(desktop, user_id=OWNER, token="relay-delegation")
    desktop.session_id = session.session_id
    return desktop


async def _call(manager: RelayManager, user: str, granted: set[str]) -> tuple[int, bytes]:
    async def invoke_checker(scope: dict, server_id: str) -> bool:
        return server_id == SERVER and _user(scope) in granted

    mw = UniversalMCPGatewayMiddleware(
        _inner, persona_map=NoPersonas(), artifact_reader=read_server_artifact,
        local_persona_slugs=set(), relay_manager=manager, user_id_resolver=_user,
        invoke_checker=invoke_checker)
    sent: list[dict] = []
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "echo"}}).encode()
    msgs = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return msgs.pop(0)

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": f"/{SERVER}/mcp", "query_string": b"",
             "headers": [(b"x-test-user", user.encode()), (b"authorization", b"Bearer t")]}
    await asyncio.wait_for(mw(scope, receive, send), 5)
    start = next(m for m in sent if m["type"] == "http.response.start")
    out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], out


def test_connect_creates_the_relay_server_artifact():
    async def run():
        registry = FakeRegistry()
        manager = RelayManager(registry)
        await _connect(manager)
        assert registry.artifacts[SERVER] == {"owner": OWNER, "online": True}
        assert manager.get_session_for_server(SERVER).user_id == OWNER
    asyncio.run(run())


def test_a_drop_marks_the_server_offline():
    async def run():
        registry = FakeRegistry()
        manager = RelayManager(registry)
        desktop = await _connect(manager)
        await manager.disconnect(desktop.session_id)
        assert registry.artifacts[SERVER]["online"] is False
        assert manager.get_session_for_server(SERVER) is None
    asyncio.run(run())


def test_a_principal_with_invoke_gets_the_tool_result_through_the_relay():
    async def run():
        manager = RelayManager(FakeRegistry())
        desktop = await _connect(manager)
        status, body = await _call(manager, FRIEND, granted={OWNER, FRIEND})
        assert status == 200
        assert b"tool ran on the desktop" in body
        assert len(desktop.requests) == 1
        assert desktop.requests[0]["payload"]["server_id"] == SERVER
        assert "authorization" not in {k.lower() for k in desktop.requests[0]["payload"]["headers"]}
    asyncio.run(run())


def test_a_principal_without_invoke_gets_404_and_nothing_reaches_the_desktop():
    async def run():
        manager = RelayManager(FakeRegistry())
        desktop = await _connect(manager)
        status, body = await _call(manager, STRANGER, granted={OWNER, FRIEND})
        assert status == 404
        assert json.loads(body) == {"error": "Unknown server_id"}
        assert desktop.requests == []
    asyncio.run(run())


def test_without_the_check_only_the_owner_reaches_the_socket():
    async def run():
        manager = RelayManager(FakeRegistry())
        desktop = await _connect(manager)
        with pytest.raises(LookupError):
            await manager.forward_mcp_request(user_id=FRIEND, server_id=SERVER, method="POST",
                                              path="/", headers={}, body=b"", timeout_s=1)
        assert desktop.requests == []
    asyncio.run(run())


class FakeCore:
    """Mantle's core over HTTP, holding nodes in memory, behind a real `MantleClient`."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, bearer = request.url.path, request.headers.get("authorization", "")
        self.calls.append((request.method, path, bearer))
        if request.method == "GET" and path == "/core/roots":
            ct = request.url.params.get("content_type")
            return httpx.Response(200, json={"items": [n for n in self.nodes.values()
                                                       if n["content_type"] == ct]})
        if request.method == "POST" and path == "/core/nodes":
            body = json.loads(request.content)
            nid = SERVER if not self.nodes else f"other-{len(self.nodes)}"
            self.nodes[nid] = {"id": nid, "content_type": body["content_type"],
                               "context": body["context"], "content": body.get("content"),
                               "created_at": 0.0, "updated_at": 0.0, "version": "1",
                               "allowed_actions": ["admin", "read", "update"]}
            return httpx.Response(201, json=self.nodes[nid])
        nid = path.rsplit("/", 1)[-1]
        if nid not in self.nodes:
            return httpx.Response(404, json={"detail": "not found"})
        if request.method == "GET":
            return httpx.Response(200, json=self.nodes[nid])
        if request.method == "PUT":
            self.nodes[nid]["context"] = json.loads(request.content)["context"]
            return httpx.Response(200, json=self.nodes[nid])
        return httpx.Response(405)


def _client(core: FakeCore) -> MantleClient:
    m = MantleClient("https://mantle.test")
    m._client = httpx.AsyncClient(base_url="https://mantle.test", transport=httpx.MockTransport(core))
    return m


def test_mantle_registry_writes_one_artifact_per_owner_as_the_owner():
    async def run():
        core = FakeCore()

        async def exchange(tok):
            return "owner-mantle-token" if tok == "relay-delegation" else None

        reg = MantleRelayRegistry(_client(core), exchange)
        assert await reg.register(user_id=OWNER, token="relay-delegation") == SERVER
        node = core.nodes[SERVER]
        assert node["content_type"] == "application/vnd.agience.mcp-server+json"
        assert node["context"]["identity"] == relay_identity(OWNER)
        assert node["context"]["mcp_server"] == {"kind": "relay", "online": True}

        await reg.offline(server_id=SERVER, user_id=OWNER, token="relay-delegation")
        assert node["context"]["mcp_server"]["online"] is False
        assert node["context"]["identity"] == relay_identity(OWNER), "an offline write keeps it"

        # A reconnect finds the same artifact and marks it online: no second one is made.
        assert await reg.register(user_id=OWNER, token="relay-delegation") == SERVER
        assert list(core.nodes) == [SERVER]
        assert node["context"]["mcp_server"]["online"] is True
        assert {bearer for _, _, bearer in core.calls} == {"Bearer owner-mantle-token"}
        assert [(m, p) for m, p, _ in core.calls if m != "GET"] == [
            ("POST", "/core/nodes"), ("PUT", f"/core/nodes/{SERVER}"),
            ("PUT", f"/core/nodes/{SERVER}")]
    asyncio.run(run())


def test_mantle_registry_refused_exchange_registers_nothing():
    async def run():
        core = FakeCore()

        async def exchange(_tok):
            return None

        reg = MantleRelayRegistry(_client(core), exchange)
        assert await reg.register(user_id=OWNER, token="relay-delegation") is None
        await reg.offline(server_id=SERVER, user_id=OWNER, token="relay-delegation")
        assert core.calls == []
    asyncio.run(run())
