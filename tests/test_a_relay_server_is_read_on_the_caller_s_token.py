"""A server artifact the gateway dispatches over is read on the caller's own Mantle token.

A UUID in `/{uuid}/mcp` that is no persona is looked up as a server artifact. That read is made as
the caller (their Crystal delegation exchanged at Origin for a Mantle token), so an artifact the
caller may not read answers 404 and Crystal's service identity never reads it for them. The host
is built as production builds it; Mantle is a transport that records each request's bearer.
"""
from __future__ import annotations

import importlib

import httpx
from fastapi.testclient import TestClient

SERVER = "11111111-2222-3333-4444-555555555555"
CALLER_MANTLE_TOKEN = "caller-mantle-token"
SERVICE_TOKEN = "crystal-service-jwt"


def _host(monkeypatch, *, readable: bool):
    seen: list[tuple[str, str]] = []

    def mantle(request: httpx.Request) -> httpx.Response:
        bearer = request.headers.get("authorization", "")
        seen.append((request.url.path, bearer))
        if request.url.path == "/internal/personas":
            return httpx.Response(200, json={"personas": []})
        if request.url.path == f"/core/nodes/{SERVER}":
            if readable and bearer == f"Bearer {CALLER_MANTLE_TOKEN}":
                return httpx.Response(200, json={
                    "id": SERVER, "content_type": "application/vnd.agience.mcp-server+json",
                    "context": {"mcp_server": {"kind": "external"}}, "content": None,
                    "created_at": 0.0, "updated_at": 0.0, "version": "1",
                    "allowed_actions": ["read"]})
            return httpx.Response(404, json={"detail": "Not found"})
        return httpx.Response(404)

    import crystal.mantle as mantle_mod
    real = httpx.AsyncClient
    monkeypatch.setattr(mantle_mod.httpx, "AsyncClient",
                        lambda *a, **k: real(*a, transport=httpx.MockTransport(mantle), **k))
    from prism.trust import authority_trust, not_before, service_identity
    monkeypatch.setattr(service_identity, "sign_service_jwt", lambda audience: SERVICE_TOKEN)
    # The caller is a person whose Crystal delegation verifies, and exchanges for a Mantle token.
    monkeypatch.setattr(authority_trust, "verify_origin_jwt",
                        lambda token, expected_audience=None: {"sub": "u-caller"})
    from crystal import caller_token
    monkeypatch.setattr(caller_token, "_narrowed_to", lambda claims: "crystal")
    monkeypatch.setattr(not_before, "refused", lambda claims: False)

    async def for_mantle(raw):
        return CALLER_MANTLE_TOKEN
    monkeypatch.setattr(caller_token, "for_mantle", for_mantle)

    host = importlib.import_module("crystal.host")
    return TestClient(host.build_app([])), seen


def _call(client):
    return client.post(f"/{SERVER}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"Authorization": "Bearer crystal-delegation"})


def test_an_artifact_the_caller_may_not_read_is_404_and_never_read_as_crystal(monkeypatch):
    client, seen = _host(monkeypatch, readable=False)
    r = _call(client)
    assert r.status_code == 404
    reads = [bearer for path, bearer in seen if path.startswith("/core/nodes/")]
    assert reads == [f"Bearer {CALLER_MANTLE_TOKEN}"]
    assert not any(bearer == f"Bearer {SERVICE_TOKEN}" for path, bearer in seen
                   if path != "/internal/personas")


def test_an_artifact_the_caller_reads_is_dispatched_by_its_kind(monkeypatch):
    """The positive control: the caller's own read finds it, and its kind decides (an external
    server is refused 501, after the read)."""
    client, seen = _host(monkeypatch, readable=True)
    assert _call(client).status_code == 501
    assert [b for p, b in seen if p.startswith("/core/nodes/")] == [f"Bearer {CALLER_MANTLE_TOKEN}"]


def test_with_no_bearer_there_is_no_read(monkeypatch):
    client, seen = _host(monkeypatch, readable=True)
    r = client.post(f"/{SERVER}/mcp", json={})
    assert r.status_code in (401, 404)
    assert not [p for p, _ in seen if p.startswith("/core/nodes/")]
