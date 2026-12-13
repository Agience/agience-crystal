"""Agience Crystal — condensation, routing: signal to content type. Apache-2.0.

Mantle is a label-blind database `(content_type, context, content)`; this gateway
resolves `content_type → behavior`: it dispatches operations, routes describers,
and owns the persona/type topology. Types and personas are the gateway's own
state — personas self-register their type definitions and endpoint here
(POST /register); Mantle never sees them. The gateway calls Mantle only for
artifact CRUD during dispatch, acting on behalf of the user.
See agience-pharos/dev-legacy/dev-features/chorus-core-gateway.md.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import asyncio

from crystal import config, drop
import httpx

from crystal.dispatcher import Dispatcher, _upstream
from crystal.events import EventDescriberDriver, mantle_ws_url
from crystal.agent_directory import AgentDirectoryDriver
from crystal.identity import CrystalIdentity, load_trust_anchors, verify_service_token
from crystal.mantle import MantleClient
from crystal.mcp_client import McpCaller
from crystal.personas import PersonaGateway
from crystal.topology import Topology
from crystal.type_publish import publish_types
from crystal.type_registry import BUILTIN_SERVER, TypeRegistry


def _bearer(request: Request) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth[:7].lower() == "bearer " else None


def _require_bearer(request: Request) -> str:
    """The caller's bearer token, or 401. Never proceed without a caller identity.

    Without this check, `_bearer()` returning None for a request with no `Authorization` header
    would let `MantleClient._headers` substitute the gateway's own `MANTLE_API_KEY` — a bare
    `curl -X POST .../artifacts/<any-id>/op/read` would execute under the gateway's service
    credential instead of being rejected, promoting the absence of an identity to a privileged one.
    `mantle.py` does not perform that substitution; this check is what turns a missing token into a
    clean 401 from the gateway rather than a confusing downstream error."""
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="Bearer token required")
    return token


def _require_reader(request: Request) -> None:
    """Gate a read of the type registry (`/types/all`, `/resolve/*`) to an authenticated caller.

    The registry holds every persona's type definitions: operation targets, the persona that
    serves each type, and the `ui` blocks. The gateway answers on the public edge (browsers call it
    cross-origin, hence the CORS policy below), and its only browser consumer, Facet's
    `ContentTypesProvider`, runs behind `LoginProtected` and sends the delegation Origin narrows to
    Crystal in the person's session. So a caller presents that delegation, a person's own Origin
    access token (`prism.trust.verify_access_token`, which refuses refresh, email-verification and
    password-reset tokens), or a platform service token; never a third-party client's token.

    No authority manifest follows `_require_platform_service`: KEYS_DIR set means refuse (503),
    KEYS_DIR unset is the dev/standalone mode and stays open."""
    anchors = getattr(request.app.state, "trust_anchors", {}) or {}
    if not anchors:
        if config.KEYS_DIR:
            logger.error("gateway: KEYS_DIR=%s is set but no usable authority manifest was found "
                         "there — refusing a registry read", config.KEYS_DIR)
            raise HTTPException(status_code=503, detail="gateway authority manifest unavailable")
        return
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="authentication required")
    if verify_service_token(token, anchors):
        return
    # A person's own access token, or the delegation the web app reaches Crystal on, narrowed to
    # Crystal in the person's session. Never a third-party client's `mcp_client` token, which is
    # addressed to that client and which Mantle holds (review 24, M2).
    from crystal.caller_token import _narrowed_to, _verify_origin
    claims = _verify_origin(token)
    if claims is not None and _narrowed_to(claims) == "crystal" and not claims.get("hop")             and not claims.get("token_type"):
        return
    try:
        from prism.trust.authority_trust import verify_access_token
        claims = verify_access_token(token, delegation_audiences=())
    except Exception:
        raise HTTPException(status_code=401, detail="invalid access token")
    if (claims.get("principal_type") or "user") != "user":
        raise HTTPException(status_code=401, detail="invalid access token")


def _require_platform_service(request: Request, *, static_key: str = "") -> None:
    """Gate a gateway-internal endpoint (`/register`, `/embed`).

    Mantle and the personas reach the gateway over the private network and present a
    platform service token; these endpoints must never be reachable unauthenticated
    (and must not be exposed on the public edge). When the authority manifest is
    present (any real deployment) this requires a Bearer that is either the configured
    static service key or a service JWT signed by a manifest trust anchor. With no
    manifest (standalone/dev, no trust mesh) the endpoints stay open, with a warning;
    do not expose them publicly in that mode."""
    anchors = getattr(request.app.state, "trust_anchors", {}) or {}
    if not anchors:
        # A misconfigured KEYS_DIR must not silently disable gateway auth. `KEYS_DIR` defaults to
        # `""`, so an unset env var, a typo'd path, and a volume that failed to mount are otherwise
        # indistinguishable from "no manifest wanted". `/register` is the endpoint that repoints a
        # persona at an arbitrary URL, so leaving it open on a broken-but-configured deployment is
        # the same escalation `verify_service_token` guards against, reachable with no token at all.
        # The distinction that matters is configured-but-broken vs genuinely-unconfigured:
        #   • KEYS_DIR set   -> someone intended auth here. A manifest that cannot be read is a
        #                       failure, not an invitation. Fail closed.
        #   • KEYS_DIR unset -> the documented dev/standalone mode. Still open.
        # `prism.Host` applies the same rule for the same reason: an empty resolution from a source
        # that was configured must never read as "no auth wanted".
        if config.KEYS_DIR:
            logger.error(
                "gateway: KEYS_DIR=%s is set but no usable authority manifest was found there — "
                "refusing the request rather than serving /register and /embed unauthenticated",
                config.KEYS_DIR,
            )
            raise HTTPException(status_code=503, detail="gateway authority manifest unavailable")
        logger.warning(
            "gateway: no authority manifest — /register and /embed are UNAUTHENTICATED "
            "(dev/standalone mode). Do not expose these endpoints on a public edge."
        )
        return
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="authentication required")
    if static_key and secrets.compare_digest(token, static_key):
        return
    if not verify_service_token(token, anchors):
        # A service enrolled since this process started: the release that enrolled it added its
        # anchor to the manifest in this keys folder. Read the anchors again
        # rather than refuse it until a restart; a token no anchor on disk verifies is refused.
        fresh = load_trust_anchors(config.KEYS_DIR) or {}
        if fresh == anchors or not verify_service_token(token, fresh):
            raise HTTPException(status_code=401, detail="invalid service token")
        request.app.state.trust_anchors = fresh

logging.basicConfig(level=getattr(logging, config.LOG_LEVEL, logging.INFO))
logger = logging.getLogger("agience.crystal")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.mantle = MantleClient(config.MANTLE_URI, config.MANTLE_API_KEY)
    app.state.types = TypeRegistry()
    # The builtin types: the collection, the workspace, and the base types others name in
    # `inherits`. They ship inside the package (`crystal/types`, which Facet's
    # build reads too); `CRYSTAL_TYPES_DIR` points elsewhere for an install that has none there.
    app.state.types.load_builtin(Path(
        os.getenv("CRYSTAL_TYPES_DIR") or Path(__file__).resolve().parent / "types"))
    app.state.topology = Topology()
    # Crystal service identity (optional) — enables event-driven describers.
    app.state.identity = CrystalIdentity.load(config.KEYS_DIR, config.ORIGIN_URI)
    # Origin's sign-in bounds are polled from the start, so the first signed-in call does not
    # wait on Origin's first answer (`prism.trust.not_before`).
    from prism.trust import not_before
    not_before.shared()
    # Trust anchors for verifying service tokens on gateway-internal endpoints
    # (/register, /embed). Empty {} when no manifest (dev) → those endpoints open.
    app.state.trust_anchors = load_trust_anchors(config.KEYS_DIR)
    if app.state.trust_anchors:
        logger.info("gateway auth: verifying service tokens against %d trust anchor(s)",
                    len(app.state.trust_anchors))
    app.state.dispatcher = Dispatcher(
        app.state.mantle, app.state.types, app.state.topology,
        mcp=McpCaller(), identity=app.state.identity)
    app.state.personas = PersonaGateway(app.state.topology, app.state.dispatcher.mcp)
    app.state.operator_gate = app.state.dispatcher.operator_gate   # one gate, one cache
    app.state.dispatcher.servers = app.state.personas
    logger.info("Gateway up. Mantle = %s | awaiting persona registration", config.MANTLE_URI)
    app.state.type_publishes = {}
    _publish_server_types(app, BUILTIN_SERVER)

    # Event-driven describers: subscribe to Mantle's change-feed as a system
    # consumer so describers also fire on NON-gateway writes. Needs the crystal
    # identity; otherwise only the inline (gateway-mediated) describer runs.
    app.state.event_driver = None
    event_task = None
    if config.EVENTS_ENABLED and app.state.identity is not None:
        app.state.event_driver = EventDescriberDriver(
            mantle_ws_url(config.MANTLE_URI), app.state.identity, app.state.dispatcher)
        event_task = asyncio.create_task(app.state.event_driver.run())
        logger.info("Event-driven describers ON (system consumer on the change-feed)")
    else:
        logger.info("Event-driven describers OFF (no crystal identity / disabled)")

    # The identity provider's agent directory follows each agent artifact made,
    # changed or removed, through Origin.
    app.state.agent_directory = None
    directory_task = None
    if config.EVENTS_ENABLED and app.state.identity is not None:
        app.state.agent_directory = AgentDirectoryDriver(
            mantle_ws_url(config.MANTLE_URI), app.state.identity)
        directory_task = asyncio.create_task(app.state.agent_directory.run())

    yield

    for task in list(app.state.type_publishes.values()):
        task.cancel()
    if app.state.event_driver is not None:
        app.state.event_driver.stop()
    if event_task is not None:
        event_task.cancel()
    if app.state.agent_directory is not None:
        app.state.agent_directory.stop()
    if directory_task is not None:
        directory_task.cancel()
    await app.state.mantle.aclose()


app = FastAPI(title="Agience Crystal (gateway)", lifespan=lifespan)


#: The POST routes whose body this gateway parses. FastAPI reads and parses a route's body before
#: the handler runs, so the handler's own credential check comes after the parse.
_GATED_BODY = re.compile(r"^/(?:register|create|mcp|artifacts/[^/]+/op/[^/]+)/?$")


class _BodyGate:
    """Check the credential, then cap the body, before FastAPI parses `/register`, `/create`, `/mcp`
    or an operation.

    The same checks the handlers make (`_require_platform_service` for `/register`,
    `_require_bearer` for the others), run first, so an unauthenticated caller costs no JSON parse.
    The body is then read up to `config.MAX_BODY_BYTES`: a declared `Content-Length` over it is
    refused before anything is read, and a chunked body is refused as soon as it passes it. What
    was read is replayed to the app, so the handler sees the request unchanged."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") != "POST"
                or not _GATED_BODY.match(scope.get("path", ""))):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        try:
            if scope["path"].rstrip("/") == "/register":
                _require_platform_service(request)
            else:
                _require_bearer(request)
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
            return

        limit = config.MAX_BODY_BYTES
        too_large = JSONResponse(
            {"detail": f"request body exceeds this gateway's limit of {limit} bytes "
                       "(CRYSTAL_MAX_BODY_BYTES)"}, status_code=413)
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await too_large(scope, receive, send)
                    return
            except ValueError:
                await JSONResponse({"detail": "invalid Content-Length"}, status_code=400)(
                    scope, receive, send)
                return

        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return                                  # the client went away
            body = message.get("body", b"")
            size += len(body)
            if size > limit:
                await too_large(scope, receive, send)
                return
            chunks.append(body)
            more = message.get("more_body", False)

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


# Added before CORS, so CORS wraps it and a refusal here still carries the CORS headers a browser
# needs to read it.
app.add_middleware(_BodyGate)
# CORS — facet (browser) and external SDK callers dispatch artifact operations
# through the gateway cross-origin, so it needs the same open-but-Bearer-only
# policy as Mantle. allow_origins=["*"] is safe: every authenticated call carries
# a Bearer token (never a cookie), so a malicious origin gains nothing by forging
# a request from the user's browser — it has no token to send.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Persona self-registration — the gateway's type + topology source.
# ---------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    slug: str                       # persona slug, e.g. "aria"
    endpoint: str                   # reachable MCP endpoint for the persona
    client_id: Optional[str] = None
    types: List[dict] = []          # type definitions this persona owns


def _publish_server_types(app_: FastAPI, server: str) -> None:
    """Send ``server``'s definitions to Mantle in the background (`crystal/type_publish.py`).

    Mantle's indexer reads each type's `offer` from what is published here. A registration
    neither waits for it nor fails on it. One task per server is held, so it is not collected
    mid-flight; a newer publish for the same server replaces one still retrying, so the older
    definitions never land after the newer ones."""
    state = app_.state
    mantle = getattr(state, "mantle", None)
    if mantle is None:
        logger.info("type publish for %s skipped: no Mantle client", server)
        return
    pending = getattr(state, "type_publishes", None)
    if pending is None:
        pending = state.type_publishes = {}
    earlier = pending.pop(server, None)
    if earlier is not None:
        earlier.cancel()
    task = asyncio.create_task(publish_types(
        mantle, getattr(state, "identity", None), server, state.types.definitions_from(server)))
    pending[server] = task

    def _forget(done: asyncio.Task) -> None:
        if pending.get(server) is done:
            del pending[server]

    task.add_done_callback(_forget)


def _require_the_persona_itself(request: Request, slug: str) -> None:
    """`/register` repoints `slug` at an endpoint, so only `slug` itself may ask (review 16): a
    service token signed by that slug's own manifest anchor as itself, addressed to this gateway,
    used once (review 19). Any other anchored service, Mantle, another persona and Crystal's own
    key included, is refused: a persona registers itself, at its own start. With no manifest
    (dev/standalone) the platform-service gate has already allowed it."""
    from crystal.identity import verify_token_of

    anchors = getattr(request.app.state, "trust_anchors", {}) or {}
    if not anchors:
        return
    if slug not in anchors:
        # A persona enrolled since this process started: its anchor was added to the manifest in
        # this keys folder by the release that enrolled it. Read the anchors
        # again, once per registration, rather than refuse it until a restart.
        fresh = load_trust_anchors(config.KEYS_DIR) or {}
        if slug in fresh:
            request.app.state.trust_anchors = anchors = fresh
    token = _bearer(request) or ""
    if not verify_token_of(token, anchors, slug):
        raise HTTPException(status_code=403, detail=f"only {slug} itself registers {slug}")


@app.post("/register")
async def register_server(request: Request, body: RegisterRequest):
    """A persona registers itself + the content types it owns. Re-registering
    replaces that persona's previous types (idempotent). Gateway-internal: requires
    a platform service token (personas sign one; see crystal/type_registration.py)."""
    _require_platform_service(request)
    _require_the_persona_itself(request, body.slug)
    # A type another server holds is never taken over (review 17); its holder gives it up by
    # registering again without it.
    take_over = False
    app.state.types.remove_server(body.slug)
    app.state.topology.register(body.slug, body.endpoint, body.client_id)
    refused = []
    n = 0
    for d in body.types:
        if app.state.types.register(d, server=body.slug, take_over=take_over):
            n += 1
        elif isinstance(d, dict) and d.get("content_type"):
            refused.append(str(d["content_type"]))
    logger.info("Registered persona '%s' (%s) with %d type(s)", body.slug, body.endpoint, n)
    _publish_server_types(app, body.slug)
    return {"registered": body.slug, "endpoint": body.endpoint, "types": n, "refused": refused}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "mantle_reachable": await app.state.mantle.ping(),
        "types_known": len(app.state.types.known()),
        "personas_known": len(app.state.topology.known()),
    }


@app.get("/resolve/{content_type:path}")
async def resolve_type(content_type: str, request: Request):
    """Debug: resolve a content_type to its operations, its own and inherited (the type registry).

    Gated by `_require_reader`, as `/types/all` is."""
    _require_reader(request)
    td = app.state.types.resolve(content_type)
    if td is None:
        raise HTTPException(status_code=404, detail=f"No type definition for '{content_type}'")
    return {
        "content_type": td.content_type,
        "server": td.server,
        "operations": {
            name: {"kind": op.kind, "target": op.target, "requires_grant": op.requires_grant}
            for name, op in app.state.types.operations_of(content_type).items()
        },
        "describer": td.describer,
    }


@app.get("/types/all")
async def list_all_types(request: Request):
    """The whole registry, for a client hydrating its own.

    A CLIENT CANNOT BOOTSTRAP FROM `/resolve`. That route answers about a content type the
    caller already names, which is the right shape for dispatching an artifact in hand and the
    wrong one for a browser starting empty: Facet ships generic viewers only, and which viewer a
    type uses — with its `ui.record` and `resource_uri` — arrives from here
    (`astra/web/src/context/contenttypes/ContentTypesProvider.tsx` hydrates before any artifact UI
    renders). Without a list it would have to guess the names to ask for.

    `raw` IS THE DEFINITION, NOT A SUMMARY. `/resolve` returns a projection — operations and the
    describer — which is enough to dispatch and not enough to render; the `ui` block a viewer needs
    lives only in what the persona pushed. Serving the projection here would look correct and lose
    the one thing the caller came for.

    AN EMPTY LIST IS A REAL ANSWER. It means no persona has registered — `/health` reports the
    same thing as `personas_known: 0` — and the client falls back to its build-time primitives.
    Logged, because at the wire an empty catalogue and an unpopulated one are the same bytes.

    AUTHENTICATED, MATCHING `/resolve`, WHICH READS THE SAME REGISTRY. The gateway answers on the
    public edge, and the registry names every persona's operation targets; its one browser caller
    hydrates after sign-in and sends the user's token. `_require_reader` states the rule.

    THE ORDER IS THE MATCHING ORDER. Exact types come before wildcards (`text/*`), each run by
    name, so a client that takes the first entry matching a MIME takes the most specific one and
    keeps the list as served.
    """
    _require_reader(request)
    types = []
    for content_type in sorted(app.state.types.known(), key=lambda ct: (ct.endswith("/*"), ct)):
        td = app.state.types.resolve(content_type)
        if td is None:
            continue
        definition = td.raw
        drops = drop.spec(app.state.types, content_type)
        if drops and isinstance(definition, dict):
            definition = {**definition, "drop": drops}
        types.append({
            "content_type": td.content_type,
            "definition": definition,
            "server": td.server,
        })
    if not types:
        logger.info(
            "types/all is empty: no persona has registered. Clients fall back to their "
            "build-time primitives."
        )
    return {"types": types}


#: A caller identity before anything is read from the request: an anonymous call is 401, never a
#: query error (422) or an answer (200).
SIGNED_IN = [Depends(_require_bearer)]


@app.get("/marks", dependencies=SIGNED_IN)
async def name_marks(request: Request, content_type: str):
    """`{marks: {id: marks}}`: how each artifact of `content_type` the caller can reach is told
    apart from others listed under the same name, as the type declares (`crystal/marks.py`)."""
    from crystal import caller_token, marks
    caller = await caller_token.resolve(_require_bearer(request))
    docs = await app.state.mantle.visible(content_type,
                                          token=await caller_token.for_mantle(caller.raw))
    user_id = (caller.claims or {}).get("sub")
    return {"marks": marks.marks_for(app.state.types, content_type, docs, user_id)}


@app.get("/types/visible", dependencies=SIGNED_IN)
async def list_visible_of_type(request: Request, content_type: str):
    """Every artifact of `content_type` the caller may act on, oldest first, as Mantle lists them,
    with what the type declares about them added: each kept one marked (`kept`), and the ops it
    refuses on those taken out of their `allowed_actions`."""
    from crystal import caller_token, kept
    caller = await caller_token.resolve(_require_bearer(request))
    token = await caller_token.for_mantle(caller.raw)
    try:
        docs = await app.state.mantle.visible(content_type, token=token)
    except httpx.HTTPStatusError as e:
        raise _upstream(e) from e
    docs = await kept.mark(app.state.mantle, app.state.types, content_type, docs, token)
    return {"items": docs, "total": len(docs), "has_more": False}


@app.post("/types/name", dependencies=SIGNED_IN)
async def name_a_create(request: Request, body: dict = Body(default_factory=dict)):
    """The create `body` as its type names it: with a title and name when its writer named it
    nowhere and the type declares one (`crystal/titles.py`), else as sent. It writes nothing: the
    caller makes what it names in its own session at Mantle (a top-level artifact is its person's
    own root change). A body with no type has nothing declared, and comes back as sent."""
    from crystal import caller_token, titles
    content_type = (body or {}).get("content_type") or (
        titles.context_dict((body or {}).get("context")) or {}).get("content_type")
    if not content_type:
        return {k: v for k, v in (body or {}).items() if k != "beside"}
    caller = await caller_token.resolve(_require_bearer(request))
    try:
        return await titles.name_new(app.state.mantle, app.state.types, content_type, dict(body),
                                     await caller_token.for_mantle(caller.raw))
    except httpx.HTTPStatusError as e:
        raise _upstream(e) from e


@app.post("/create")
async def create_artifact(request: Request, body: dict = Body(default_factory=dict)):
    """Create a new artifact. Resolves `content_type` (from the body) to its
    `create` operation and routes it: native → Mantle's top-level container
    primitive, artifact_crud → child insert into `container_id`, mcp_tool → the
    owning persona. Forwards the caller's bearer token so Mantle/personas enforce
    access. content_type alone selects the op — there is no artifact yet; it is read from the
    body, else from the body's context."""
    from crystal.titles import context_dict
    content_type = (body or {}).get("content_type") or (
        context_dict((body or {}).get("context")) or {}).get("content_type")
    if not content_type:
        raise HTTPException(status_code=400, detail="body.content_type is required")
    from crystal import caller_token
    caller = await caller_token.resolve(_require_bearer(request))
    return await app.state.dispatcher.create(
        content_type, body, token=await caller_token.for_mantle(caller.raw),
        persona_token=caller.for_persona_hop)


# `/mcp`: the same operations, as an MCP tool (`mcp_server`).
from crystal.mcp_server import router as _mcp_router  # noqa: E402
app.include_router(_mcp_router)


@app.post("/artifacts/{artifact_id}/op/{op_name}")
async def run_operation(artifact_id: str, op_name: str, request: Request,
                        body: dict = Body(default_factory=dict)):
    """Dispatch an operation on an artifact (the operation surface relocated from
    Mantle). Resolves content_type -> op, routes by kind. Forwards the caller's
    bearer token so Mantle/personas enforce access."""
    from crystal import caller_token
    caller = await caller_token.resolve(_require_bearer(request))
    return await app.state.dispatcher.dispatch(
        artifact_id, op_name, body, token=await caller_token.for_mantle(caller.raw),
        persona_token=caller.for_persona_hop, caller=caller)


@app.post("/crystals/activate")
async def activate_crystal(request: Request, body: dict = Body(default_factory=dict)):
    """The crystal junction for a prism: structure, then integrity, then capability reach.

    The body is `{crystal, capabilities}`. A crystal with shape problems is refused 422 with
    `{kind: "invalid-structure", problems}`; one whose claimed `sha256` is not what its structure
    hashes to is refused 422 with `{kind: "integrity", problems}`. Otherwise the answer is the
    crystal with its sha stamped, what its organons require, the reach of each requirement over
    the advertised `capabilities`, the ones out of reach, and whether it activates."""
    _require_bearer(request)
    from crystal.crystal_model import capability_reach, crystal_sha, required_capabilities, validate
    crystal = body.get("crystal")
    if not isinstance(crystal, dict):
        raise HTTPException(status_code=422, detail={"kind": "invalid-structure",
                                                     "problems": ["crystal must be an object"]})
    problems = validate(crystal)
    if problems:
        raise HTTPException(status_code=422, detail={"kind": "invalid-structure",
                                                     "problems": problems})
    actual = crystal_sha(crystal)
    claimed = crystal.get("sha256")
    if claimed is not None and claimed != actual:
        raise HTTPException(status_code=422, detail={"kind": "integrity", "problems": [
            "claimed sha256=%s but the structure hashes to %s" % (claimed, actual)]})
    advertised = [c for c in body.get("capabilities") or [] if isinstance(c, str)]
    requires = required_capabilities(crystal)
    reach = capability_reach(requires, advertised)
    missing = [m["required"] for m in reach if m["basis"] != "exact"]
    return {"crystal": {**crystal, "sha256": actual}, "sha256": actual, "requires": requires,
            "reach": reach, "missing": missing, "activates": not missing}


@app.get("/personas")
async def list_personas(request: Request):
    """Every registered persona with its tools and resources (`personas.PersonaGateway`)."""
    from crystal import caller_token
    caller = await caller_token.resolve(_require_bearer(request))
    return {"items": await app.state.personas.list(None, token_for=caller.for_persona_hop)}


@app.post("/personas/{slug}/resources/read")
async def read_persona_resource(slug: str, request: Request, body: dict = Body(default_factory=dict)):
    """Read one of the persona's resources, e.g. the `ui://` view a content type names."""
    uri = (body or {}).get("uri")
    if not uri:
        raise HTTPException(status_code=400, detail="body.uri is required")
    from crystal import caller_token
    token = await caller_token.for_persona(_require_bearer(request),
                                           app.state.personas.addressed(slug))
    return await app.state.personas.read_resource(slug, uri, token)


@app.post("/personas/{slug}/tools/call")
async def call_persona_tool(slug: str, request: Request, body: dict = Body(default_factory=dict)):
    """Call one of the persona's tools: what a view the persona served calls back."""
    name = (body or {}).get("name")
    if not name:
        raise HTTPException(status_code=400, detail="body.name is required")
    from crystal import caller_token
    token = await caller_token.for_persona(_require_bearer(request),
                                           app.state.personas.addressed(slug))
    # A tool the platform offers as an operator needs that operator's grant here too.
    await app.state.operator_gate.check(slug, name, token)
    return await app.state.personas.call_tool(slug, name, (body or {}).get("arguments") or {}, token)


# `POST /embed` is not a route: an observer computes the coordinate where it is needed rather than
# offering it as a service, and the platform has no models to proxy an embedding request to.
#
# `_require_platform_service` still gates `/register`. `EMBEDDINGS_URI`/`EMBEDDINGS_API_KEY` in
# `config.py` are read by Mantle's own `AgienceHTTPEmbeddings` client.


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("crystal.main:app", host=config.CRYSTAL_HOST, port=config.CRYSTAL_PORT,
                log_level=config.LOG_LEVEL.lower())
