"""A workflow the core holds runs on the delegation its run came with (decided 2026-12-10).

Mantle's core decides reach on its nodes alone and Origin's replica never sees them, so a run
asks Origin for nothing: no token for the workflow, none for a step. Every step, and every step
of a workflow nested as a step, runs on the run's own delegation (for Run now or a timer, the job
delegation the person approved), and each step needs the person's own Invoke on its operator.
"""
import asyncio
import json

from crystal import caller_token as ct

from .test_crystal_runs_a_workflow import OPERATOR, PLATFORM, STEPS, TRANSFORM, Mantle, Mcp, _dispatcher

PERSON = {"sub": "alice", "principal_type": "delegation", "aud": "crystal",
          "act": {"sub": "crystal"}, "scope": "persona:crystal"}
RUN = "mantle<job-delegation>"


def _origin_knows_no_core_node(monkeypatch):
    """Origin as it is for a core-only workflow: its replica holds nothing, so any artifact
    exchange would be refused. The run must not ask for one."""
    asked = []

    async def exchange(narrowed, target):
        asked.append(target)
        return None

    async def for_crystal(narrowed):
        return f"mantle<{narrowed}>"

    async def hop(narrowed, slug):
        return f"{slug}<{narrowed}>"
    monkeypatch.setattr(ct, "_exchange_at_origin", exchange)
    monkeypatch.setattr(ct, "_exchange_for_crystal", for_crystal)
    monkeypatch.setattr(ct, "hop", hop)
    return asked


class Core(Mantle):
    """Mantle's core answering Invoke only on what the run's delegation reaches."""

    def __init__(self, docs, platform, reach):
        super().__init__(docs, platform)
        self.reach = reach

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
    caller = ct.Caller(raw="job-delegation", claims=PERSON, narrowed="crystal")
    body = {"context": {"run": {"type": "workflow", "steps": steps}}}
    return asyncio.run(_dispatcher(mantle, mcp).dispatch(
        "wf", "invoke", body, token=RUN, persona_token=caller.for_persona_hop, caller=caller))


def test_a_core_workflow_runs_every_step_on_the_run_s_delegation_with_origin_asked_nothing(monkeypatch):
    asked = _origin_knows_no_core_node(monkeypatch)
    mantle, mcp = Core(_docs(), PLATFORM, {RUN: {"wf", "op-list", "op-tell"}}), Mcp()
    out = _run(mantle, mcp)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert asked == []
    assert ("my_access", "op-list", "invoke", RUN) in mantle.calls
    assert ("my_access", "op-tell", "invoke", RUN) in mantle.calls
    assert [c[3] for c in mcp.calls] == ["sage<job-delegation>", "iris<job-delegation>"]


def test_a_step_the_person_holds_no_invoke_on_is_refused_and_nothing_is_sent_for_it(monkeypatch):
    _origin_knows_no_core_node(monkeypatch)
    mantle, mcp = Core(_docs(), PLATFORM, {RUN: {"wf", "op-list"}}), Mcp()
    out = _run(mantle, mcp)
    assert out["isError"] is True and "may not invoke" in out["content"][0]["text"]
    assert [c[3] for c in mcp.calls] == ["sage<job-delegation>"]


def test_a_workflow_nested_as_a_step_runs_its_steps_on_the_same_delegation(monkeypatch):
    asked = _origin_knows_no_core_node(monkeypatch)
    steps = [STEPS[0], {"name": "Sub", "key": "s2", "operator_id": "sub", "arguments": {}}]
    mantle, mcp = Core(_docs(), PLATFORM, {RUN: {"wf", "op-list", "sub", "op-tell"}}), Mcp()
    out = _run(mantle, mcp, steps)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert asked == []
    assert ("my_access", "op-tell", "invoke", RUN) in mantle.calls
    assert [c[3] for c in mcp.calls] == ["sage<job-delegation>", "iris<job-delegation>"]


class Linked(Core):
    """Mantle listing each link only to a token that may read what it links."""

    def __init__(self, docs, platform, reach, links):
        super().__init__(docs, platform, reach)
        self.all_links = links

    async def links(self, aid, name, *, token=None):
        self.calls.append(("links", aid, name, token))
        return [m for m in self.all_links if m["root_id"] in self.reach.get(token, ())]


def test_a_step_s_links_are_read_on_the_run_s_delegation(monkeypatch):
    _origin_knows_no_core_node(monkeypatch)
    steps = [{"name": "Tell", "key": "s1", "operator_id": "op-tell",
              "arguments": {"what": "@link.s1.evidence"}}]
    mantle = Linked(_docs(), PLATFORM, {RUN: {"wf", "op-tell", "note"}},
                    [{"relationship": "s1.evidence", "root_id": "note", "id": "note"}])
    mcp = Mcp()
    out = _run(mantle, mcp, steps)
    assert json.loads(out["content"][0]["text"])["status"] == "completed", out
    assert ("links", "wf", "*", RUN) in mantle.calls
    assert mcp.calls[0][2] == {"what": "note"}


def test_a_caller_crystal_cannot_read_runs_its_steps_on_its_own_token(monkeypatch):
    asked = _origin_knows_no_core_node(monkeypatch)
    mantle, mcp = Mantle(_docs(), PLATFORM), Mcp()
    out = asyncio.run(_dispatcher(mantle, mcp).dispatch(
        "wf", "invoke", {"context": {"run": {"type": "workflow", "steps": STEPS}}}, token="agk-key",
        caller=ct.Caller(raw="agk-key")))
    assert json.loads(out["content"][0]["text"])["status"] == "completed" and not asked
    assert [c[3] for c in mcp.calls] == ["agk-key", "agk-key"]
