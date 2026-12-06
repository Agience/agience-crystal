"""A workflow's steps, run by the gateway (John, 2026-11-10, BUG-048).

A workflow is a Transform whose run block lists steps, each an operator invoked with arguments: its
own values, `$.previous` / `$.steps.<name>` for what an earlier step returned, and `@link.<name>`
for an artifact the workflow keeps as a typed link. Lumen ran them, handing each step to the gateway;
but a request reaches Lumen through the gateway as a hop's result, which Origin never exchanges
again (review 12: depth 1), so no step served by another persona could run, on a timer's firing or
on "Run now". The gateway runs them instead: each step is the operator's own `invoke`, dispatched
here on the caller's own delegation, and so reaches the operator's persona by the one hop the
gateway already makes.

The steps are sealed under their owner's key, which neither the gateway nor a hop's result opens.
They come with the request as the caller's own reading of the workflow (`body.context`): the
person's editor sends what it holds, and a timer's firing sends what Lumen read on the timer's job
grant. They are used only when the workflow as Mantle shows the caller carries none, and every step
still runs on the caller's own grants, operator by operator.

The step semantics are Lumen's (`agience_chorus.lumen.runs`): resolution of `$.` paths and
`@link.` names, a step's output, and what counts as a failed step.

A run's record is written as each step ends (`step_done`): the step's status, when it started and
ended, its output as shown, and its value when that is small enough to keep (`VALUE_CHARS`). A run
that stopped part way (its process ended, or a step failed) resumes from that record: the steps
already completed with a kept value are not run again, their values stand for `$.previous` and
`$.steps.<name>`, and the run goes on at its first unfinished step (`resumable`).

A running record holds a lease (`lease_until`), renewed by each write of the record and by a
heartbeat while a step runs. A run whose lease has not lapsed is still running somewhere and is
not resumed; one whose process ended is resumable once its lease lapses (`LEASE`).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

#: The two spellings of a link argument: `@link.<name>` (workflow steps) and `@relationship.<name>`
#: (operators). One resolver reads both (`Dispatcher._resolve_mapping`).
LINKS = ("@link.", "@relationship.")
RUN_TYPE = "application/vnd.agience.run+json"
COLLECTION_TYPE = "application/vnd.agience.collection+json"
#: The most of a step's output the run artifact carries; later steps get the whole.
OUTPUT_CHARS = 4000
#: The largest step value (as JSON) the run artifact keeps for a resume; a step whose value is
#: larger runs again when its run resumes.
VALUE_CHARS = 64000
#: How long a running record's lease lasts from its last write. A run whose process ended is
#: resumable once this has passed.
LEASE = timedelta(seconds=120)
#: How often a running run renews its lease while a step runs.
HEARTBEAT_SECONDS = LEASE.total_seconds() / 4


class StepFailed(Exception):
    """A step that could not run, or ran and answered an error."""


def context_of(artifact: dict) -> dict:
    raw = (artifact or {}).get("context") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return raw if isinstance(raw, dict) else {}


def run_block(ctx: dict) -> dict:
    """A card's run block, where the transform runner looks for it."""
    ctx = ctx or {}
    run = ctx.get("run") or (ctx.get("transform") or {}).get("run") or (ctx.get("order") or {}).get("run")
    return run if isinstance(run, dict) else {}


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def workflow_of(artifact: dict, body: Optional[dict]) -> Optional[dict]:
    """The workflow's run block when it is one this runner takes, else None, and Lumen runs it as
    before: a single step, no steps at all, a step that is not an operator (a Transform, or one from
    before steps were operators), a step with a `condition`, a `retry` block, or a run against a
    state artifact. Only what this runner does exactly as Lumen did is taken."""
    run = run_block(context_of(artifact))
    given = (body or {}).get("context")
    if not run and isinstance(given, dict):
        run = run_block(given)
    if run.get("type") != "workflow" or run.get("retry"):
        return None
    params = (body or {}).get("params")
    if isinstance(params, dict) and params.get("state_artifact_id"):
        return None
    steps = run.get("steps") or []
    if not isinstance(steps, list) or not steps:
        return None
    for s in steps:
        if (not isinstance(s, dict) or not _ID.match(str(s.get("operator_id") or ""))
                or s.get("condition") or s.get("transform_id")):
            return None
    return run


def uses_links(run: dict) -> bool:
    """Whether any step names a link (`@link.`), so the links are read only when needed."""
    return any(isinstance(v, str) and v.startswith(LINKS)
               for s in run.get("steps") or [] for v in (s.get("arguments") or {}).values())


def output_of(result: Any) -> Any:
    for _ in range(3):
        if not (isinstance(result, dict) and isinstance(result.get("content"), list)):
            break
        blocks = result["content"]
        text = blocks[0].get("text", "") if blocks and isinstance(blocks[0], dict) else ""
        try:
            result = json.loads(text)
        except (TypeError, ValueError):
            return text
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return result
    return result


def step_failure(result: Any) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    blocks = result.get("content") or []
    text = blocks[0].get("text", "") if blocks and isinstance(blocks[0], dict) else ""
    if result.get("isError"):
        return text[:300] or "the tool reported an error"
    if text.lstrip().startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return None
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])[:300]
        if isinstance(payload, dict) and isinstance(payload.get("content"), list):
            return step_failure(payload)
    return None


async def run_steps(run: dict, params: Dict[str, Any],
                    resolve: Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[Dict[str, Any]]],
                    invoke: Callable[[str, Dict[str, Any]], Awaitable[Any]],
                    done: Optional[Dict[int, Any]] = None,
                    on_step: Optional[Callable[[dict], Awaitable[None]]] = None) -> dict:
    """Run `run`'s steps in order, each by `invoke(operator_id, arguments)`, its arguments made by
    `resolve(arguments, scope)`: the one resolver operators use (`Dispatcher._resolve_mapping` and
    its links), so a missing `$.path` fails the step naming it unless it ends in `?`. `$.previous`
    is the last step's output, and for the first step the run's own input (`params`). Returns the MCP-shaped
    result a tool answers: the steps' results and the last output, or `isError` with the step that
    failed and why. Stops at the first failure.

    `done` maps the index of each step an earlier pass of this run completed to its value: those
    steps are not run again, and their values stand as their outputs. `on_step(result)` is awaited
    as each step ends, completed or failed, with its index, name, status, times and output."""
    outputs: Dict[str, Any] = {}
    previous: Dict[str, Any] = {}
    results: List[dict] = []
    done = done or {}

    def answer(payload: dict, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": error}

    for i, step in enumerate(run.get("steps") or []):
        name = step.get("name") or f"step_{i}"
        if i in done:
            outputs[name] = previous["v"] = done[i]
            results.append({"step": i, "name": name, "status": "completed", "output": done[i],
                            "resumed": True})
            continue
        # `previous` is the last step's output; the first step's is the run's own input, so a
        # nested workflow's first step reads what the step that runs it handed in.
        scope = {**(params or {}), "steps": dict(outputs),
                 "previous": previous["v"] if "v" in previous else dict(params or {})}
        started = now()
        try:
            args = await resolve(step.get("arguments") or {}, scope)
            result = await invoke(str(step["operator_id"]), args)
            failure = step_failure(result)
            if failure:
                raise StepFailed(failure)
        except Exception as exc:  # noqa: BLE001 — a step's failure is the run's answer, in words
            detail = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
            entry = {"step": i, "name": name, "status": "error", "error": str(detail)[:300],
                     "started_at": started, "finished_at": now()}
            results.append(entry)
            if on_step is not None:
                await on_step(entry)
            return answer({"error": f"Step {i} ({name}) failed: {str(detail)[:300]}", "step": i,
                           "name": name, "results": results}, error=True)
        value = output_of(result)
        outputs[name] = value
        previous["v"] = value
        entry = {"step": i, "name": name, "status": "completed", "output": value,
                 "started_at": started, "finished_at": now()}
        results.append(entry)
        if on_step is not None:
            await on_step(entry)
    return answer({"status": "completed", "results": results, "output": previous.get("v")})


def _kept(value: Any) -> bool:
    try:
        return len(json.dumps(value, ensure_ascii=False)) <= VALUE_CHARS
    except (TypeError, ValueError):
        return False


def step_done(record: dict, result: dict) -> dict:
    """`record` with one step's end written into it (`run_steps`' `on_step`), the run still open."""
    steps = []
    for s in record.get("steps") or []:
        s = dict(s)
        if s.get("index") == result.get("step"):
            s["status"] = "failed" if result.get("status") == "error" else "completed"
            for k in ("started_at", "finished_at"):
                if result.get(k):
                    s[k] = result[k]
            if "output" in result:
                s["output"] = shown(result["output"])
                if _kept(result["output"]):
                    s["value"] = result["output"]
                else:
                    s.pop("value", None)
            if result.get("error"):
                s["error"] = str(result["error"])[:1000]
        steps.append(s)
    return {**record, "steps": steps}


def with_lease(record: dict, at: Optional[datetime] = None) -> dict:
    """`record` as a write of it carries it: a running record with its lease renewed to `LEASE`
    from now; any other record unchanged, with no lease."""
    if record.get("status") != "running":
        return {k: v for k, v in record.items() if k != "lease_until"}
    return {**record, "lease_until": ((at or datetime.now(timezone.utc)) + LEASE).isoformat()}


def leased(record: dict, at: Optional[datetime] = None) -> bool:
    """Whether `record` is a run still running somewhere: it says running and its lease has not
    lapsed. A running record with no readable lease is taken as leased."""
    if record.get("status") != "running":
        return False
    try:
        until = datetime.fromisoformat(str(record["lease_until"]))
    except (KeyError, ValueError):
        return True
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > (at or datetime.now(timezone.utc))


def resumable(record: dict, run: dict) -> Optional[Dict[int, Any]]:
    """The completed steps a stopped run of `run` resumes past, as `run_steps`' `done`: each
    completed step with a kept value, in order, up to the first that is not. None when `record`
    is not a stopped run of these steps: it completed, its steps differ, or it is still running
    somewhere (`leased`)."""
    steps = record.get("steps") or []
    want = [s.get("operator_id") for s in run.get("steps") or []]
    if [s.get("operator_id") for s in steps] != want or record.get("status") == "completed" \
            or leased(record):
        return None
    done: Dict[int, Any] = {}
    for s in steps:
        if s.get("status") != "completed" or "value" not in s:
            break
        done[int(s["index"])] = s["value"]
    return done


def resumed_run(record: dict, done: Dict[int, Any], at: Optional[str] = None) -> dict:
    """`record` reopened to resume: running again, each step past `done` pending."""
    steps = []
    for s in record.get("steps") or []:
        s = dict(s)
        if s.get("index") not in done:
            s = {k: s[k] for k in ("index", "name", "operator_id") if k in s}
            s["status"] = "pending"
        steps.append(s)
    out = {k: v for k, v in record.items() if k not in ("error", "output", "finished_at")}
    out.update(status="running", steps=steps, resumed_at=at or now(),
               resumes=int(record.get("resumes") or 0) + 1)
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def shown(value: Any) -> str:
    """An output as the run artifact carries it."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=1)
    return text if len(text) <= OUTPUT_CHARS else text[:OUTPUT_CHARS] + " …"


def new_run(workflow_id: str, title: str, run: dict, at: Optional[str] = None) -> dict:
    """A run's artifact as it opens: the workflow it runs, when, and each step pending."""
    at = at or now()
    return {
        "title": f"{title or 'Workflow'} — run {at[:16].replace('T', ' ')} UTC",
        "content_type": RUN_TYPE,
        "workflow_id": workflow_id,
        "status": "running",
        "started_at": at,
        "steps": [{"index": i, "name": s.get("name") or f"step_{i}",
                   "operator_id": s.get("operator_id"), "status": "pending"}
                  for i, s in enumerate(run.get("steps") or [])],
    }


def _payload(answer: dict) -> Any:
    try:
        return json.loads(answer["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def closed_run(record: dict, answer: dict, at: Optional[str] = None) -> dict:
    """`record` once `run_steps` answered: each step's status and output or error, the run's
    status, its output, and when it finished."""
    payload = _payload(answer)
    payload = payload if isinstance(payload, dict) else {}
    failed = bool(answer.get("isError"))
    done = {r.get("step"): r for r in payload.get("results") or [] if isinstance(r, dict)}
    steps = []
    for s in record.get("steps") or []:
        s = dict(s)
        r = done.get(s.get("index"))
        if r is not None:
            s["status"] = "failed" if r.get("status") == "error" else r.get("status") or "completed"
            if "output" in r:
                s["output"] = shown(r["output"])
            if r.get("error"):
                s["error"] = str(r["error"])[:1000]
        elif failed and s.get("index") == payload.get("step"):
            s["status"] = "failed"
            s["error"] = str(payload.get("error") or "")[:1000]
        elif failed:
            s["status"] = "not run"
        steps.append(s)
    out = {**{k: v for k, v in record.items() if k != "lease_until"}, "steps": steps,
           "status": "failed" if failed else "completed", "finished_at": at or now()}
    if failed:
        out["error"] = str(payload.get("error") or "the run failed")[:1000]
    elif "output" in payload:
        out["output"] = shown(payload["output"])
    return out


def with_run_id(answer: dict, run_id: str, record_error: str = "") -> dict:
    """`answer` naming the run artifact that records it, when there is one, and `record_error`
    when Mantle refused to write the run, at its open or its close."""
    payload = _payload(answer)
    if not isinstance(payload, dict):
        return answer
    if run_id:
        payload["run_id"] = run_id
    if record_error:
        payload["record_error"] = record_error
    return {**answer, "content": [{"type": "text", "text": json.dumps(payload)}]}
