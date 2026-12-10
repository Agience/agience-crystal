"""The persona tools' operator definitions go to Mantle in one idempotent publish, and the push
creates no artifact and writes no grant.

Created as artifacts in the platform operators' collection, each definition cost a creation grant
and a containment edge the authority never co-signed, and its create answered 404 until the
collection's grant arrived, retried for a minute after every install (B-7095, B-7101). Mantle now
stores them system-owned through `PUT /operator-definitions/{server}`.
"""
from __future__ import annotations

from crystal import push as push_mod
from crystal.operator_schema import OPERATOR_CONTENT_TYPE


def _op(oid):
    return {"id": oid, "content_type": OPERATOR_CONTENT_TYPE, "offer": "echo the input",
            "needs": ["compute.local"], "content": "echo", "created_by": "tester"}


class _Answer:
    status_code = 200
    content = b"{}"

    def raise_for_status(self):
        return None

    def json(self):
        return {"stored": 2, "unchanged": 0, "archived": 0, "refused": {}}


def test_every_definition_goes_in_one_put_and_nothing_is_created(monkeypatch):
    calls = []

    def put(url, json=None, headers=None, timeout=None):
        calls.append(("put", url, json))
        return _Answer()

    def refused(*a, **k):
        raise AssertionError("the push only publishes")

    monkeypatch.setattr(push_mod.requests, "put", put)
    for verb in ("get", "post", "patch"):
        monkeypatch.setattr(push_mod.requests, verb, refused)
    monkeypatch.setattr(push_mod, "_service_token", lambda: "service-token")

    n = push_mod.push_operator_manifests([_op("op.t.a"), _op("op.t.b")], base="https://m.test")

    assert n == 2
    ((verb, url, body),) = calls
    assert url == "https://m.test/operator-definitions/personas"
    assert sorted(d["id"] for d in body["operators"]) == ["op.t.a", "op.t.b"]
