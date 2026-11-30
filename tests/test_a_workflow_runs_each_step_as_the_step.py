"""A workflow's steps run under the artifact that holds them (FR-007).

Whichever artifact holds a step holds that step's grants (decided 2026-11-17). A workflow run on a
delegation narrowed to Crystal exchanges it at Origin once for the workflow's own token, which
reaches what the workflow holds grants on; every inline step's Mantle reads and persona hop are on
that token, and a step the workflow holds no Invoke on is refused with nothing sent for it. A step
that is its own artifact (a workflow nested as a step) is exchanged for under the workflow's token
and runs its own steps on the token Origin makes for it.
"""
import asyncio
import json

from crystal import caller_token as ct

from .test_crystal_runs_a_workflow import OPERATOR, PLATFORM, STEPS, TRANSFORM, Mantle, Mcp, _dispatcher

PERSON = {"sub": "alice", "principal_type": "delegation", "aud": "crystal",
          "act": {"sub": "crystal"}, "scope": "persona:crystal"}


def _child_claims(parent, step):
    return {**PERSON, "act": {"sub": parent, "act": {"sub": "crystal"}}, "artifact": step,
            "hop": {"from": "crystal", "kind": "artifact", "parent": parent}}


def _origin(monkeypatch, holds):
    """Origin as Crystal meets it: a step's token for each (parent, step) the parent holds, its
    server delegation, and a hop to each persona from it."""
    asked = []

    async def child(narrowed, parent, step):
        asked.append((narrowed, parent, step))
        return f"child:{parent}:{step}" if (parent, step) in holds else None

    def verify(tok):
        _, parent, step = tok.split(":")
        return _child_claims(parent, step)


    async def for_crystal(narrowed):
        return f"mantle<{narrowed}>"

    async def hop(narrowed, slug):
        return f"{slug}<{narrowed}>"
    monkeypatch.setattr(ct, "child", child)
    monkeypatch.setattr(ct, "_verify_origin", verify)
    monkeypatch.setattr(ct, "_exchange_for_crystal", for_crystal)
    monkeypatch.setattr(ct, "hop", hop)
    return asked


class Held(Mantle):
    """Mantle answering Invoke only on what each token reaches; the person reaches the workflow."""

    def __init__(self, docs, platform, reach):
        super().__init__(docs, platform)
        self.reach = {"mantle<wf-delegation>": {"wf"}, **reach}

    async def my_access(self, rid, action, *, token=None):
        self.calls.append(("my_access", rid, action, token))
        return rid in self.reach.get(token, ())


NESTED = {"run": {"type": "workflow", "steps": [
    {"name": "Tell", "key": "n1", "operator_id": "op-tell", "arguments": {"what": "$.previous"}}]}}


def _docs():
    return {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
            "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"},
            "sub": {"id": "sub", "root_id": "sub", "content_type": TRANSFORM,
                    "context": json.dumps(NESTED)}}


def _run(mantle, mcp, steps=STEPS):
    caller = ct.Caller(raw="wf-delegation", claims=PERSON, narrowed="crystal")
    body = {"context": {"run": {"type": "workflow", "steps": steps}}}
    return asyncio.run(_dispatcher(mantle, mcp).dispatch(
        "wf", "invoke", body, token="mantle<wf-delegation>", persona_token=caller.for_persona_hop,
        caller=caller))


OWN = "mantle<child:wf:wf>"


def test_inline_steps_run_on_the_workflow_s_own_token(monkeypatch):
    asked = _origin(monkeypatch, {("wf", "wf")})
    mantle, mcp = Held(_docs(), PLATFORM, {OWN: {"op-list", "op-tell"}}), Mcp()
    out = _run(mantle, mcp)
    assert json.loads(out["content"][0]["text"])["status"] == "completed"
    assert asked == [("wf-delegation", "wf", "wf")]
    # Every inline step reads its operator on the workflow's token, and hops to its persona on the run's delegation.
    assert ("get", "op-list", OWN) in mantle.calls
    assert ("my_access", "op-tell", "invoke", OWN) in mantle.calls
    assert [c[3] for c in mcp.calls] == ["sage<wf-delegation>", "iris<wf-delegation>"]


def test_a_workflow_origin_makes_no_token_for_runs_no_step(monkeypatch):
    _origin(monkeypatch, set())
    mantle, mcp = Held(_docs(), PLATFORM, {}), Mcp()
    out = _run(mantle, mcp)
    assert out["isError"] is True and "no invoke on it" in out["content"][0]["text"]
    assert not mcp.calls


def test_a_step_the_workflow_holds_no_invoke_on_is_refused_and_nothing_is_sent(monkeypatch):
    _origin(monkeypatch, {("wf", "wf")})
    mantle, mcp = Held(_docs(), PLATFORM, {OWN: {"op-list"}}), Mcp()
    out = _run(mantle, mcp)
    assert out["isError"] is True and "may not invoke" in out["content"][0]["text"]
    assert [c[3] for c in mcp.calls] == ["sage<wf-delegation>"]


def test_a_nested_step_runs_its_own_steps_on_its_own_token(monkeypatch):
    asked = _origin(monkeypatch, {("wf", "wf"), ("wf", "sub")})
    steps = [STEPS[0], {"name": "Sub", "key": "s2", "operator_id": "sub", "arguments": {}}]
    sub = "mantle<child:wf:sub>"
    mantle, mcp = Held(_docs(), PLATFORM, {OWN: {"op-list", "sub"}, sub: {"op-tell"}}), Mcp()
    out = _run(mantle, mcp, steps)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert asked == [("wf-delegation", "wf", "wf"), ("child:wf:wf", "wf", "sub")]
    assert ("my_access", "op-tell", "invoke", sub) in mantle.calls
    assert ("my_access", "op-tell", "invoke", OWN) not in mantle.calls
    assert [c[3] for c in mcp.calls] == ["sage<wf-delegation>", "iris<wf-delegation>"]


def test_a_caller_crystal_cannot_read_runs_its_steps_on_its_own_token(monkeypatch):
    asked = _origin(monkeypatch, set())
    mantle, mcp = Mantle(_docs(), PLATFORM), Mcp()
    key = ct.Caller(raw="agk-key")
    assert not key.invokes_children
    out = asyncio.run(_dispatcher(mantle, mcp).dispatch(
        "wf", "invoke", {"context": {"run": {"type": "workflow", "steps": STEPS}}}, token="agk-key",
        caller=key))
    assert json.loads(out["content"][0]["text"])["status"] == "completed" and not asked
    assert [c[3] for c in mcp.calls] == ["agk-key", "agk-key"]


def test_a_child_s_token_is_narrowed_to_crystal_only_as_origin_issues_it():
    assert ct._narrowed_to(_child_claims("wf", "op-list")) == "crystal"
    forged = [
        {**_child_claims("wf", "s"), "act": {"sub": "wf", "act": {"sub": "sage"}}},
        {**_child_claims("wf", "s"), "hop": {"from": "sage", "kind": "artifact", "parent": "wf"}},
        {**_child_claims("wf", "s"), "hop": {"from": "crystal", "kind": "artifact", "parent": "x"}},
        {**_child_claims("wf", "s"), "hop": {"from": "crystal", "parent": "wf"}},
        {k: v for k, v in _child_claims("wf", "s").items() if k != "artifact"},
        {**_child_claims("wf", "s"), "scope": "persona:crystal persona:sage"},
    ]
    for claims in forged:
        assert ct._narrowed_to(claims) is None, claims


class Linked(Held):
    """Mantle listing each link only to a token that may read what it links."""

    def __init__(self, docs, platform, reach, links):
        super().__init__(docs, platform, reach)
        self.all_links = links

    async def links(self, aid, name, *, token=None):
        self.calls.append(("links", aid, name, token))
        return [m for m in self.all_links if m["root_id"] in self.reach.get(token, ())]


def test_a_step_s_links_are_read_on_the_workflow_s_own_token(monkeypatch):
    """The run's token reaches the workflow; the note a step reads is held by the workflow."""
    _origin(monkeypatch, {("wf", "wf")})
    steps = [{"name": "Tell", "key": "s1", "operator_id": "op-tell",
              "arguments": {"what": "@link.s1.evidence"}}]
    mantle = Linked(_docs(), PLATFORM, {OWN: {"op-tell", "note"}},
                    [{"relationship": "s1.evidence", "root_id": "note", "id": "note"}])
    mcp = Mcp()
    out = _run(mantle, mcp, steps)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert ("links", "wf", "*", OWN) in mantle.calls
    assert mcp.calls[0][2] == {"what": "note"}


class Unlisted(Linked):
    """Mantle refusing the workflow's own token the listing of the workflow's children."""

    async def links(self, aid, name, *, token=None):
        if token == OWN:
            self.calls.append(("links", aid, name, token))
            import httpx
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://m"),
                                        response=httpx.Response(404))
        return await super().links(aid, name, token=token)


def test_a_step_s_links_are_read_on_the_run_s_token_when_the_workflow_s_is_refused(monkeypatch):
    """A link the run's token may read is found though the workflow's own token reads no listing."""
    _origin(monkeypatch, {("wf", "wf")})
    steps = [{"name": "Tell", "key": "s1", "operator_id": "op-tell",
              "arguments": {"what": "@link.s1.evidence"}}]
    mantle = Unlisted(_docs(), PLATFORM, {OWN: {"op-tell"}, "mantle<wf-delegation>": {"wf", "note"}},
                      [{"relationship": "s1.evidence", "root_id": "note", "id": "note"}])
    mcp = Mcp()
    out = _run(mantle, mcp, steps)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert ("links", "wf", "*", "mantle<wf-delegation>") in mantle.calls
    assert mcp.calls[0][2] == {"what": "note"}


class InvokeOnly(Held):
    """Mantle as it holds a saved workflow's step grants: the workflow holds Invoke on each
    operator and no Read; the person reads the operators."""

    def __init__(self, docs, platform, reach, reads):
        super().__init__(docs, platform, reach)
        self.reads = reads

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        self.calls.append(("get", aid, token))
        return self.docs.get(aid) if aid in self.reads.get(token, ()) else None


def test_an_operator_the_workflow_may_invoke_and_not_read_is_read_on_the_run_s_token(monkeypatch):
    _origin(monkeypatch, {("wf", "wf")})
    mantle = InvokeOnly(_docs(), PLATFORM, {OWN: {"op-list", "op-tell"}},
                        {"mantle<wf-delegation>": {"wf", "op-list", "op-tell"}})
    mcp = Mcp()
    out = _run(mantle, mcp)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert ("get", "op-list", OWN) in mantle.calls
    assert ("get", "op-list", "mantle<wf-delegation>") in mantle.calls
    assert ("my_access", "op-tell", "invoke", OWN) in mantle.calls
    assert [c[3] for c in mcp.calls] == ["sage<wf-delegation>", "iris<wf-delegation>"]


def test_an_operator_read_on_the_run_s_token_still_needs_the_workflow_s_invoke(monkeypatch):
    _origin(monkeypatch, {("wf", "wf")})
    mantle = InvokeOnly(_docs(), PLATFORM, {OWN: {"op-list"}},
                        {"mantle<wf-delegation>": {"wf", "op-list", "op-tell"}})
    mcp = Mcp()
    out = _run(mantle, mcp)
    assert out["isError"] is True and "may not invoke" in out["content"][0]["text"]
    assert [c[3] for c in mcp.calls] == ["sage<wf-delegation>"]
