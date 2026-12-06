"""Operation dispatcher — the gateway's core.

`dispatch(artifact_id, op_name, body, token)`:
  1. fetch the artifact from Mantle (forwarding the caller's token),
  2. resolve `content_type → operations[op_name]` from the type registry,
  3. route by `dispatch.kind`:
       - artifact_crud → Mantle's CRUD/search API (Mantle enforces keyed access),
       - mcp_tool      → the owning persona's MCP tool (resolved via topology),
       - native        → a Mantle direct primitive (container ops); not yet exposed
                         by Mantle, so dispatch responds 501.

The gateway never bypasses Mantle's access control — it acts on behalf of the
caller by forwarding their bearer token. Op-level `requires_grant` is enforced
before dispatch against Mantle's audited `check_access` chokepoint (GET
/grants/my-access); the bytes are always guarded by Mantle regardless.
"""
from __future__ import annotations

import asyncio
import contextvars as _contextvars
import json
import logging
import re
from typing import Any, Optional, Tuple

import httpx
from fastapi import HTTPException

from crystal import drop, grant_invite, kept, link_fields, members, recents, saved_view, search, titles, views
from crystal.personas import RELAY
from crystal.workflow_runner import LINKS as _LINKS

logger = logging.getLogger(__name__)

#: One step of a `$.` path: a key, or `[n]` into a list.
_PART = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


class _Link(tuple):
    """An argument an operator declares as `@relationship.<name>[?]`: (name, optional). Its own
    type, so a caller's parameter that happens to read `@relationship.x` stays the caller's data."""
    def __new__(cls, name: str, optional: bool):
        return super().__new__(cls, (name, optional))


#: What reaches a persona for this request (`caller_token.Caller.for_persona_hop`), per task, so
#: concurrent requests on the one dispatcher never see each other's.
_PERSONA_TOKEN: "_contextvars.ContextVar" = _contextvars.ContextVar("crystal_persona_token",
                                                                    default=None)
#: Who this request runs as (`caller_token.Caller`), per task: a workflow exchanges it for each step.
_CALLER: "_contextvars.ContextVar" = _contextvars.ContextVar("crystal_caller", default=None)


def _upstream(e: httpx.HTTPStatusError) -> HTTPException:
    """The upstream refusal with its own status and, when it gave one, its own `detail`, so the
    person sees why (a 409 that says what is in the way); otherwise the status and the path."""
    code = e.response.status_code
    detail: Any = None
    try:
        body = e.response.json()
        detail = body.get("detail") if isinstance(body, dict) else None
    except ValueError:
        pass
    if detail in (None, ""):
        detail = f"upstream {code} from {e.request.url.path}"
    return HTTPException(status_code=code, detail=detail)


def _refusal(exc: Exception) -> str:
    """Why a write to Mantle failed, in words: its status and `detail` when it answered."""
    if isinstance(exc, httpx.HTTPStatusError):
        up = _upstream(exc)
        return f"{up.status_code}: {up.detail}"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


class Dispatcher:
    def __init__(self, mantle, types, topology, mcp=None, identity=None,
                 describe_dedup_ttl: float = 15.0) -> None:
        self.mantle = mantle
        self.types = types
        self.topology = topology
        # A persona tool the platform offers as an operator needs that operator's grant, however
        # it is reached: an operator card of anyone's naming it is not a way around it.
        from crystal.operator_gate import OperatorGate
        self.operator_gate = OperatorGate(mantle)
        self.mcp = mcp  # McpCaller (mcp_tool dispatch); injected for testability
        self.identity = identity  # CrystalIdentity — mints delegations for event-driven describers
        self.servers = None  # PersonaGateway, set by the app: reaches servers that are not personas
        self._described: dict = {}  # artifact_id -> ts; dedups inline vs event + breaks loops
        self._describe_dedup_ttl = describe_dedup_ttl

    async def dispatch(self, artifact_id: str, op_name: str, body: dict,
                       *, token: Optional[str] = None, persona_token=None, caller=None) -> Any:
        """Dispatch, mapping upstream (Mantle/persona) HTTP errors to clean statuses
        instead of leaking a 500. `token` reaches Mantle; `persona_token(slug)`, when given, is
        what reaches a persona (`caller_token.Caller.for_persona_hop`); `caller`, when given, is
        who the request runs as, which a workflow exchanges for each step."""
        _PERSONA_TOKEN.set(persona_token)
        _CALLER.set(caller)
        try:
            return await self._run(artifact_id, op_name, body, token)
        except httpx.HTTPStatusError as e:
            raise _upstream(e) from e

    async def create(self, content_type: str, body: dict,
                     *, token: Optional[str] = None, persona_token=None) -> Any:
        """Create a new artifact of `content_type`. Unlike `dispatch`, there is no
        existing artifact to fetch — the content_type alone selects the `create`
        operation. Maps upstream HTTP errors to clean statuses."""
        _PERSONA_TOKEN.set(persona_token)
        try:
            result = await self._run_create(content_type, body, token)
        except httpx.HTTPStatusError as e:
            raise _upstream(e) from e
        # A new artifact is the canonical thing to describe.
        self._fire_describer(content_type, self._artifact_id_of(result), token)
        return result

    async def _run_create(self, content_type: str, body: dict, token: Optional[str]) -> Any:
        payload = dict(body or {})
        payload.setdefault("content_type", content_type)
        op = self.types.resolve_operation(content_type, "create")
        # No declared `create` op → default to a plain child insert. Mantle
        # enforces access; the body must carry a container_id.
        kind = op.kind if op else "artifact_crud"
        if kind == "native" and op.target == "recents.mine":
            return await recents.mine(self.mantle, self.types, content_type, token)
        if kind == "native" and op.target == "saved_view.save":
            return await saved_view.save(self.mantle, self.types, content_type, body, token)
        if kind == "native" and op.target == "grant_invite.create":
            return await grant_invite.create(self.mantle, self.types, content_type, body, token)
        if kind in ("native", "artifact_crud"):
            await link_fields.check(self.mantle, self.types, content_type, payload, token)
            # A create its writer named nowhere is titled as its type declares (`titles`).
            payload = await titles.name_new(self.mantle, self.types, content_type, payload, token)
            # `native` is top-level container creation, which Mantle's `POST /artifacts` serves (no
            # `container_id`). 2026-10-18: it posted to `/artifacts/containers`, which Mantle no
            # longer serves, so every collection or workspace created through `/create` was a 405.
            return await self.mantle.post("/artifacts", payload, token=token)
        if kind == "mcp_tool":
            return await self._mcp_tool(op, None, payload, token)
        raise HTTPException(status_code=500, detail=f"Unknown dispatch kind '{kind}'")

    async def _run(self, artifact_id: str, op_name: str, body: dict,
                   token: Optional[str]) -> Any:
        artifact = await self.mantle.get_artifact(artifact_id, token=token)
        if artifact is None:
            raise HTTPException(status_code=404, detail="Artifact not found")

        content_type = artifact.get("content_type") or ""
        op = self.types.resolve_operation(content_type, op_name)
        if op is None:
            raise HTTPException(
                status_code=404,
                detail=f"Operation '{op_name}' is not declared for content_type '{content_type}'",
            )

        # Op-level authorization: a declared `requires_grant` is verified with the caller's
        # token against Mantle's audited `check_access` chokepoint before dispatch. This matters
        # most for mcp_tool ops, where the persona downstream may act with its own credentials —
        # without this gate, `requires_grant` would be decorative on exactly the path that needs it.
        # `read` is already proven: the artifact fetch above succeeded under the caller's
        # token, and that fetch is Mantle's read decision. Everything else round-trips.
        needed = (op.requires_grant or "").strip().lower()
        if needed and needed != "read":
            allowed = await self.mantle.my_access(artifact_id, needed, token=token)
            if not allowed:
                raise HTTPException(
                    status_code=403,
                    detail=f"Operation '{op_name}' requires '{needed}' on this artifact")

        # A type may declare that some of its artifacts are kept (`kept`): the ops it names are
        # refused on those, whatever the caller's grant.
        await kept.refuse(self.mantle, self.types, artifact, op_name, token)

        if op.kind == "artifact_crud":
            if (op.target or "").strip().lower() == "update":
                await link_fields.check(self.mantle, self.types, content_type, body, token)
            result = await self._artifact_crud(op, content_type, artifact_id, body, token)
            if (op.target or "").strip().lower() in ("update", "create", "add"):
                self._fire_describer(content_type, artifact_id, token)
            return result
        if op.kind == "mcp_tool":
            return await self._mcp_tool(op, artifact, body, token)
        if op.kind == "workflow":
            return await self._workflow(op, artifact, body, token)
        if op.kind == "native":
            result = await self._native(op, artifact_id, body, token, content_type)
            self._fire_describer(content_type, artifact_id, token)
            return result
        if op.kind == "origin_session":
            # An authority change: carried out in the person's own Origin session, never here.
            # The answer names the Origin path, filled from what the artifact records.
            raise HTTPException(status_code=409, detail={
                "detail": f"'{op_name}' is carried out in your own Origin session",
                **grant_invite.session_op(op, artifact)})
        raise HTTPException(status_code=500, detail=f"Unknown dispatch kind '{op.kind}'")

    # -- describers ----------------------------------------------------------
    #
    # A describer enriches an artifact's context (extract text, summarize,
    # thumbnail, ...) after it changes. It runs "with delegate perms like any
    # other tool": dispatched exactly like an `mcp_tool`, so Mantle/the persona
    # enforce the same access. Two triggers, one dedup:
    #   - inline: a change made through the gateway forwards the caller's token.
    #   - event:  a change seen on Mantle's change-feed (incl. non-gateway writes)
    #     runs as the operator-rooted system-describe principal (CrystalIdentity) —
    #     no user impersonation; reaches only what the system principal is granted.
    # Fired async + best-effort — enrichment never blocks or fails the trigger.

    @staticmethod
    def _artifact_id_of(result) -> Optional[str]:
        return result.get("id") if isinstance(result, dict) else None

    def _describe_recently(self, artifact_id: str) -> bool:
        """True if a describer fired for this artifact within the dedup window.
        Dedups the inline vs event triggers AND breaks the describer-write-back
        loop (the enrichment write is itself a change event)."""
        import time as _t
        now = _t.monotonic()
        # prune occasionally to bound memory
        if len(self._described) > 4096:
            self._described = {k: v for k, v in self._described.items()
                               if now - v < self._describe_dedup_ttl}
        last = self._described.get(artifact_id)
        if last is not None and (now - last) < self._describe_dedup_ttl:
            return True
        self._described[artifact_id] = now
        return False

    def _fire_describer(self, content_type: str, artifact_id: Optional[str],
                        token: Optional[str]) -> None:
        describer = self.types.describer_for(content_type)
        if not describer or not artifact_id or self._describe_recently(artifact_id):
            return
        try:
            asyncio.create_task(
                self._run_describer(describer, content_type, artifact_id, token))
        except RuntimeError:
            # No running event loop (e.g. a sync caller in tests) — skip silently.
            logger.debug("describer not scheduled (no running loop) for %s", artifact_id)

    async def fire_describer_for_resource(self, content_type: str, artifact_id: str) -> None:
        """Event-driven trigger: fire the describer as the operator-rooted system
        principal (not the change's actor — Origin extends no user impersonation).
        Mints a bounded `platform.describe` delegation (sub=system, act=persona) via
        the crystal identity, so the describer runs under the operator's own grants.
        Reaches only artifacts the system principal is granted; safely no-ops (the
        run is best-effort) otherwise."""
        describer = self.types.describer_for(content_type)
        if not describer or not artifact_id or self.identity is None:
            return
        if self._describe_recently(artifact_id):
            return
        slug = (describer.get("target") or "").partition(".")[0]
        rec = self.topology.resolve(slug)
        client_id = rec.client_id if rec else None
        if not client_id:
            logger.warning("describer persona '%s' has no client_id; cannot mint delegation", slug)
            return
        token = await self.identity.mint_describe_delegation(client_id, artifact_id)
        if not token:
            return
        await self._run_describer(describer, content_type, artifact_id, token)

    async def _run_describer(self, describer: dict, content_type: str,
                             artifact_id: str, token: Optional[str]) -> None:
        try:
            if describer.get("kind") != "mcp_tool":
                return  # only mcp_tool describers are supported today
            slug, _, tool = (describer.get("target") or "").partition(".")
            if not slug or not tool:
                logger.warning("describer target '%s' is not 'persona.tool'", describer.get("target"))
                return
            rec = self.topology.resolve(slug)
            if rec is None or self.mcp is None:
                logger.warning("describer persona '%s' unavailable", slug)
                return
            await self.mcp.call_tool(
                rec.endpoint, tool,
                {"artifact_id": artifact_id, "content_type": content_type},
                token=token)
            logger.info("describer %s ran for artifact %s", describer.get("target"), artifact_id)
        except Exception as exc:  # best-effort: never propagate
            logger.warning("describer for %s failed: %s", artifact_id, exc)

    # -- handlers ------------------------------------------------------------

    async def _artifact_crud(self, op, content_type, artifact_id, body, token):
        verb = (op.target or "").strip().lower()
        if verb == "update":
            # A blanked title is kept as the type declares (`titles.save`).
            return await titles.save(self.mantle, self.types, content_type, artifact_id, body, token)
        if verb == "read":
            return await self.mantle.get_artifact(
                artifact_id, token=token, hydrate=bool((body or {}).get("hydrate")))
        if verb == "delete":
            return await self.mantle.delete(f"/artifacts/{artifact_id}", token=token)
        if verb == "trash":
            return await self.mantle.post(f"/artifacts/{artifact_id}/trash", {}, token=token)
        if verb == "search":
            return await self.mantle.search(body or {}, token=token)
        if verb in ("create", "add"):
            return await self.mantle.post("/artifacts", body or {}, token=token)
        raise HTTPException(
            status_code=400,
            detail=f"artifact_crud target '{op.target}' — supported: create, add, read, update, delete, trash, search")

    @staticmethod
    def _ref_namespace(artifact, body):
        """The object a `$.`-rooted ref resolves against: the artifact, plus the request `body`.

        `context` is parsed when Mantle hands it back as a JSON STRING rather than an object —
        both shapes are in flight, and `$.context.tool_name` must work either way.
        """
        ns = dict(artifact or {})
        ctx = ns.get("context")
        if isinstance(ctx, str):
            try:
                ns["context"] = json.loads(ctx)
            except (ValueError, TypeError):
                pass                       # leave it a string; a path into it will fail loudly
        ns["body"] = body or {}
        return ns

    @classmethod
    def _resolve_ref(cls, value, ns, *, what):
        """A literal, or a `$.a.b` path walked against `ns`.

        Only `$.`-rooted dotted paths are a path; every other string is a literal, which is what
        makes `"server_ref": "lumen"` and `"server_ref": "$.root_id"` both legal in the same field.
        An unresolvable path is a 500 naming the path — NOT a silent None, which would dispatch
        to the wrong tool or send an empty argument and look like a working call.
        """
        if not isinstance(value, str) or not value.startswith("$."):
            return value
        cur = ns
        for key, index in _PART.findall(value[2:]):
            part = key or "[%s]" % index
            if key and isinstance(cur, dict) and key in cur:
                cur = cur[key]
            elif not key and isinstance(cur, list) and int(index) < len(cur):
                cur = cur[int(index)]
            else:
                raise HTTPException(
                    status_code=500,
                    detail=f"{what}: path '{value}' does not resolve on this artifact "
                           f"(stopped at '{part}'; available: {sorted(cur)[:8] if isinstance(cur, dict) else type(cur).__name__})")
        return cur

    @classmethod
    def _resolve_arguments(cls, op, ns, body):
        """`arguments` is a mapping of name -> literal-or-path, or a single path to a whole dict.

        Absent, the caller's body is forwarded unchanged — the behaviour before this contract
        existed, and what every `target`-style op still relies on.
        """
        spec = op.arguments
        if spec is None:
            return body or {}
        if isinstance(spec, str):
            resolved = cls._resolve_ref(spec, ns, what="mcp_tool arguments")
            if not isinstance(resolved, dict):
                raise HTTPException(
                    status_code=500,
                    detail=f"mcp_tool arguments: '{spec}' resolved to {type(resolved).__name__}, want an object")
            # A map the artifact declares (an operator's `context.operator.arguments`) is itself a
            # mapping, resolved like an inline one. A map from the request is the caller's data,
            # forwarded as it is.
            if spec.startswith(("$.context.", "$.content")):
                return cls._resolve_mapping(resolved, ns)
            return resolved
        if isinstance(spec, dict):
            return cls._resolve_mapping(spec, ns)
        raise HTTPException(
            status_code=500,
            detail=f"mcp_tool arguments must be an object or a path, got {type(spec).__name__}")

    @classmethod
    def _resolve_mapping(cls, spec, ns):
        """name -> literal, `$.path`, `$.path?` (left out when absent) or `@relationship.<name>[?]`,
        which stays a marker here and is resolved from the artifact's links (`_resolve_links`)."""
        out = {}
        for k, v in spec.items():
            # `$.path?` is optional: left out when the path is absent, so a request field the
            # caller may omit (a workspace hint, extra parameters) does not have to be sent.
            if isinstance(v, str) and v.startswith("$.") and v.endswith("?"):
                try:
                    out[k] = cls._resolve_ref(v[:-1], ns, what=f"mcp_tool argument '{k}'")
                except HTTPException:
                    pass
                continue
            if isinstance(v, str) and v.startswith(_LINKS):
                name = v.split(".", 1)[1]
                out[k] = _Link(name.rstrip("?"), name.endswith("?"))
                continue
            out[k] = cls._resolve_ref(v, ns, what=f"mcp_tool argument '{k}'")
        return out

    async def _resolve_links(self, args, artifact, token):
        """Each `@relationship.<name>` argument becomes the id of the artifact this one links by
        that name — read with the caller's token, so a link the caller may not read is not there.
        `@relationship.<name>?` is left out when there is no such link; without the `?` that is a
        422 naming the link. Two links of one name are a 422 too: which one is meant is not said."""
        source = (artifact or {}).get("root_id") or (artifact or {}).get("id")

        async def named(name):
            return [i.get("root_id") or i.get("id")
                    for i in (await self.mantle.links(source, name, token=token) if source else [])
                    if i.get("relationship") == name]

        return await self._place_links(args, named)

    @staticmethod
    async def _place_links(args, named):
        """Each `_Link` argument becomes the one id `named(name)` gives for it. `?` leaves it out
        when there is none; without it, none or two of one name is a 422 naming the link."""
        wanted = {k: v for k, v in args.items() if isinstance(v, _Link)}
        if not wanted:
            return args
        out = dict(args)
        for k, (name, optional) in wanted.items():
            found = await named(name)
            if len(found) > 1:
                raise HTTPException(status_code=422,
                                    detail=f"argument '{k}': {len(found)} links named '{name}'; one is meant")
            if not found:
                if optional:
                    out.pop(k)
                    continue
                raise HTTPException(status_code=422,
                                    detail=f"argument '{k}': no link named '{name}' that you may read")
            out[k] = found[0]
        return out

    async def _mcp_tool(self, op, artifact, body, token):
        # Two declared forms. `server_ref`/`tool_ref` is what every shipped descriptor uses and
        # is tried FIRST: `target` now defaults to the operation name, so a `target`-first order
        # would shadow the referential form on every one of them.
        if op.server_ref is not None and op.tool_ref is not None:
            ns = self._ref_namespace(artifact, body)
            slug = self._resolve_ref(op.server_ref, ns, what="mcp_tool server_ref")
            tool = self._resolve_ref(op.tool_ref, ns, what="mcp_tool tool_ref")
            args = await self._resolve_links(self._resolve_arguments(op, ns, body), artifact, token)
        else:
            slug, _, tool = (op.target or "").partition(".")
            args = body or {}
        if not slug or not tool or not isinstance(slug, str) or not isinstance(tool, str):
            raise HTTPException(
                status_code=500,
                detail=f"Bad mcp_tool dispatch (server={slug!r}, tool={tool!r}) — "
                       f"declare `target` as 'persona.tool', or `server_ref` + `tool_ref`")
        return await self._call_persona(slug, tool, args, token)

    @staticmethod
    async def _hop(slug: str, token):
        """The delegation narrowed to persona `slug` for this request: the per-hop exchange at
        Origin when one is set, else `token`. A refused hop reaches nothing."""
        reach = _PERSONA_TOKEN.get()
        if reach is None:
            return token
        ptoken = await reach(slug)
        if not ptoken:
            raise HTTPException(status_code=403, detail=f"Origin made no hop to {slug} for "
                                f"this caller; nothing was sent to it")
        return ptoken

    async def _workflow(self, op, artifact, body, token, nested: bool = False):
        """A workflow's steps, run here (John, 2026-11-10, BUG-048; `workflow_runner`): each the
        operator's own invoke, one hop to the persona that serves it. Anything that is not a
        workflow of operator steps goes where the type declares (`mcp_tool`: Lumen runs a single
        step, and a workflow made before steps were operators).

        Whichever artifact holds a step holds that step's grants (FR-007). For a caller that
        exchanges at Origin, the workflow is the holder of its inline steps: the caller's
        delegation is exchanged once for the workflow's own token, and every inline step runs on
        it, reaching what the workflow holds grants on. A step that is its own artifact (a
        workflow nested as a step) is exchanged for under the workflow's token and runs its own
        steps on its own token. `nested` runs a nested step without recording a run of its own.

        The run's record is written as each step ends, and renewed by a heartbeat while a step
        runs, so its lease (`workflow_runner.LEASE`) holds while the run lives. `body.resume`
        names a run of this workflow that stopped part way: that run's record is reopened, its
        completed steps are not run again, and the run goes on at its first unfinished step
        (`workflow_runner.resumable`). A run whose lease has not lapsed is still running and is
        refused (409). The reopening is written only if the record is still at the version read
        (`If-Match`), so of two resumes of one run exactly one goes on; the other is refused (409)."""
        from crystal import workflow_runner as W

        run = W.workflow_of(artifact, body)
        if run is None:
            return await self._mcp_tool(op, artifact, body, token)
        wid = str(artifact.get("root_id") or artifact.get("id") or "")
        held: list = []

        def exchanges() -> bool:
            caller = _CALLER.get()
            return caller is not None and caller.invokes_children

        async def holder() -> list:
            """The workflow's own caller and token, exchanged at Origin once per run."""
            if not held:
                caller = _CALLER.get()
                own = caller if (caller.claims or {}).get("artifact") == wid \
                    else await caller.for_child(wid, wid)
                own_token = await own.for_mantle() if own is not None else None
                if not own_token:
                    raise HTTPException(status_code=403, detail="Origin made no token for this "
                                        "workflow: the person holds no invoke on it")
                held.extend([own, own_token, {}])
            return held

        links: dict = {}
        if W.uses_links(run):
            # The links are listed on the run's token and, for a run that exchanges, on the
            # workflow's own token too: each listing shows only what its token may read, so a
            # link either may read is found. A link it may not read is named as missing. A
            # listing refused to one token (401, 403, 404) is that token reading none; any other
            # failure is the run's answer, with its status: not a link gone missing.
            tokens = [token]
            if exchanges():
                own_token = (await holder())[1]
                if own_token != token:
                    tokens.append(own_token)
            for links_token in tokens:
                try:
                    found = await self.mantle.links(wid, "*", token=links_token)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (401, 403, 404):
                        # This token may list nothing here; another may.
                        continue
                    raise HTTPException(status_code=exc.response.status_code,
                                        detail=f"listing this workflow's links failed: {exc.response.status_code}") from None
                except httpx.HTTPError as exc:
                    raise HTTPException(status_code=502,
                                        detail=f"listing this workflow's links failed: {type(exc).__name__}") from None
                for m in found:
                    rel, mid = m.get("relationship"), m.get("root_id") or m.get("id")
                    if rel and mid and mid not in links.setdefault(rel, []):
                        links[rel].append(mid)

        async def named(name):
            return list(links.get(name) or [])

        async def resolve(spec: dict, scope: dict) -> dict:
            return await self._place_links(self._resolve_mapping(spec, scope), named)

        params = (body or {}).get("params") or {}
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError:
                params = {}
        listed: dict = {}
        workspace_id = (body or {}).get("workspace_id") or artifact.get("collection_id")

        async def invoke(operator_id: str, args: dict):
            if not exchanges():
                return await self._invoke_operator(operator_id, args, token, listed, workspace_id)
            own, own_token, own_listed = await holder()
            return await self._as_step(own, own_token, own_listed, wid, operator_id, args,
                                       workspace_id, run_token=token)

        if nested:
            return await W.run_steps(run, params if isinstance(params, dict) else {}, resolve, invoke)
        ctx = W.context_of(artifact)
        given = (body or {}).get("context")
        known = {**(given if isinstance(given, dict) else {}), **ctx}
        resume = str((body or {}).get("resume") or "")
        done = None
        if resume:
            prior, tag = await self.mantle.get_artifact_tagged(resume, token=token)
            record = W.context_of(prior) if prior else {}
            if not prior or str(record.get("workflow_id") or "") != wid:
                raise HTTPException(status_code=404, detail="there is no run of this workflow to resume")
            if W.leased(record):
                raise HTTPException(status_code=409, detail="this run is still running; it can resume "
                                    "once it has been quiet for %d seconds" % W.LEASE.total_seconds())
            done = W.resumable(record, run)
            if done is None:
                raise HTTPException(status_code=409, detail="this run cannot resume: it completed, or the "
                                    "workflow's steps changed since it ran; run the workflow again")
            record, run_id, open_error = W.resumed_run(record, done), resume, ""
            try:
                await self.mantle.patch(f"/artifacts/{run_id}", {"context": json.dumps(
                    W.with_lease(record), ensure_ascii=False)}, token=token, if_match=tag)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 412:
                    raise HTTPException(status_code=409, detail="this run was resumed by another "
                                        "request, which is running it") from None
                raise
        else:
            record = W.new_run(wid, str(known.get("title") or artifact.get("name") or ""), run)
            run_id, open_error = await self._open_run(wid, artifact, known, W.with_lease(record),
                                                      workspace_id, token)
        kept = {"record": record}

        async def on_step(result: dict) -> None:
            kept["record"] = W.step_done(kept["record"], result)
            if run_id:
                await self._save_run(run_id, wid, kept["record"], token)

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(W.HEARTBEAT_SECONDS)
                await self._save_run(run_id, wid, kept["record"], token)

        beat = asyncio.create_task(heartbeat()) if run_id else None
        try:
            answer = await W.run_steps(run, params if isinstance(params, dict) else {}, resolve, invoke,
                                       done=done, on_step=on_step)
        finally:
            if beat is not None:
                beat.cancel()
        refused = (await self._close_run(run_id, wid, W.closed_run(kept["record"], answer), token)
                   if run_id else open_error)
        return W.with_run_id(answer, run_id, refused)

    async def _save_run(self, run_id: str, wid: str, record: dict, token) -> None:
        """Write the run's record as it stands, so a run that stops part way resumes from it. A
        refused write is logged: the run goes on, and its close writes the record again."""
        from crystal import workflow_runner as W

        try:
            await self.mantle.patch(f"/artifacts/{run_id}",
                                    {"context": json.dumps(W.with_lease(record), ensure_ascii=False)},
                                    token=token)
        except Exception as exc:  # noqa: BLE001 - the run goes on; the close writes it again
            logger.warning("could not save run %s of %s: %s", run_id, wid, _refusal(exc))

    async def _close_run(self, run_id: str, wid: str, closed: dict, token) -> str:
        """Write the run's closing record. When Mantle refuses it, the run is written failed with
        Mantle's reason, so it never stays running with no error. "" when the close was written,
        else that reason, for the answer to name."""
        try:
            await self.mantle.patch(f"/artifacts/{run_id}",
                                    {"context": json.dumps(closed, ensure_ascii=False)}, token=token)
            return ""
        except Exception as exc:  # noqa: BLE001 - the run ran: it is closed failed below
            why = "Mantle refused the run's closing write: " + _refusal(exc)
        logger.warning("could not close run %s of %s: %s", run_id, wid, why)
        # The smallest record that says so: no outputs, which may be what was refused.
        failed = {k: v for k, v in closed.items() if k != "output"}
        failed.update(status="failed", error=why[:1000],
                      steps=[{k: v for k, v in s.items() if k != "output"} for s in closed.get("steps") or []])
        try:
            await self.mantle.patch(f"/artifacts/{run_id}",
                                    {"context": json.dumps(failed, ensure_ascii=False)}, token=token)
        except Exception as exc:  # noqa: BLE001 - nothing more can be written: the answer says so
            logger.warning("could not mark run %s of %s failed: %s", run_id, wid, _refusal(exc))
        return why

    async def _runs_of(self, wid: str, artifact: dict, ctx: dict, token) -> str:
        """The workflow's Runs collection: `context.runs_to`, else the collection it links as
        `runs`, else one made now and linked so, with `runs_to` written into the workflow's
        context when the caller reads it. "" when none can be had."""
        from crystal import workflow_runner as W

        if ctx.get("runs_to"):
            return str(ctx["runs_to"])
        try:
            for m in await self.mantle.links(wid, "runs", token=token) or []:
                if m.get("relationship") == "runs":
                    return str(m.get("root_id") or m.get("id"))
        except Exception:  # noqa: BLE001 - no link read: make one
            pass
        try:
            made = await self.mantle.post("/artifacts", {
                "content_type": W.COLLECTION_TYPE,
                "name": f"Runs — {ctx.get('title') or artifact.get('name') or 'workflow'}"}, token=token)
            runs_to = str((made or {}).get("id") or "")
        except Exception:  # noqa: BLE001 - a key that makes nothing top-level
            return ""
        if not runs_to:
            return ""
        try:
            await self.mantle.post("/artifacts", {"container_id": wid, "source_artifact_id": runs_to,
                                                  "relationship": "runs"}, token=token)
        except Exception:  # noqa: BLE001
            logger.warning("could not link Runs %s to %s", runs_to, wid, exc_info=True)
        own = W.context_of(artifact)
        if W.run_block(own):
            try:
                await self.mantle.patch(f"/artifacts/{wid}", {"context": json.dumps(
                    {**own, "runs_to": runs_to}, ensure_ascii=False)}, token=token)
            except Exception:  # noqa: BLE001 - the `runs` link still finds it
                pass
        return runs_to

    async def _open_run(self, wid: str, artifact: dict, ctx: dict, record: dict, workspace_id,
                        token) -> Tuple[str, str]:
        """The run's artifact id, in the workflow's Runs collection (the workspace when it has
        none) and edged to the workflow as `workflow`, with "" for no error; or "" with why Mantle
        wrote no run, for the answer to name. The run still runs either way."""
        from crystal import workflow_runner as W

        into = await self._runs_of(wid, artifact, ctx, token) or str(workspace_id or "")
        try:
            made = await self.mantle.post("/artifacts", {
                **({"container_id": into} if into else {}), "content_type": W.RUN_TYPE,
                "name": record["title"], "context": json.dumps(record, ensure_ascii=False)}, token=token)
            run_id = str((made or {}).get("id") or "")
        except Exception as exc:  # noqa: BLE001 - the run runs; its answer names the refusal
            why = "Mantle refused to record the run: " + _refusal(exc)
            logger.warning("could not record a run of %s: %s", wid, why)
            return "", why
        if not run_id:
            return "", "Mantle recorded the run under no id"
        if run_id:
            try:
                await self.mantle.post("/artifacts", {"container_id": run_id, "source_artifact_id": wid,
                                                      "relationship": "workflow"}, token=token)
            except Exception:  # noqa: BLE001
                logger.warning("could not edge run %s to %s", run_id, wid, exc_info=True)
        return run_id, ""

    async def _as_step(self, holder, holder_token: str, listed: dict, wid: str, operator_id: str,
                       args: dict, workspace_id, run_token=None):
        """One step under its holder (FR-007). An inline step runs on the workflow's own token,
        which reaches what the workflow holds grants on; its Mantle reads are on that token. Its
        persona hop is the run's own: a persona takes only a delegation whose actor is itself, and
        a hop from a workflow's token names the workflow as its actor. The step's operator is read on that token, or, where the workflow holds
        Invoke on it and no Read, on the run's token; Invoke is always asked on the workflow's.
        A step that is itself a workflow holds its own grants: the workflow's token is exchanged
        at Origin for the step's, and the step runs its own steps on it. A step the workflow holds
        no Invoke on is refused."""
        from crystal import workflow_runner as W

        artifact = await self.mantle.get_artifact(operator_id, token=holder_token)
        if artifact is None and run_token and run_token != holder_token:
            artifact = await self.mantle.get_artifact(operator_id, token=run_token)
        if artifact is not None and W.workflow_of(artifact, None) is not None:
            step = await holder.for_child(wid, operator_id)
            step_token = await step.for_mantle() if step is not None else None
            if not step_token:
                raise HTTPException(status_code=403, detail="Origin made no token for this step: "
                                    "the workflow holds no invoke grant on it")
            op = self.types.resolve_operation(artifact.get("content_type") or "", "invoke")
            mark = _CALLER.set(step)
            try:
                return await self._workflow(op, artifact, {"params": args, **(
                    {"workspace_id": workspace_id} if workspace_id else {})}, step_token, nested=True)
            finally:
                _CALLER.reset(mark)
        mark = _CALLER.set(holder)
        try:
            return await self._invoke_operator(operator_id, args, holder_token, listed, workspace_id,
                                               artifact=artifact, read=True)
        finally:
            _CALLER.reset(mark)

    async def _invoke_operator(self, operator_id: str, args: dict, token, listed: dict,
                               workspace_id=None, artifact=None, read: bool = False):
        """One workflow step: the operator's invoke, with the step's arguments. Its persona and tool
        are what the operator says, read on the caller's delegation (a timer's job grant opens it),
        or, for an operator the platform provides, what the platform lists; an operator neither
        shows is refused in words, never guessed."""
        from crystal import workflow_runner as W

        if not read:
            artifact = await self.mantle.get_artifact(operator_id, token=token)
        if artifact is None:
            raise HTTPException(status_code=404, detail="the step's operator is not one you may read")
        if not await self.mantle.my_access(operator_id, "invoke", token=token):
            raise HTTPException(status_code=403, detail="you may not invoke the step's operator")
        spec = W.context_of(artifact).get("operator") or {}
        if spec.get("server") and spec.get("tool"):
            op = self.types.resolve_operation(artifact.get("content_type") or "", "invoke")
            if op is not None and op.kind == "mcp_tool":
                return await self._mcp_tool(op, artifact, {"params": args,
                                                           **({"workspace_id": workspace_id} if workspace_id else {})}, token)
        if not listed:
            listed.update({i.get("id"): i for i in await self.mantle.platform_operators(token=token)
                           if i.get("id")})
        item = listed.get(operator_id) or listed.get(artifact.get("root_id"))
        if not item or not item.get("server") or not item.get("tool"):
            raise HTTPException(status_code=403, detail="this step's operator cannot be read here, so "
                                "it cannot be run on this request")
        return await self._call_persona(str(item["server"]), str(item["tool"]), args, token)

    async def _call_persona(self, slug: str, tool: str, args: dict, token):
        """A persona's tool: the operator gate, then one hop. The one way every route (an
        operator's `mcp_tool`, a workflow step) reaches a persona, so the gate and the hop apply
        on each."""
        rec = self.topology.resolve(slug)
        if rec is None and self.servers is not None:
            # Not a persona: a server a person added, by its artifact id (`personas.PersonaGateway`),
            # reached through Iris on the hop narrowed to Iris.
            return await self.servers.call_tool(slug, tool, args, await self._hop(RELAY, token))
        if rec is None:
            raise HTTPException(status_code=502, detail=f"Persona '{slug}' is not registered")
        if self.mcp is None:
            raise HTTPException(status_code=500, detail="MCP caller not configured")
        await self.operator_gate.check(slug, tool, token)
        # A persona takes only the delegation narrowed to it: for a person's work that is a
        # per-hop exchange at Origin. A refused hop reaches nothing.
        return await self.mcp.call_tool(rec.endpoint, tool, args, token=await self._hop(slug, token))

    async def _native(self, op, artifact_id, body, token, content_type=""):
        # `view.run`: the container's members under the rules its members' types declare.
        # Other native ops are Mantle direct primitives Mantle does not expose; they answer 501.
        if op.target == "view.run":
            return await views.run(self.mantle, self.types, artifact_id, body, token)
        # `recents.*`: the person's recents, kept as links in the order they were opened.
        if op.target == "recents.list":
            return await recents.run(self.mantle, self.types, content_type, artifact_id, {}, token)
        if op.target == "recents.visit":
            return await recents.run(self.mantle, self.types, content_type, artifact_id, body, token)
        # `drop.receive`: the dropped artifacts its type accepts, given to the op it declares.
        if op.target == "drop.receive":
            async def run_op(name: str, payload: dict):
                return await self._run(artifact_id, name, payload, token)
            return await drop.receive(self.mantle, self.types, content_type, artifact_id, body,
                                      token, run_op)
        # `members.add`: each of `artifacts` added to this container.
        if op.target == "members.add":
            return await drop.add_members(self.mantle, artifact_id, body, token)
        # `members.mark`: the grants the caller listed, each marked as the types declare.
        if op.target == "members.mark":
            return members.run(self.types, content_type, body)
        # `saved_view.run`: the viewed container's view under the view's saved choices.
        if op.target == "saved_view.run":
            return await saved_view.run(self.mantle, self.types, content_type, artifact_id, body, token)
        # `search.run`: what the caller may read, ordered by the Search's rank keys.
        if op.target == "search.run":
            artifact = await self.mantle.get_artifact(artifact_id, token=token)
            return await search.run(self.mantle, artifact, body, token)
        # `grant_invite.offered`: the invites made for the caller, for their Inbox.
        if op.target == "grant_invite.offered":
            return await grant_invite.offered(self.mantle, grant_invite.CONTENT_TYPE, token)
        raise HTTPException(
            status_code=501,
            detail=f"native op '{op.target}' pending — Mantle direct primitive not yet exposed",
        )
