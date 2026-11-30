"""The boot operator push says why it did not register, and retries only what can change.

A definition that fails the operator schema fails it on every attempt: it is named once in a
warning, never sent, and never retried. Mantle not answering (a transport error or a 5xx) is
retried, and the give-up warning carries the last error. Mantle answering no (a 4xx) is not
retried.
"""
from __future__ import annotations

import asyncio
import logging

import requests

from crystal import push as push_mod
from crystal.operator_schema import OPERATOR_CONTENT_TYPE


def _valid(oid="op.t.echo"):
    return {"id": oid, "content_type": OPERATOR_CONTENT_TYPE, "offer": "echo the input",
            "needs": ["compute.local"], "content": "echo", "created_by": "tester"}


def _artifact_shaped(oid="op.t.bare"):
    """The shape a persona registrar writes today: the offer text in `context`, no `needs`."""
    return {"id": oid, "content_type": OPERATOR_CONTENT_TYPE, "state": "live",
            "context": "echo the input", "content": "echo", "created_by": "tester"}


class _Calls:
    def __init__(self, fail=None):
        self.n, self.fail = 0, fail

    def __call__(self, *a, **kw):
        self.n += 1
        if self.fail is not None:
            raise self.fail
        raise AssertionError("no HTTP request was expected")


def _no_http(monkeypatch, fail=None):
    calls = _Calls(fail)
    for verb in ("get", "post", "patch"):
        monkeypatch.setattr(push_mod.requests, verb, calls)
    monkeypatch.setattr(push_mod, "_service_token", lambda: "")
    # The collection id comes from the install's namespace; pinned so the push reaches HTTP.
    monkeypatch.setattr(push_mod, "platform_operators_id", lambda: "platform-operators")
    return calls


def _no_sleep(monkeypatch):
    slept = []

    async def sleep(d):
        slept.append(d)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return slept


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "operators.push" and r.levelno >= logging.WARNING]


def test_a_definition_that_fails_the_schema_is_named_and_never_sent(monkeypatch, caplog):
    calls = _no_http(monkeypatch)
    slept = _no_sleep(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="operators.push")
    asyncio.run(push_mod.register_manifests_with_retry([_artifact_shaped("op.t.a"),
                                                        _artifact_shaped("op.t.b")]))
    assert calls.n == 0 and slept == []
    (w,) = _warnings(caplog)
    assert "2 of 2" in w and "missing required field: needs (2)" in w
    assert "missing required field: offer (2)" in w
    assert "unreachable" not in w


def test_an_unreachable_mantle_is_retried_and_the_error_is_reported(monkeypatch, caplog):
    calls = _no_http(monkeypatch, requests.ConnectionError("connection refused"))
    slept = _no_sleep(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="operators.push")
    asyncio.run(push_mod.register_manifests_with_retry([_valid()]))
    assert calls.n == 15 and len(slept) == 15
    (w,) = _warnings(caplog)
    assert "ConnectionError: connection refused" in w and "1 operators" in w


def test_a_mantle_that_answers_no_is_not_retried(monkeypatch, caplog):
    resp = requests.Response()
    resp.status_code = 401
    req = requests.Request("GET", "https://mantle.test/artifacts/visible").prepare()
    calls = _no_http(monkeypatch, requests.HTTPError(response=resp, request=req))
    slept = _no_sleep(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="operators.push")
    asyncio.run(push_mod.register_manifests_with_retry([_valid()]))
    assert calls.n == 1 and slept == []
    (w,) = _warnings(caplog)
    assert "refused" in w and "HTTP 401" in w


def test_valid_definitions_are_pushed_beside_invalid_ones(monkeypatch, caplog):
    sent = []

    class _Client:
        def __init__(self, base=None):
            pass

        def put_artifact(self, doc):
            sent.append(doc["id"])
            return doc

    monkeypatch.setattr(push_mod, "_MantleArtifactClient", _Client)
    caplog.set_level(logging.DEBUG, logger="operators.push")
    n = push_mod.push_operator_manifests([_valid("op.t.good"), _artifact_shaped("op.t.bad")])
    assert n == 1 and sent == ["op.t.good"]
    assert any("1 of 2" in w for w in _warnings(caplog))
