"""Universal MCP gateway middleware for Chorus.

Intercepts requests of shape `/{server_id}/mcp...` where `server_id` is a
UUID. Resolves the UUID to a persona slug via a deployment-specific map
(fetched lazily from Mantle's `/internal/personas`), then rewrites the path
so the existing slug-mounted sub-app handles the request. A UUID that is no
persona is read as a server artifact on the caller's own Mantle token.

Persona slugs are baked into the chorus image; UUIDs are deployment-specific
random values from `platform_topology` (Mantle-side). Chorus has no way to
compute them locally — it must fetch the map.

Two dispatch kinds are served:
  - `persona`  — local sub-app (path rewrite to slug)
  - `relay`    — forward over the user's active relay WebSocket session
A server of kind `external` is answered 501: an outside MCP server is reached through iris's
`call_mcp_server`, which checks the caller's invoke and makes the call through the egress guard.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Awaitable, Callable, Optional

from crystal.relay_manager import RelayManager

log = logging.getLogger(__name__)

# How long to wait before retrying Mantle after a failed persona-map refresh.
_REFRESH_BACKOFF_S = 30.0

# The shortest interval between two refreshes triggered by a lookup miss. A miss is caused by the
# caller, who chooses the UUID, so without this every request for an unknown UUID would cost a
# Mantle round-trip. The persona registry changes when a persona registers, which is rare, so a
# persona added since the last refresh is found within this interval.
_MISS_REFRESH_INTERVAL_S = 30.0


def is_uuid_like(s: str) -> bool:
    """Cheap check for a UUID-shaped path segment. Avoids hitting Mantle for
    obvious non-UUIDs like `aria`, `health`, `.well-known`."""
    if len(s) != 36:
        return False
    if s[8] != "-" or s[13] != "-" or s[18] != "-" or s[23] != "-":
        return False
    return all(c in "0123456789abcdef-" for c in s.lower())


class PersonaMap:
    """Cached deployment-specific slug↔UUID map populated from Mantle.

    `personas_reader()` answers Mantle's persona registry, `[{"slug", "artifact_id", ...}]`, or
    `[]` when Mantle could not be read (`MantleClient.personas`)."""

    def __init__(self, personas_reader: Callable[[], Awaitable[list[dict]]]) -> None:
        self._read_personas = personas_reader
        self._slug_to_uuid: dict[str, str] = {}
        self._uuid_to_slug: dict[str, str] = {}
        self._loaded = False
        self._next_retry_at: float = 0.0
        self._last_miss_refresh: float = float("-inf")

    async def refresh(self) -> bool:
        """Fetch the persona registry from Mantle. Returns True on success.

        Enforces a backoff period after a failed fetch so that a temporarily
        unreachable Mantle does not trigger a storm of outbound calls.
        """
        now = time.monotonic()
        if now < self._next_retry_at:
            # Still in backoff window — don't call Mantle again.
            return self._loaded
        try:
            personas = await self._read_personas()
        except Exception:
            log.exception("Failed to fetch persona registry from Mantle")
            self._next_retry_at = now + _REFRESH_BACKOFF_S
            return False
        if not personas:
            self._next_retry_at = now + _REFRESH_BACKOFF_S
            return False
        slug_to_uuid: dict[str, str] = {}
        uuid_to_slug: dict[str, str] = {}
        for entry in personas:
            slug = entry.get("slug")
            artifact_id = entry.get("artifact_id")
            if slug and artifact_id:
                slug_to_uuid[slug] = artifact_id
                uuid_to_slug[artifact_id] = slug
        self._slug_to_uuid = slug_to_uuid
        self._uuid_to_slug = uuid_to_slug
        self._loaded = True
        self._next_retry_at = 0.0
        log.info("Persona registry loaded: %d entries", len(slug_to_uuid))
        return True

    async def slug_for_uuid(self, server_id: str) -> Optional[str]:
        """Resolve a UUID to a persona slug.

        A miss refreshes the map at most once per `_MISS_REFRESH_INTERVAL_S`, however many distinct
        UUIDs miss in that time; within the interval a miss answers None without calling Mantle."""
        if not self._loaded:
            if not await self.refresh():
                # Mantle unreachable — cannot resolve yet.
                return None
        slug = self._uuid_to_slug.get(server_id)
        if slug is not None:
            return slug
        now = time.monotonic()
        if now - self._last_miss_refresh < _MISS_REFRESH_INTERVAL_S:
            return None
        self._last_miss_refresh = now
        if await self.refresh():
            return self._uuid_to_slug.get(server_id)
        return None

    def all_personas(self) -> list[dict]:
        return [{"slug": s, "artifact_id": u} for s, u in sorted(self._slug_to_uuid.items())]

    @property
    def loaded(self) -> bool:
        return self._loaded


class UniversalMCPGatewayMiddleware:
    """ASGI middleware: rewrites `/{server_id}/mcp...` → `/{persona_slug}/mcp...`."""

    def __init__(
        self,
        inner_app: object,
        *,
        persona_map: PersonaMap,
        local_persona_slugs: set[str],
        artifact_reader: Optional[Callable[[dict, str], Awaitable[Optional[dict]]]] = None,
        relay_manager: Optional[RelayManager] = None,
        user_id_resolver: Optional[Callable[[dict], Optional[str]]] = None,
        invoke_checker: Optional[Callable[[dict, str], Awaitable[bool]]] = None,
    ) -> None:
        self._app = inner_app
        self._map = persona_map
        self._local_personas = local_persona_slugs
        # `artifact_reader(scope, server_id)` reads the server artifact on the caller's own Mantle
        # token, or answers None: no bearer, a failed exchange, or an artifact the caller may not
        # read. There is no read under Crystal's own credential.
        self._read_artifact = artifact_reader
        self._relay_manager = relay_manager
        # `user_id_resolver(scope)` returns the calling user's id from the
        # inbound bearer token. Required for relay dispatch (the manager keys
        # active sessions by user). Tests inject a stub.
        self._user_id_resolver = user_id_resolver
        # `invoke_checker(scope, server_id)` is True when the caller holds Invoke on the relay
        # server artifact (its owner, or a principal it was shared with). Without it, a relay
        # call reaches only the caller's own socket.
        self._invoke_checker = invoke_checker

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if not path.startswith("/"):
            await self._app(scope, receive, send)
            return

        rest = path[1:]
        first, sep, tail = rest.partition("/")
        if not sep:
            # Path has no second segment; let the index/well-known handlers serve it.
            await self._app(scope, receive, send)
            return

        if not is_uuid_like(first):
            # Not a UUID prefix — let existing slug routes handle it.
            await self._app(scope, receive, send)
            return

        # Fast path: persona resolution via the local slug↔UUID map.
        slug = await self._map.slug_for_uuid(first)
        if slug is not None:
            if slug not in self._local_personas:
                await _send_json_status(
                    send, 502,
                    {"error": f"Persona '{slug}' is registered in Mantle but not loaded in this Chorus build"},
                )
                return
            new_path = f"/{slug}/{tail}"
            scope = {**scope, "path": new_path, "raw_path": new_path.encode("ascii")}
            await self._app(scope, receive, send)
            return

        # Not a persona. What remains is a relay server, which needs an authenticated user, or an
        # external one, which is refused either way. So when this gateway can resolve a user, an
        # unauthenticated caller is answered here, before the artifact lookup: the UUID is the
        # caller's choice, and the lookup is a Mantle call per request.
        user_id: Optional[str] = None
        if self._user_id_resolver is not None:
            user_id = self._user_id_resolver(scope)
            if not user_id:
                await _send_json_status(
                    send, 401,
                    {"error": "Unknown server_id, or one that requires an authenticated user"},
                )
                return

        # The server artifact, read as the caller: one the caller may not read is unknown to them.
        artifact = None
        if self._read_artifact is not None:
            try:
                artifact = await self._read_artifact(scope, first)
            except Exception as exc:                                  # noqa: BLE001
                log.warning("Server artifact read failed: server=%s (%s)", first,
                            type(exc).__name__)
                artifact = None
        if artifact is None:
            await _send_json_status(send, 404, {"error": "Unknown server_id"})
            return

        try:
            context = json.loads(artifact.get("context") or "{}")
        except (ValueError, TypeError):
            context = {}
        mcp_server = context.get("mcp_server") or {}
        kind = mcp_server.get("kind", "")

        if kind == "external":
            # External upstreams are not proxied. A generic proxy here would take the artifact's
            # user-controlled `upstream_uri` with no allow-list, no scheme check, and no method
            # constraint, forwarding headers like `x-api-key` and `anthropic-version` and arbitrary
            # methods along with it — a BYOK completions path with no way to keep it read-only, and
            # a breach of the read-only-external-operator rule prism/capabilities.py states ("network
            # — GET-only is a distinct kind on purpose"). No artifact registers kind="external"; the
            # no-models rule is universal, including BYOK.
            await _send_json_status(
                send, 501,
                {"error": "external upstreams are not proxied here: call them through iris's "
                          "call_mcp_server, which checks invoke and guards the outbound call"},
            )
            return

        if kind == "relay":
            if self._relay_manager is None or self._user_id_resolver is None:
                await _send_json_status(
                    send, 501,
                    {"error": "Relay dispatch is not configured on this Chorus instance"},
                )
                return
            if not user_id:
                await _send_json_status(
                    send, 401,
                    {"error": "Relay dispatch requires an authenticated user"},
                )
                return
            shared = False
            if self._invoke_checker is not None:
                try:
                    shared = await self._invoke_checker(scope, first)
                except Exception as exc:                              # noqa: BLE001
                    log.warning("Relay Invoke check failed: server=%s (%s)",
                                   first, type(exc).__name__)
                    shared = False
                if not shared:
                    # Not shared with this caller: the server is not theirs to see.
                    await _send_json_status(send, 404, {"error": "Unknown server_id"})
                    return
            await _proxy_via_relay(
                scope=scope, receive=receive, send=send,
                relay_manager=self._relay_manager,
                user_id=user_id,
                server_id=first,
                mcp_server=mcp_server,
                shared=shared,
            )
            return

        await _send_json_status(send, 502, {"error": f"Unknown mcp-server kind: {kind!r}"})


#: Request headers the relay never carries to the desktop runtime. The caller's credentials were
#: already checked here and are no business of the local MCP servers the runtime hands the request
#: to; the forwarding and hop-by-hop headers describe this hop, not the next one.
_NOT_RELAYED = frozenset({
    "authorization", "cookie", "proxy-authorization",
    "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-real-ip", "forwarded",
    "connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade", "host",
    "content-length",
})


async def _proxy_via_relay(
    *,
    scope: dict,
    receive,
    send,
    relay_manager: RelayManager,
    user_id: str,
    server_id: str,
    mcp_server: dict,
    shared: bool = False,
) -> None:
    """Forward the inbound MCP request through the relay WebSocket session serving `server_id`.

    `shared` is True once the caller's Invoke on the server was checked: the request then goes
    down the owner's socket. Otherwise it goes only down a socket of the caller's own.

    `mcp_server` is the artifact's `context.mcp_server` block. Its
    `local_server_id` field (when present) lets the desktop runtime route to
    the correct local stdio MCP server.
    """
    method: str = scope.get("method", "POST")
    path: str = scope.get("path", "")
    raw_query = scope.get("query_string", b"") or b""
    if raw_query:
        path = f"{path}?{raw_query.decode('latin-1')}"
    headers: dict[str, str] = {}
    for k, v in (scope.get("headers") or []):
        name = k.decode("latin-1")
        if name.lower() in _NOT_RELAYED:
            continue
        headers[name] = v.decode("latin-1")

    # Drain inbound body
    body = b""
    more = True
    while more:
        msg = await receive()
        if msg.get("type") != "http.request":
            break
        body += msg.get("body", b"") or b""
        more = msg.get("more_body", False)

    try:
        payload = await relay_manager.forward_mcp_request(
            user_id=user_id,
            server_id=server_id,
            shared=shared,
            method=method,
            path=path,
            headers=headers,
            body=body,
            mcp_server=mcp_server,
        )
    except LookupError:
        await _send_json_status(send, 502, {"error": "No active relay session for this user"})
        return
    except TimeoutError:
        await _send_json_status(send, 504, {"error": "Relay request timed out"})
        return
    except (RuntimeError, ValueError) as exc:
        await _send_json_status(send, 502, {"error": f"Relay forward failed: {exc}"})
        return

    status_code = int(payload.get("status") or 200)
    response_headers_dict = payload.get("headers") or {}
    response_body_b64 = payload.get("body") or ""
    response_body = base64.b64decode(response_body_b64) if response_body_b64 else b""

    outbound_headers: list[tuple[bytes, bytes]] = []
    for k, v in response_headers_dict.items():
        lk = k.lower().encode("latin-1")
        if lk in (b"transfer-encoding", b"connection", b"content-length"):
            continue
        outbound_headers.append((lk, str(v).encode("latin-1")))
    outbound_headers.append((b"content-length", str(len(response_body)).encode("ascii")))

    await send({
        "type": "http.response.start",
        "status": status_code,
        "headers": outbound_headers,
    })
    await send({"type": "http.response.body", "body": response_body})


async def _send_json_status(send: object, status: int, body: dict) -> None:
    payload = json.dumps(body).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": payload})
