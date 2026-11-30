"""A prism asks Crystal whether a crystal activates on it: Crystal checks the structure, then the
claimed sha, then the reach of every requirement over what the prism advertises. A client displays
the answer; it never runs the checks itself."""
from __future__ import annotations

from fastapi.testclient import TestClient

from crystal.crystal_model import crystal_sha
from crystal.main import app

AUTH = {"Authorization": "Bearer t"}


def _crystal(**kw):
    c = {
        "name": "crystal.lexicon",
        "facets": [{"name": "chat", "direction": "both"}],
        "tektons": [{"name": "sage", "domain": "knowledge"}],
        "organons": [{"name": "op.respond", "requires": ["compute.local", "store.read"]}],
        "created_by": "person-1",
    }
    c.update(kw)
    return c


def _ask(body, headers=AUTH):
    return TestClient(app).post("/crystals/activate", json=body, headers=headers)


def test_a_crystal_missing_a_required_field_is_refused():
    c = _crystal()
    del c["created_by"]
    r = _ask({"crystal": c, "capabilities": ["compute.local", "store.read"]})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["kind"] == "invalid-structure"
    assert "missing required field: created_by" in detail["problems"]


def test_a_claimed_sha_the_structure_does_not_hash_to_is_refused():
    r = _ask({"crystal": _crystal(sha256="0" * 64), "capabilities": []})
    assert r.status_code == 422
    assert r.json()["detail"]["kind"] == "integrity"


def test_a_crystal_activates_when_every_requirement_is_advertised():
    c = _crystal()
    r = _ask({"crystal": {**c, "sha256": crystal_sha(c)},
              "capabilities": ["compute.local", "store.read", "ui.render"]})
    assert r.status_code == 200
    got = r.json()
    assert got["activates"] is True and got["missing"] == []
    assert got["requires"] == ["compute.local", "store.read"]
    assert got["sha256"] == crystal_sha(c) == got["crystal"]["sha256"]


def test_a_requirement_out_of_reach_is_named_and_the_crystal_does_not_activate():
    r = _ask({"crystal": _crystal(), "capabilities": ["compute.local"]})
    assert r.status_code == 200
    got = r.json()
    assert got["activates"] is False and got["missing"] == ["store.read"]
    assert [m["basis"] for m in got["reach"]] == ["exact", None]


def test_no_caller_no_answer():
    assert _ask({"crystal": _crystal()}, headers={}).status_code == 401
