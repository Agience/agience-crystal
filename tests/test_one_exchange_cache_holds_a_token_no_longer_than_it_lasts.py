"""Crystal holds each token it got from Origin by exchange in one bounded cache: no longer than the
token or the token it was exchanged from lasts, dropped once it ends, and fetched once for any
number of concurrent callers.
"""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from crystal import caller_token as C


def _jwt(exp: float) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(C.time, "time", lambda: now["t"])
    monkeypatch.setattr(C, "_HELD", {})
    monkeypatch.setattr(C, "_IN_FLIGHT", {})
    return now


class _Asked(list):
    """The forms Origin's token endpoint was sent; `answer` says what it answers each."""

    def answer(self, form):
        return f"hop:{form.get('audience') or form.get('resource')}"


@pytest.fixture
def origin(monkeypatch):
    asked = _Asked()

    async def post(form):
        asked.append(form)
        await asyncio.sleep(0.02)
        return asked.answer(form)

    monkeypatch.setattr(C, "_post_token_exchange", post)
    monkeypatch.setattr(C, "_client_assertion", lambda subject: "crystal-assertion")
    return asked


def test_ten_concurrent_hops_make_one_post(clock, origin):
    async def ten():
        return await asyncio.gather(*(C.hop("crystal-token", "sage") for _ in range(10)))

    assert asyncio.run(ten()) == ["hop:sage"] * 10
    assert len(origin) == 1
    assert C._IN_FLIGHT == {}


def test_concurrent_child_exchanges_for_one_step_make_one_post(clock, origin):
    async def five():
        return await asyncio.gather(*(C.child("crystal-token", "wf", "step") for _ in range(5)))

    assert asyncio.run(five()) == ["hop:step"] * 5
    assert len(origin) == 1


def test_a_token_is_held_no_longer_than_it_lasts(clock, origin):
    issued = _jwt(clock["t"] + 60)
    origin.answer = lambda form: issued
    assert asyncio.run(C.hop("crystal-token", "sage")) == issued
    (until,) = [u for _t, u in C._HELD.values()]
    assert until == clock["t"] + 60 - C._SKEW_S


def test_a_token_is_held_no_longer_than_its_subject_lasts(clock, origin):
    subject = _jwt(clock["t"] + 30)
    asyncio.run(C.hop(subject, "sage"))
    (until,) = [u for _t, u in C._HELD.values()]
    assert until == clock["t"] + 30 - C._SKEW_S


def test_an_ended_token_is_never_handed_out_and_is_gone_after_the_next_call(clock, origin):
    origin.answer = lambda form: _jwt(clock["t"] + 60) if form.get("audience") == "sage" else "other"
    asyncio.run(C.hop("crystal-token", "sage"))
    clock["t"] += 60
    asyncio.run(C.hop("crystal-token", "iris"))
    assert ("hop", "crystal-token", "sage") not in C._HELD
    asyncio.run(C.hop("crystal-token", "sage"))
    assert len(origin) == 3                                   # fetched again, not handed out


def test_a_token_already_ended_is_not_held(clock, origin):
    origin.answer = lambda form: _jwt(clock["t"] + 5)
    asyncio.run(C.hop("crystal-token", "sage"))
    assert C._HELD == {}


def test_the_cache_is_bounded(clock, origin, monkeypatch):
    monkeypatch.setattr(C, "_HELD_MAX", 3)
    for slug in ("a", "b", "c", "d", "e"):
        asyncio.run(C.hop("crystal-token", slug))
        clock["t"] += 1
    asyncio.run(C.hop("crystal-token", "f"))
    assert len(C._HELD) == 3
    assert ("hop", "crystal-token", "a") not in C._HELD


def test_a_refused_exchange_is_not_held(clock, origin):
    origin.answer = lambda form: None
    assert asyncio.run(C.hop("crystal-token", "sage")) is None
    assert C._HELD == {} and C._IN_FLIGHT == {}
