"""Review 11, H3: Crystal never receives or forwards a caller's full person token.

The web app exchanges the person's token at Origin before it calls Crystal: for a persona's own
surface (`/personas/{name}/...`) a delegation narrowed to that persona, which Crystal forwards to
that persona alone; for Crystal's own work a delegation narrowed to Crystal, which Crystal exchanges
at Origin for its own server delegation before it calls Mantle. A person's full access token is
refused at Crystal's door, and Origin's sign-in bounds are honoured.
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from crystal import caller_token as C
from crystal.main import app
from crystal.operator_gate import OperatorGate
from crystal.personas import PersonaGateway
from crystal.topology import Topology


def _claims(**kw):
    base = {"iss": "https://platform.test", "sub": "user-1", "iat": 1, "exp": 2**40}
    base.update(kw)
    return base


PERSON = _claims(aud="https://platform.test")
FOR_SERAPH = _claims(aud="seraph", act={"sub": "seraph"}, principal_type="delegation",
                     scope="persona:seraph")
FOR_IRIS = _claims(aud="iris", act={"sub": "iris"}, principal_type="delegation",
                   scope="persona:iris")
FOR_CRYSTAL = _claims(aud="crystal", act={"sub": "crystal"}, principal_type="delegation",
                      scope="persona:crystal")
TOKENS = {"person-token": PERSON, "seraph-token": FOR_SERAPH, "iris-token": FOR_IRIS,
          "crystal-token": FOR_CRYSTAL}


@pytest.fixture(autouse=True)
def origin_signed(monkeypatch):
    monkeypatch.setattr(C, "_verify_origin", lambda t: TOKENS.get(t))


class FakeMcp:
    def __init__(self):
        self.calls = []

    async def request(self, endpoint, method, params, *, token=None):
        self.calls.append((endpoint, method, token))
        return {"content": [{"type": "text", "text": "ok"}]}


class _NoOperators:
    async def platform_operators(self, *, token=None):
        return []


def _client(mcp):
    topo = Topology()
    topo.register("seraph", "http://127.0.0.1:8085/seraph/mcp")
    app.state.personas = PersonaGateway(topo, mcp)
    app.state.operator_gate = OperatorGate(_NoOperators())
    return TestClient(app)


def _call(client, token):
    return client.post("/personas/seraph/tools/call", json={"name": "t", "arguments": {}},
                       headers={"Authorization": f"Bearer {token}"})


def test_a_person_s_own_token_is_refused_at_the_door():
    mcp = FakeMcp()
    r = _call(_client(mcp), "person-token")
    assert r.status_code == 401 and mcp.calls == []


def test_a_persona_gets_only_the_delegation_narrowed_to_it():
    mcp = FakeMcp()
    c = _client(mcp)
    assert _call(c, "seraph-token").status_code == 200
    assert mcp.calls == [("http://127.0.0.1:8085/seraph/mcp", "tools/call", "seraph-token")]
    for other in ("iris-token", "crystal-token"):
        assert _call(c, other).status_code == 403
    assert len(mcp.calls) == 1


def test_crystal_s_own_delegation_is_exchanged_before_mantle_sees_it(monkeypatch):
    asked = []

    async def exchange(narrowed):
        asked.append(narrowed)
        return "crystal-server-delegation"

    monkeypatch.setattr(C, "_exchange_for_crystal", exchange)
    import asyncio
    caller = asyncio.run(C.resolve("crystal-token"))
    assert asyncio.run(caller.for_mantle()) == "crystal-server-delegation"
    assert asyncio.run(caller.for_mantle()) == "crystal-server-delegation"
    assert asyncio.run(caller.for_persona("seraph")) is None
    assert asyncio.run(C.resolve("seraph-token")).person is False


def test_a_token_from_before_its_person_s_sign_in_bound_is_refused(monkeypatch):
    from prism.trust import not_before
    nb = not_before.NotBefore("http://origin.test")
    nb.apply({"entries": [{"sub": "user-1", "not_before": 10}]})
    monkeypatch.setattr(not_before, "_shared", nb)
    mcp = FakeMcp()
    assert _call(_client(mcp), "seraph-token").status_code == 401 and mcp.calls == []


# ── BUG-119: concurrent calls share one exchange ─────────────────────────────────────────────────

class _Ident:
    def service_jwt(self, aud, **kw):
        return "crystal-service-jwt"


class _Origin:
    """A stand-in for httpx.AsyncClient at Origin: records each POST's subject token, answers
    after a pause so the callers overlap, with `status` (or raises `error`)."""
    posts = []
    status = 200
    error = None

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, **kw):
        import asyncio

        import httpx
        _Origin.posts.append(json["subject_token"])
        await asyncio.sleep(0.05)
        if _Origin.error is not None:
            raise _Origin.error
        return httpx.Response(_Origin.status, json={"token": "server-for-" + json["subject_token"]})


@pytest.fixture
def origin(monkeypatch):
    import httpx
    monkeypatch.setattr(C, "_EXCHANGED", {})
    monkeypatch.setattr(C, "_IN_FLIGHT", {})
    monkeypatch.setattr(C, "_identity", lambda: _Ident())
    monkeypatch.setattr(httpx, "AsyncClient", _Origin)
    monkeypatch.setattr(_Origin, "posts", [])
    monkeypatch.setattr(_Origin, "status", 200)
    monkeypatch.setattr(_Origin, "error", None)
    return _Origin


def test_concurrent_calls_for_one_token_make_one_exchange(origin):
    import asyncio

    async def four():
        return await asyncio.gather(*(C.for_mantle("crystal-token") for _ in range(4)))

    assert asyncio.run(four()) == ["server-for-crystal-token"] * 4
    assert origin.posts == ["crystal-token"]
    assert C._IN_FLIGHT == {}


def test_concurrent_calls_for_two_tokens_do_not_share(origin):
    import asyncio

    async def both():
        return await asyncio.gather(C._exchange_for_crystal("a"), C._exchange_for_crystal("b"),
                                    C._exchange_for_crystal("a"), C._exchange_for_crystal("b"))

    assert asyncio.run(both()) == ["server-for-a", "server-for-b", "server-for-a", "server-for-b"]
    assert sorted(origin.posts) == ["a", "b"]


@pytest.mark.parametrize("failure", ["refused", "raised"])
def test_a_failed_exchange_is_not_held(origin, failure):
    import asyncio

    import httpx
    if failure == "refused":
        origin.status = 502
    else:
        origin.error = httpx.ConnectError("origin down")
    assert asyncio.run(C._exchange_for_crystal("crystal-token")) is None
    assert C._EXCHANGED == {} and C._IN_FLIGHT == {}
    origin.status, origin.error = 200, None
    assert asyncio.run(C._exchange_for_crystal("crystal-token")) == "server-for-crystal-token"
    assert origin.posts == ["crystal-token", "crystal-token"]


@pytest.fixture
def key_loads(monkeypatch, tmp_path):
    from crystal import config
    from crystal.identity import CrystalIdentity
    loads = []

    def load(keys_dir, origin_uri):
        pem = os.path.join(keys_dir, "crystal.private.pem") if keys_dir else ""
        if not pem or not os.path.exists(pem):
            return None
        loads.append(keys_dir)
        return _Ident()

    monkeypatch.setattr(C, "_IDENTITY", {})
    monkeypatch.setattr(CrystalIdentity, "load", staticmethod(load))
    monkeypatch.setattr(config, "KEYS_DIR", str(tmp_path))
    return loads


def test_crystal_s_identity_is_read_once(key_loads, tmp_path):
    (tmp_path / "crystal.private.pem").write_bytes(b"key one")
    first = C._identity()
    assert first is not None and C._identity() is first and len(key_loads) == 1


def test_the_held_identity_follows_the_key(key_loads, tmp_path, monkeypatch):
    from crystal import config
    pem = tmp_path / "crystal.private.pem"
    pem.write_bytes(b"key one")
    first = C._identity()
    pem.write_bytes(b"key two, rotated")
    os.utime(pem, ns=(10**18, 10**18))
    second = C._identity()
    assert second is not first and len(key_loads) == 2
    other = tmp_path / "other"
    other.mkdir()
    (other / "crystal.private.pem").write_bytes(b"key three")
    monkeypatch.setattr(config, "KEYS_DIR", str(other))
    assert C._identity() is not second and len(key_loads) == 3 and len(C._IDENTITY) == 1
    monkeypatch.setattr(config, "KEYS_DIR", str(tmp_path / "missing"))
    assert C._identity() is None and C._IDENTITY == {}


def test_no_key_is_not_held(key_loads, tmp_path):
    assert C._identity() is None and C._IDENTITY == {}
    (tmp_path / "crystal.private.pem").write_bytes(b"provisioned later")
    assert C._identity() is not None and len(key_loads) == 1
