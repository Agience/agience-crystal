"""The gateway runs a workflow's steps.

A step served by another persona never ran: Lumen handed each step to the gateway, but a request
reaches Lumen through the gateway as a hop's result, which Origin never exchanges again. The gateway
runs them itself, each step the operator's own invoke, one hop to its persona on the caller's own
delegation.
"""
import asyncio
import json

import httpx

from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TRANSFORM = "application/vnd.agience.transform+json"
OPERATOR = "application/vnd.agience.operator+json"


class Mantle:
    def __init__(self, docs, platform=(), may_invoke=True, links=()):
        self.docs, self.platform, self.may, self._links = docs, list(platform), may_invoke, list(links)
        self.calls = []

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        self.calls.append(("get", aid, token))
        return self.docs.get(aid)

    async def get_artifact_tagged(self, aid, *, token=None):
        return await self.get_artifact(aid, token=token), None

    async def my_access(self, rid, action, *, token=None):
        self.calls.append(("my_access", rid, action, token))
        return self.may

    async def platform_operators(self, *, token=None):
        return self.platform

    async def links(self, aid, name, *, token=None):
        return self._links


class Mcp:
    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    async def call_tool(self, endpoint, tool, args, *, token=None):
        self.calls.append((endpoint, tool, args, token))
        return self.answers.get(tool) or {"content": [{"type": "text", "text": json.dumps({"from": tool, "args": args})}]}


def _registry():
    reg = TypeRegistry()
    reg.register({"content_type": TRANSFORM, "operations": {"invoke": {"requires_grant": "invoke", "dispatch": {
        "kind": "workflow", "server_ref": "lumen", "tool_ref": "execute_transform",
        "arguments": {"transform_id": "$.root_id", "params": "$.body.params?", "context": "$.body.context?"}}}}},
        server="lumen")
    reg.register({"content_type": OPERATOR, "operations": {"invoke": {"requires_grant": "invoke", "dispatch": {
        "kind": "mcp_tool", "server_ref": "$.context.operator.server", "tool_ref": "$.context.operator.tool",
        "arguments": "$.context.operator.arguments"}}}}, server="lumen")
    return reg


def _topology():
    topo = Topology()
    for slug in ("lumen", "sage", "iris"):
        topo.register(slug, f"http://{slug}/mcp")
    return topo


def _dispatcher(mantle, mcp):
    d = Dispatcher(mantle, _registry(), _topology(), mcp=mcp)

    async def no_gate(slug, tool, token):
        return None
    d.operator_gate.check = no_gate
    return d


def _hops():
    made = []

    async def hop(slug):
        made.append(slug)
        return f"hop-{slug}"
    return made, hop


STEPS = [{"name": "List", "key": "s1", "operator_id": "op-list", "arguments": {"limit": 3}},
         {"name": "Tell", "key": "s2", "operator_id": "op-tell", "arguments": {"what": "$.previous"}}]
PLATFORM = [{"id": "op-list", "server": "sage", "tool": "browse_collections"},
            {"id": "op-tell", "server": "iris", "tool": "send_note"}]


def test_run_now_runs_each_step_on_its_own_persona_by_one_hop():
    """Sealed steps come with the request; each platform operator runs on its persona."""
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
            "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"}}
    mcp, (made, hop) = Mcp(), _hops()
    d = _dispatcher(Mantle(docs, PLATFORM), mcp)
    body = {"context": {"run": {"type": "workflow", "steps": STEPS}}}
    out = asyncio.run(d.dispatch("wf", "invoke", body, token="app", persona_token=hop))
    assert made == ["sage", "iris"], "one hop to each step's persona, none to Lumen"
    assert [(c[0], c[1], c[3]) for c in mcp.calls] == [
        ("http://sage/mcp", "browse_collections", "hop-sage"), ("http://iris/mcp", "send_note", "hop-iris")]
    assert mcp.calls[1][2] == {"what": {"from": "browse_collections", "args": {"limit": 3}}}, "$.previous"
    result = json.loads(out["content"][0]["text"])
    assert out["isError"] is False and result["status"] == "completed" and len(result["results"]) == 2


def test_a_timer_reads_its_operators_on_its_grant():
    """Readable steps and operators (a timer's job grant opens them) run as the operator says."""
    op = {"server": "sage", "tool": "browse_collections", "arguments": {"limit": "$.body.params.limit?"}}
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM,
                   "context": json.dumps({"run": {"type": "workflow", "steps": STEPS[:1]}})},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": json.dumps({"operator": op})}}
    mcp, (made, hop) = Mcp(), _hops()
    asyncio.run(_dispatcher(Mantle(docs), mcp).dispatch("wf", "invoke", {}, token="run-key", persona_token=hop))
    assert made == ["sage"] and mcp.calls[0][1:3] == ("browse_collections", {"limit": 3})


def test_a_failed_step_stops_the_run_and_says_which():
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
            "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"}}
    mcp = Mcp({"browse_collections": {"content": [{"type": "text", "text": "no"}], "isError": True}})
    _, hop = _hops()
    out = asyncio.run(_dispatcher(Mantle(docs, PLATFORM), mcp).dispatch(
        "wf", "invoke", {"context": {"run": {"type": "workflow", "steps": STEPS}}}, token="app", persona_token=hop))
    assert out["isError"] is True and "Step 0 (List) failed: no" in out["content"][0]["text"]
    assert len(mcp.calls) == 1


def test_an_operator_neither_readable_nor_listed_is_refused_in_words():
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-mine": {"id": "op-mine", "content_type": OPERATOR, "context": "{}"}}
    steps = [{"name": "Mine", "operator_id": "op-mine", "arguments": {}}]
    mcp, (_, hop) = Mcp(), _hops()
    out = asyncio.run(_dispatcher(Mantle(docs), mcp).dispatch(
        "wf", "invoke", {"context": {"run": {"type": "workflow", "steps": steps}}}, token="app", persona_token=hop))
    assert out["isError"] is True and "cannot be read here" in out["content"][0]["text"] and not mcp.calls


def test_a_saved_workflow_runs_a_platform_operator_it_may_invoke_but_not_read():
    """The web app's save grants the workflow Invoke on each step's operator, not Read. Invoke
    runs it: the platform's listing names the persona tool, and nothing more is read."""
    steps = [{"name": "List my collections", "operator_id": "op-list", "arguments": {"limit": 3}}]
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM,
                   "context": json.dumps({"run": {"type": "workflow", "steps": steps}})}}
    mantle, mcp, (made, hop) = Mantle(docs, PLATFORM), Mcp(), _hops()
    out = asyncio.run(_dispatcher(mantle, mcp).dispatch("wf", "invoke", {}, token="run-key", persona_token=hop))
    assert out["isError"] is False, out["content"][0]["text"]
    assert made == ["sage"] and mcp.calls[0][1:3] == ("browse_collections", {"limit": 3})
    assert ("my_access", "op-list", "invoke", "run-key") in mantle.calls


def test_a_listed_operator_s_inputs_become_its_tool_s_arguments_by_its_listed_mapping():
    """A run that may invoke a platform operator but not read it maps the step's inputs as the
    operator's own context does, by the mapping the platform lists: "Use a server tool" takes
    `server` and its tool takes `server_artifact_id`; an optional input left out stays out."""
    listed = [{"id": "op-use", "server": "iris", "tool": "use_server_tool",
               "arguments": {"server_artifact_id": "$.body.params.server", "tool": "$.body.params.tool",
                             "arguments": "$.body.params.arguments?"}}]
    mantle, mcp = Mantle({}, listed), Mcp()
    step = {"server": "srv-1", "tool": "echo", "arguments": {"text": "pilot"}}
    asyncio.run(_dispatcher(mantle, mcp)._invoke_operator("op-use", step, "run-key", {}))
    assert mcp.calls[0][1:3] == ("use_server_tool", {"server_artifact_id": "srv-1", "tool": "echo",
                                                     "arguments": {"text": "pilot"}})
    asyncio.run(_dispatcher(mantle, mcp)._invoke_operator("op-use", {"server": "srv-1", "tool": "echo"},
                                                          "run-key", {}))
    assert mcp.calls[1][2] == {"server_artifact_id": "srv-1", "tool": "echo"}


def test_an_operator_the_run_may_not_invoke_is_refused_before_it_is_read():
    import pytest
    from fastapi import HTTPException

    docs = {"op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"}}
    mantle, mcp = Mantle(docs, PLATFORM, may_invoke=False), Mcp()
    with pytest.raises(HTTPException) as refused:
        asyncio.run(_dispatcher(mantle, mcp)._invoke_operator("op-list", {}, "run-key", {}))
    assert refused.value.status_code == 403 and "may not invoke" in refused.value.detail
    assert not [c for c in mantle.calls if c[0] == "get"] and not mcp.calls


def test_a_step_needs_the_operator_s_invoke_grant():
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"}}
    mantle, mcp = Mantle(docs, PLATFORM), Mcp()
    mantle.may = True
    d = _dispatcher(mantle, mcp)

    async def only_the_workflow(rid, action, *, token=None):
        return rid == "wf"
    mantle.my_access = only_the_workflow
    _, hop = _hops()
    out = asyncio.run(d.dispatch("wf", "invoke", {"context": {"run": {"type": "workflow", "steps": STEPS[:1]}}},
                                 token="app", persona_token=hop))
    assert out["isError"] is True and "may not invoke" in out["content"][0]["text"] and not mcp.calls


def test_a_single_step_goes_to_lumen_as_before():
    docs = {"t": {"id": "t", "root_id": "t", "content_type": TRANSFORM,
                  "context": json.dumps({"run": {"type": "mcp-tool", "server": "sage", "tool": "x"}})}}
    mcp, (made, hop) = Mcp(), _hops()
    asyncio.run(_dispatcher(Mantle(docs), mcp).dispatch("t", "invoke", {}, token="app", persona_token=hop))
    assert made == ["lumen"] and mcp.calls[0][1] == "execute_transform"


import pytest  # noqa: E402


@pytest.mark.parametrize("run,params", [
    ({"type": "workflow", "steps": []}, {}),                                              # no steps
    ({"type": "workflow", "steps": [{**STEPS[0], "condition": {"field": "x"}}]}, {}),      # a condition
    ({"type": "workflow", "steps": STEPS[:1], "retry": {"on_field": "x"}}, {}),            # retry
    ({"type": "workflow", "steps": [{"name": "T", "transform_id": "t-2"}]}, {}),           # a Transform step
    ({"type": "workflow", "steps": STEPS[:1]}, {"state_artifact_id": "st-1"}),              # a state artifact
    ({"type": "workflow", "steps": [{"name": "Bad", "operator_id": "x/children"}]}, {}),   # not an id
])
def test_what_this_runner_does_not_do_exactly_as_lumen_did_goes_to_lumen(run, params):
    """The new kind is additive: only what it does exactly as Lumen did is taken; the rest runs in
    Lumen as before."""
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": json.dumps({"run": run})}}
    mcp, (made, hop) = Mcp(), _hops()
    asyncio.run(_dispatcher(Mantle(docs, PLATFORM), mcp).dispatch(
        "wf", "invoke", {"params": params}, token="app", persona_token=hop))
    assert made == ["lumen"] and [c[1] for c in mcp.calls] == ["execute_transform"]


def test_an_operator_is_given_the_workspace_the_run_is_in():
    op = {"server": "sage", "tool": "browse_collections", "arguments": {"ws": "$.body.workspace_id"}}
    docs = {"wf": {"id": "wf", "root_id": "wf", "collection_id": "ws-1", "content_type": TRANSFORM,
                   "context": json.dumps({"run": {"type": "workflow", "steps": STEPS[:1]}})},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": json.dumps({"operator": op})}}
    mcp, (_, hop) = Mcp(), _hops()
    asyncio.run(_dispatcher(Mantle(docs), mcp).dispatch("wf", "invoke", {}, token="k", persona_token=hop))
    assert mcp.calls[0][2] == {"ws": "ws-1"}


# ---------------------------------------------------------------------------
# Each run is an artifact in the workflow's Runs collection, edged to the workflow
# ---------------------------------------------------------------------------
def _ctx(value):
    """A written context, sent as an object or as its JSON string."""
    return value if isinstance(value, dict) else json.loads(value)


class Writing(Mantle):
    """A Mantle that keeps what Crystal writes: each create and link in `made`, in order, and
    each update in `patched`."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.made, self.patched = [], []

    async def create(self, body, *, token=None):
        self.made.append((body, token))
        return {"id": f"new-{len(self.made)}"}

    async def link(self, aid, relationship, target, *, token=None):
        self.made.append(({"from": aid, "relationship": relationship, "to": target}, token))
        return {"id": target, "relationship": relationship}

    async def update(self, aid, body, *, token=None, if_match=None):
        self.patched.append((aid, body, token))
        return {}

    def closes(self):
        """The run's closing writes: each one that is not a step's save (status running)."""
        return [w for w in self.patched if w[0] != "wf"
                and _ctx(w[1]["context"]).get("status") != "running"]

    def saves(self):
        return [_ctx(w[1]["context"]) for w in self.patched if w[0] != "wf"
                and _ctx(w[1]["context"]).get("status") == "running"]


def _workflow_docs(context):
    return {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": json.dumps(context)},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
            "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"}}


def _run(mantle, mcp=None, token="app"):
    _, hop = _hops()
    return asyncio.run(_dispatcher(mantle, mcp or Mcp()).dispatch("wf", "invoke", {}, token=token,
                                                                  persona_token=hop))


def test_a_run_writes_one_run_artifact_in_its_runs_collection_edged_to_the_workflow():
    m = Writing(_workflow_docs({"title": "Daily", "runs_to": "runs-1",
                                "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    out = _run(m)
    (run, t1), (edge, t2) = m.made
    assert run["container_id"] == "runs-1" and run["content_type"] == "application/vnd.agience.run+json"
    assert _ctx(run["context"])["status"] == "running" and t1 == "app"
    assert edge == {"from": "new-1", "relationship": "workflow", "to": "wf"}
    (path, body, _), = m.closes()
    closed = _ctx(body["context"])
    assert [[x["status"] for x in r["steps"]] for r in m.saves()] == [
        ["completed", "pending"], ["completed", "completed"]], "each step is saved as it ends"
    assert path == "new-1" and closed["status"] == "completed" and closed["workflow_id"] == "wf"
    assert [s["status"] for s in closed["steps"]] == ["completed", "completed"]
    assert "send_note" in closed["output"] and closed["finished_at"]
    assert json.loads(out["content"][0]["text"])["run_id"] == "new-1"


def test_a_failed_run_is_recorded_failed_with_the_step_that_failed():
    m = Writing(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    mcp = Mcp({"browse_collections": {"content": [{"type": "text", "text": "no"}], "isError": True}})
    out = _run(m, mcp)
    closed = _ctx(m.closes()[0][1]["context"])
    assert out["isError"] is True and closed["status"] == "failed" and "Step 0 (List) failed" in closed["error"]
    assert [s["status"] for s in closed["steps"]] == ["failed", "not run"]


def test_a_workflow_without_runs_gets_a_runs_collection_linked_and_named_in_its_context():
    m = Writing(_workflow_docs({"title": "Daily", "run": {"type": "workflow", "steps": STEPS[:1]}}), PLATFORM)
    _run(m)
    runs, link, run, edge = (b for b, _ in m.made)
    assert runs == {"content_type": "application/vnd.agience.collection+json", "name": "Runs — Daily"}
    assert link == {"from": "wf", "relationship": "runs", "to": "new-1"}
    assert run["container_id"] == "new-1" and edge["to"] == "wf"
    assert _ctx(m.patched[0][1]["context"])["runs_to"] == "new-1"


def test_a_linked_runs_collection_is_found_by_its_link():
    m = Writing(_workflow_docs({"run": {"type": "workflow", "steps": STEPS[:1]}}), PLATFORM,
                links=[{"id": "runs-9", "relationship": "runs"}])
    _run(m)
    assert m.made[0][0]["container_id"] == "runs-9" and len(m.made) == 2


class RefusingClose(Writing):
    """A Mantle that refuses the first closing write of a run, or every one."""

    def __init__(self, *a, every=False, **k):
        super().__init__(*a, **k)
        self.every = every

    async def update(self, aid, body, *, token=None, if_match=None):
        self.patched.append((aid, body, token))
        if _ctx(body["context"]).get("status") == "running":
            return {}
        if self.every or len(self.closes()) == 1:
            req = httpx.Request("PUT", f"http://mantle/core/nodes/{aid}")
            res = httpx.Response(422, json={"detail": "context too large"}, request=req)
            raise httpx.HTTPStatusError("refused", request=req, response=res)
        return {}


def test_a_refused_closing_write_marks_the_run_failed_with_mantle_s_reason():
    m = RefusingClose(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}),
                      PLATFORM)
    out = _run(m)
    (_, first, _), (path, second, _) = m.closes()
    assert _ctx(first["context"])["status"] == "completed"
    failed = _ctx(second["context"])
    assert path == "new-1" and failed["status"] == "failed" and failed["finished_at"]
    assert failed["error"] == "Mantle refused the run's closing write: 422: context too large"
    assert "output" not in failed and all("output" not in s for s in failed["steps"])
    payload = json.loads(out["content"][0]["text"])
    assert payload["run_id"] == "new-1" and payload["record_error"] == failed["error"]


def test_when_mantle_refuses_every_close_the_answer_names_the_refusal():
    m = RefusingClose(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}),
                      PLATFORM, every=True)
    payload = json.loads(_run(m)["content"][0]["text"])
    assert len(m.closes()) == 2
    assert payload["record_error"] == "Mantle refused the run's closing write: 422: context too large"


def test_a_closed_run_names_no_record_error():
    m = Writing(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    assert "record_error" not in json.loads(_run(m)["content"][0]["text"])


def test_a_run_still_runs_when_nothing_can_be_recorded():
    class Refusing(Mantle):
        async def create(self, body, *, token=None):
            raise RuntimeError("403")
    out = _run(Refusing(_workflow_docs({"run": {"type": "workflow", "steps": STEPS}}), PLATFORM))
    payload = json.loads(out["content"][0]["text"])
    assert out["isError"] is False and payload["status"] == "completed" and "run_id" not in payload
    # Nothing to resume from, and the caller is told why.
    assert payload["record_error"] == "Mantle refused to record the run: RuntimeError: 403"


# ---------------------------------------------------------------------------
# A run that stopped part way resumes at its first unfinished step
# ---------------------------------------------------------------------------
STEPS3 = STEPS + [{"name": "Again", "operator_id": "op-list", "arguments": {"after": "$.steps.Tell"}}]


class Stored(Writing):
    """A Mantle that keeps each run artifact's latest context, so a run can be read back, and its
    version: a read answers its version, and a write naming another is refused 412, as the
    core's `If-Match` does. A context reads back as a JSON string, as the client answers it."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.version = {}

    async def create(self, body, *, token=None):
        made = await super().create(body, token=token)
        if body.get("content_type") == "application/vnd.agience.run+json":
            self.docs[made["id"]] = {"id": made["id"], "content_type": body["content_type"],
                                     "context": json.dumps(_ctx(body["context"]))}
            self.version[made["id"]] = 1
        return made

    async def get_artifact_tagged(self, aid, *, token=None):
        doc = await self.get_artifact(aid, token=token)
        return doc, ("v%d" % self.version[aid]) if aid in self.version else None

    async def update(self, aid, body, *, token=None, if_match=None):
        if if_match and if_match != "v%d" % self.version.get(aid, 0):
            request = httpx.Request("PUT", f"http://mantle/core/nodes/{aid}")
            raise httpx.HTTPStatusError("412", request=request,
                                        response=httpx.Response(412, request=request))
        await super().update(aid, body, token=token)
        if aid in self.docs and aid != "wf":
            self.docs[aid] = {**self.docs[aid], "context": json.dumps(_ctx(body["context"]))}
            self.version[aid] = self.version.get(aid, 0) + 1
        return {}


def _lapse(m, run_id):
    """The run's lease as it stands once its process has been gone longer than `LEASE`."""
    record = json.loads(m.docs[run_id]["context"])
    record["lease_until"] = "2000-01-01T00:00:00+00:00"
    m.docs[run_id] = {**m.docs[run_id], "context": json.dumps(record)}


class Killed(BaseException):
    """The process ending mid-step: no step's failure, and nothing after it runs."""


class DiesAt(Mcp):
    """Answers as Mcp does, and the process dies at the call to `tool` while `armed`."""

    def __init__(self, tool):
        super().__init__()
        self.tool, self.armed = tool, True

    async def call_tool(self, endpoint, tool, args, *, token=None):
        if self.armed and tool == self.tool and len(self.calls) == 1:
            raise Killed()
        return await super().call_tool(endpoint, tool, args, token=token)


def test_a_killed_run_resumes_from_its_saved_state_without_rerunning_its_completed_steps():
    """Harness dismantle G3: a run whose process ended mid-run keeps each finished step in its
    record, and a resume runs only what is left, reading the kept values for `$.previous`."""
    m = Stored(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS3}}), PLATFORM)
    mcp = DiesAt("send_note")
    _, hop = _hops()
    d = _dispatcher(m, mcp)
    try:
        asyncio.run(d.dispatch("wf", "invoke", {}, token="app", persona_token=hop))
        raise AssertionError("the run should have died at its second step")
    except Killed:
        pass
    saved = json.loads(m.docs["new-1"]["context"])
    assert saved["status"] == "running"
    assert [s["status"] for s in saved["steps"]] == ["completed", "pending", "pending"]
    assert saved["steps"][0]["started_at"] and saved["steps"][0]["finished_at"]
    assert [c[1] for c in mcp.calls] == ["browse_collections"]

    mcp.armed = False
    _lapse(m, "new-1")
    out = asyncio.run(d.dispatch("wf", "invoke", {"resume": "new-1"}, token="app", persona_token=hop))
    assert [c[1] for c in mcp.calls] == ["browse_collections", "send_note", "browse_collections"], \
        "the completed first step is not run again"
    assert mcp.calls[1][2] == {"what": {"from": "browse_collections", "args": {"limit": 3}}}, \
        "$.previous is the kept value of the step that ran before the stop"
    closed = json.loads(m.docs["new-1"]["context"])
    assert closed["status"] == "completed" and closed["resumes"] == 1
    assert [s["status"] for s in closed["steps"]] == ["completed"] * 3
    assert len([b for b, _ in m.made if b.get("content_type") == "application/vnd.agience.run+json"]) == 1, \
        "a resume writes the same run, not a new one"
    payload = json.loads(out["content"][0]["text"])
    assert payload["run_id"] == "new-1" and payload["results"][0]["resumed"] is True


def test_a_failed_run_resumes_at_the_step_that_failed():
    m = Stored(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    failing = Mcp({"send_note": {"content": [{"type": "text", "text": "down"}], "isError": True}})
    _, hop = _hops()
    asyncio.run(_dispatcher(m, failing).dispatch("wf", "invoke", {}, token="app", persona_token=hop))
    assert json.loads(m.docs["new-1"]["context"])["status"] == "failed"
    ok = Mcp()
    out = asyncio.run(_dispatcher(m, ok).dispatch("wf", "invoke", {"resume": "new-1"}, token="app",
                                                  persona_token=hop))
    assert [c[1] for c in ok.calls] == ["send_note"] and out["isError"] is False
    closed = json.loads(m.docs["new-1"]["context"])
    assert closed["status"] == "completed" and "error" not in closed


def test_a_completed_run_or_one_whose_steps_changed_is_not_resumed():
    import pytest
    from fastapi import HTTPException

    m = Stored(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    _, hop = _hops()
    d = _dispatcher(m, Mcp())
    asyncio.run(d.dispatch("wf", "invoke", {}, token="app", persona_token=hop))
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.dispatch("wf", "invoke", {"resume": "new-1"}, token="app", persona_token=hop))
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.dispatch("wf", "invoke", {"resume": "nope"}, token="app", persona_token=hop))
    assert e.value.status_code == 404
    from crystal import workflow_runner as W
    record = json.loads(m.docs["new-1"]["context"])
    assert W.resumable({**record, "status": "failed"}, {"steps": STEPS3}) is None, "steps changed"


def test_a_value_too_large_to_keep_runs_its_step_again_on_resume():
    from crystal import workflow_runner as W
    record = W.new_run("wf", "t", {"steps": STEPS})
    record = W.step_done(record, {"step": 0, "name": "List", "status": "completed",
                                  "output": "x" * (W.VALUE_CHARS + 10)})
    assert "value" not in record["steps"][0]
    assert W.resumable({**record, "status": "failed"}, {"steps": STEPS}) == {}


# ---------------------------------------------------------------------------
# A run still going is never resumed a second time
# ---------------------------------------------------------------------------
def _killed_at_second_step():
    m = Stored(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS3}}), PLATFORM)
    mcp = DiesAt("send_note")
    _, hop = _hops()
    d = _dispatcher(m, mcp)
    try:
        asyncio.run(d.dispatch("wf", "invoke", {}, token="app", persona_token=hop))
    except Killed:
        pass
    mcp.armed = False
    return m, mcp, d, hop


def test_a_run_whose_lease_has_not_lapsed_is_not_resumed():
    import pytest
    from fastapi import HTTPException

    m, mcp, d, hop = _killed_at_second_step()
    record = json.loads(m.docs["new-1"]["context"])
    assert record["status"] == "running" and record["lease_until"], "each save renews the lease"
    with pytest.raises(HTTPException) as e:
        asyncio.run(d.dispatch("wf", "invoke", {"resume": "new-1"}, token="app", persona_token=hop))
    assert e.value.status_code == 409 and "still running" in e.value.detail
    assert [c[1] for c in mcp.calls] == ["browse_collections"], "nothing ran again"


class Interleaved(Stored):
    """Every read and write lets another request run first, as two processes' requests to Mantle
    interleave."""

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        await asyncio.sleep(0)
        return await super().get_artifact(aid, token=token, hydrate=hydrate)

    async def update(self, aid, body, *, token=None, if_match=None):
        await asyncio.sleep(0)
        return await super().update(aid, body, token=token, if_match=if_match)


def test_two_resumes_at_once_run_the_unfinished_step_once():
    from fastapi import HTTPException

    m, mcp, d, hop = _killed_at_second_step()
    m.__class__ = Interleaved
    _lapse(m, "new-1")

    async def both():
        return await asyncio.gather(
            *[d.dispatch("wf", "invoke", {"resume": "new-1"}, token="app", persona_token=hop)
              for _ in range(2)], return_exceptions=True)

    got = asyncio.run(both())
    refused = [g for g in got if isinstance(g, HTTPException)]
    ran = [g for g in got if isinstance(g, dict)]
    assert len(ran) == 1 and len(refused) == 1, got
    assert refused[0].status_code == 409
    assert [c[1] for c in mcp.calls] == ["browse_collections", "send_note", "browse_collections"], \
        "the unfinished steps ran once"
    assert json.loads(m.docs["new-1"]["context"])["status"] == "completed"


def test_a_long_step_renews_the_lease_while_it_runs(monkeypatch):
    from crystal import workflow_runner as W

    monkeypatch.setattr(W, "HEARTBEAT_SECONDS", 0.01)

    class Slow(Mcp):
        async def call_tool(self, endpoint, tool, args, *, token=None):
            await asyncio.sleep(0.1)
            return await super().call_tool(endpoint, tool, args, token=token)

    m = Stored(_workflow_docs({"runs_to": "runs-1", "run": {"type": "workflow", "steps": STEPS}}), PLATFORM)
    _, hop = _hops()
    asyncio.run(_dispatcher(m, Slow()).dispatch("wf", "invoke", {}, token="app", persona_token=hop))
    leases = [s["lease_until"] for s in m.saves()]
    assert len(leases) > len(STEPS), "the lease was renewed while a step ran, not only as one ended"
    assert "lease_until" not in json.loads(m.docs["new-1"]["context"]), "a closed run holds no lease"


# Every route to a persona's tool goes through Dispatcher._call_persona: an operator's own
# mcp_tool invoke and a workflow step both meet the operator gate and take one hop.
def test_the_gate_replaced_once_sees_the_operator_route_and_the_step_route():
    operator = {"server": "sage", "tool": "browse_collections", "arguments": {"limit": 1}}
    docs = {"wf": {"id": "wf", "root_id": "wf", "content_type": TRANSFORM, "context": "{}"},
            "op-list": {"id": "op-list", "content_type": OPERATOR, "context": "{}"},
            "op-tell": {"id": "op-tell", "content_type": OPERATOR, "context": "{}"},
            "op-own": {"id": "op-own", "root_id": "op-own", "content_type": OPERATOR,
                       "context": json.dumps({"operator": operator})}}
    mcp, (made, hop) = Mcp(), _hops()
    d = Dispatcher(Mantle(docs, PLATFORM), _registry(), _topology(), mcp=mcp)
    gated = []

    async def gate(slug, tool, token):
        gated.append((slug, tool))
    d.operator_gate.check = gate

    asyncio.run(d.dispatch("op-own", "invoke", {}, token="app", persona_token=hop))
    asyncio.run(d.dispatch("wf", "invoke", {"context": {"run": {"type": "workflow", "steps": STEPS}}},
                           token="app", persona_token=hop))

    assert gated == [("sage", "browse_collections"), ("sage", "browse_collections"),
                     ("iris", "send_note")]
    assert made == ["sage", "sage", "iris"], "one hop to the persona on every route"
    assert [c[3] for c in mcp.calls] == ["hop-sage", "hop-sage", "hop-iris"]
