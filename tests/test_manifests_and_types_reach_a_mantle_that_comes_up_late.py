"""Personas, operator manifests and type definitions reach a Mantle that comes up late.

All three are pushed from a background task at boot, through the one loop in `crystal.backoff`:
a transport error or a 5xx is retried on one backoff with no attempt
limit, and any other 4xx stops it.
Each test here keeps Mantle down for 20 attempts, longer than any fixed attempt count would wait,
then brings it up, and checks the push landed. The backoff's wait is replaced, so nothing sleeps.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx
import requests

from crystal import backoff, host
from crystal import push as push_mod
from crystal.operator_schema import OPERATOR_CONTENT_TYPE
from crystal.type_publish import publish_types

DOWN_FOR = 20


class _Waits:
    """Stands in for `asyncio.sleep`: records each backoff delay and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _http_error(cls, code: int, url: str):
    if cls is requests.HTTPError:
        resp = requests.Response()
        resp.status_code = code
        return requests.HTTPError(response=resp,
                                  request=requests.Request("POST", url).prepare())
    request = httpx.Request("PUT", url)
    return httpx.HTTPStatusError("mantle", request=request,
                                 response=httpx.Response(code, request=request))


def _operator(oid: str = "op.t.echo") -> dict:
    return {"id": oid, "content_type": OPERATOR_CONTENT_TYPE, "offer": "echo the input",
            "needs": ["compute.local"], "content": "echo", "created_by": "tester"}


class _ArtifactMantle:
    """Mantle's artifact surface: fails with `failures` in turn, then stores what it is sent."""

    failures: list = []
    stored: list = []
    tries = 0

    def __init__(self, base=None) -> None:
        pass

    def put_artifact(self, doc):
        cls = type(self)
        cls.tries += 1
        if cls.failures:
            raise cls.failures.pop(0)
        cls.stored.append(doc["id"])
        return doc


def _artifact_mantle(monkeypatch, failures):
    mantle = type("Mantle", (_ArtifactMantle,), {"failures": list(failures), "stored": [],
                                                 "tries": 0})
    monkeypatch.setattr(push_mod, "_MantleArtifactClient", mantle)
    return mantle


def _down_then_up_requests():
    """Alternating connection refusals and 503s: both mean Mantle has not answered yet."""
    return [requests.ConnectionError("connection refused") if i % 2 else
            _http_error(requests.HTTPError, 503, "https://mantle.test/artifacts")
            for i in range(DOWN_FOR)]


class _TypeMantle:
    def __init__(self, failures) -> None:
        self.failures = list(failures)
        self.calls: list = []

    async def put(self, path, body, *, token=None):
        self.calls.append(path)
        if self.failures:
            raise self.failures.pop(0)
        return {"stored": len(body["types"])}


class _Identity:
    def service_jwt(self, audience):
        return f"jwt-for-{audience}"


LEXICON = {"content_type": "text/x-wordnet", "offer": {"tags": ["lemmas"]}}


@dataclass
class _Persona:
    name: str
    fails: int
    calls: int = field(default=0)

    def register(self, register_persona) -> bool:
        self.calls += 1
        return self.calls > self.fails


def test_manifests_reach_a_mantle_down_for_twenty_attempts(monkeypatch):
    mantle = _artifact_mantle(monkeypatch, _down_then_up_requests())
    waits = _Waits()
    asyncio.run(push_mod.register_manifests([_operator("op.t.a"), _operator("op.t.b")],
                                            sleep=waits))
    assert mantle.stored == ["op.t.a", "op.t.b"]
    assert mantle.tries == DOWN_FOR + 2 and len(waits.delays) == DOWN_FOR


def test_a_manifest_push_mantle_refuses_is_not_retried(monkeypatch):
    mantle = _artifact_mantle(
        monkeypatch, [_http_error(requests.HTTPError, 403, "https://mantle.test/artifacts")])
    waits = _Waits()
    asyncio.run(push_mod.register_manifests([_operator()], sleep=waits))
    assert mantle.tries == 1 and mantle.stored == [] and waits.delays == []


def test_types_reach_a_mantle_down_for_twenty_attempts():
    failures = [httpx.ConnectError("down") if i % 2 else
                _http_error(httpx.HTTPStatusError, 502, "http://mantle/type-definitions/sage")
                for i in range(DOWN_FOR)]
    mantle = _TypeMantle(failures)
    waits = _Waits()
    result = asyncio.run(publish_types(mantle, _Identity(), "sage", [LEXICON], sleep=waits))
    assert result == {"stored": 1}
    assert len(mantle.calls) == DOWN_FOR + 1 and len(waits.delays) == DOWN_FOR


def test_a_type_publish_mantle_refuses_is_not_retried():
    mantle = _TypeMantle(
        [_http_error(httpx.HTTPStatusError, 401, "http://mantle/type-definitions/sage")])
    waits = _Waits()
    assert asyncio.run(publish_types(mantle, _Identity(), "sage", [LEXICON], sleep=waits)) is None
    assert len(mantle.calls) == 1 and waits.delays == []


def test_personas_register_with_a_gateway_down_for_twenty_attempts():
    personas = [_Persona("zeta", fails=DOWN_FOR), _Persona("qux", fails=0)]
    waits = _Waits()
    asyncio.run(host._self_register_all(personas, sleep=waits))
    assert [p.calls for p in personas] == [DOWN_FOR + 1, 1], \
        "a persona that landed is not pushed again while another is still retrying"
    assert len(waits.delays) == DOWN_FOR


def test_all_three_wait_on_the_same_backoff(monkeypatch):
    _artifact_mantle(monkeypatch, _down_then_up_requests())
    manifests, types, personas = _Waits(), _Waits(), _Waits()
    asyncio.run(push_mod.register_manifests([_operator()], sleep=manifests))
    asyncio.run(publish_types(_TypeMantle([httpx.ConnectError("down")] * DOWN_FOR), _Identity(),
                              "sage", [LEXICON], sleep=types))
    asyncio.run(host._self_register_all([_Persona("zeta", fails=DOWN_FOR)], sleep=personas))
    assert manifests.delays == types.delays == personas.delays
    assert manifests.delays[0] == backoff.FIRST_DELAY_S
    assert max(manifests.delays) == backoff.CEILING_S
