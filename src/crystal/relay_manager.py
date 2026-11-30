"""Chorus-side relay session manager — Phase E.2.

When a `vnd.agience.mcp-server+json` artifact has `context.mcp_server.kind = "relay"`,
the MCP request is forwarded over an active WebSocket to the user's desktop runtime.
This module owns those session objects and the request/response correlation.

Protocol envelope (Chorus ⇄ desktop runtime):

    Server → desktop:
        {
          "type":  "mcp_request",
          "v":     1,
          "id":    "<request_id>",          # uuid4 — correlates response
          "ts":    1730000000,
          "payload": {
              "server_id":  "<artifact_uuid>",
              "method":     "POST",
              "path":       "/mcp",
              "headers":    { "content-type": "application/json", ... },
              "body":       "<base64 of inbound body>",
              "deadline_ms": 30000,
          }
        }

    Desktop → server (response):
        {
          "type":   "mcp_response",
          "v":      1,
          "id":     "<request_id>",
          "ts":     ...,
          "ok":     true,
          "payload": {
              "status":  200,
              "headers": { "content-type": "application/json" },
              "body":    "<base64 of upstream body>",
          }
        }

    Or on error:
        {
          "type":   "mcp_response",
          "v":      1,
          "id":     "<request_id>",
          "ok":     false,
          "error":  { "code": "...", "message": "..." }
        }

Session lifecycle:
  - desktop runtime opens WS to `/relay/v1/connect` with a Bearer token
  - server validates the token (user identity verified upstream)
  - the registry, when one is given, registers the socket's server artifact (kind `relay`, owned
    by the connecting principal) and the session is keyed by its user and that server id
  - a /{server_id}/mcp request with kind=relay goes down the socket serving that server, once the
    gateway has checked the caller's Invoke on it; with no such socket, down the caller's own
  - desktop disconnect → session is dropped, the registry marks the server offline, and in-flight
    requests fail
"""
from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol
from uuid import uuid4

logger = logging.getLogger(__name__)


@dataclass
class RelaySession:
    session_id: str
    user_id: str
    websocket: Any                                  # starlette WebSocket; typed as Any to avoid import in tests
    connected_at: str
    pending_requests: dict[str, asyncio.Future] = field(default_factory=dict)
    #: The relay server artifact this socket serves, when the registry registered one.
    server_id: Optional[str] = None
    #: The bearer the socket connected with: the registry marks the server offline on it.
    token: str = field(default="", repr=False)


class RelayRegistry(Protocol):
    """Where a relay socket's server artifact lives (Mantle in the host; a fake in tests)."""

    async def register(self, *, user_id: str, token: str) -> Optional[str]:
        """The id of the relay server artifact `user_id` owns, made or found and marked online,
        or None when it could not be registered."""

    async def offline(self, *, server_id: str, user_id: str, token: str) -> None:
        """Mark the relay server artifact offline."""


class RelayManager:
    """In-memory session registry.

    One process holds active WebSocket sessions. A multi-instance Chorus
    deployment needs sticky routing or a shared session store (Redis, etc.)
    to reach a session connected to a different instance; this module
    provides neither.
    """

    def __init__(self, registry: Optional[RelayRegistry] = None) -> None:
        self._sessions: dict[str, RelaySession] = {}
        self._sessions_by_user: dict[str, set[str]] = {}
        self._session_by_server: dict[str, str] = {}
        self.registry = registry

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    async def connect(self, websocket: Any, *, user_id: str, token: str = "") -> RelaySession:
        await websocket.accept()
        session = RelaySession(
            session_id=str(uuid4()),
            user_id=user_id,
            websocket=websocket,
            connected_at=datetime.now(timezone.utc).isoformat(),
            token=token,
        )
        if self.registry is not None:
            try:
                session.server_id = await self.registry.register(user_id=user_id, token=token)
            except Exception as exc:                                  # noqa: BLE001
                logger.warning("Relay server registration failed: user=%s (%s)",
                               user_id, type(exc).__name__)
        self._sessions[session.session_id] = session
        self._sessions_by_user.setdefault(user_id, set()).add(session.session_id)
        if session.server_id:
            self._session_by_server[session.server_id] = session.session_id
        logger.info("Relay session connected: user=%s session=%s", user_id, session.session_id)
        return session

    async def disconnect(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        # Cancel any in-flight requests waiting on this session.
        for fut in session.pending_requests.values():
            if not fut.done():
                fut.set_exception(RuntimeError("Relay session disconnected"))
        session.pending_requests.clear()
        # Drop from per-user index
        user_sessions = self._sessions_by_user.get(session.user_id)
        if user_sessions is not None:
            user_sessions.discard(session_id)
            if not user_sessions:
                self._sessions_by_user.pop(session.user_id, None)
        if session.server_id and self._session_by_server.get(session.server_id) == session_id:
            del self._session_by_server[session.server_id]
            if self.registry is not None:
                try:
                    await self.registry.offline(server_id=session.server_id,
                                                user_id=session.user_id, token=session.token)
                except Exception as exc:                              # noqa: BLE001
                    logger.warning("Relay server offline mark failed: server=%s (%s)",
                                   session.server_id, type(exc).__name__)
        logger.info("Relay session disconnected: user=%s session=%s", session.user_id, session_id)

    def get_session(self, session_id: str) -> Optional[RelaySession]:
        return self._sessions.get(session_id)

    def get_active_session_for_user(self, user_id: str) -> Optional[RelaySession]:
        ids = self._sessions_by_user.get(user_id) or set()
        for session_id in ids:
            session = self._sessions.get(session_id)
            if session is not None:
                return session
        return None

    def get_session_for_server(self, server_id: str) -> Optional[RelaySession]:
        """The socket serving relay server `server_id`, or None (offline, or never registered)."""
        session_id = self._session_by_server.get(server_id)
        return self._sessions.get(session_id) if session_id else None

    def session_count(self) -> int:
        return len(self._sessions)

    # ------------------------------------------------------------------
    # Request forwarding
    # ------------------------------------------------------------------

    async def forward_mcp_request(
        self,
        *,
        user_id: str,
        server_id: str,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        mcp_server: Optional[dict] = None,
        timeout_s: float = 30.0,
        shared: bool = False,
    ) -> dict[str, Any]:
        """Forward an MCP request envelope over the relay session serving `server_id`.

        The socket serving `server_id` takes it when the caller owns that socket, or when
        `shared` says the caller's Invoke on the server was checked; otherwise the caller's own
        active session does.

        `mcp_server` is the artifact's `context.mcp_server` block (forwarded so
        the desktop runtime can read fields like `local_server_id`).

        Returns the desktop's response payload, or raises:
        - LookupError    if no active session exists for the user
        - TimeoutError   if the desktop doesn't respond in time
        - RuntimeError   on disconnect mid-request
        - ValueError     if the desktop returned an error envelope
        """
        session = self.get_session_for_server(server_id)
        if session is not None and not shared and session.user_id != user_id:
            session = None
        if session is None:
            session = self.get_active_session_for_user(user_id)
        if session is None:
            raise LookupError(f"No active relay session for server {server_id!r}")

        request_id = str(uuid4())
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        session.pending_requests[request_id] = future

        envelope = {
            "type": "mcp_request",
            "v": 1,
            "id": request_id,
            "ts": int(datetime.now(timezone.utc).timestamp()),
            "payload": {
                "server_id": server_id,
                "mcp_server": mcp_server or {},
                "method": method,
                "path": path,
                "headers": headers,
                "body": base64.b64encode(body).decode("ascii"),
                "deadline_ms": int(timeout_s * 1000),
            },
        }

        try:
            await session.websocket.send_json(envelope)
            response_envelope: dict[str, Any] = await asyncio.wait_for(future, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"Relay request timed out after {timeout_s}s") from exc
        finally:
            session.pending_requests.pop(request_id, None)

        # Response shape: ok / error / status / headers / body all live inside
        # `payload` (matches the request envelope's structural symmetry and
        # fits the shared `RelayEnvelope` dataclass on the desktop side).
        response_payload = response_envelope.get("payload") or {}
        if not response_payload.get("ok"):
            err = response_payload.get("error") or {}
            raise ValueError(err.get("message") or "Relay desktop returned error envelope")
        return response_payload

    async def handle_response_envelope(self, session_id: str, envelope: dict[str, Any]) -> None:
        """Resolve the pending future for an inbound response envelope.

        Called by the WS receive loop when the desktop sends back an
        `mcp_response` keyed by request id.
        """
        if envelope.get("type") != "mcp_response":
            logger.debug("Ignoring envelope type %s on session %s", envelope.get("type"), session_id)
            return
        session = self._sessions.get(session_id)
        if session is None:
            logger.warning("Response envelope for unknown session %s", session_id)
            return
        request_id = envelope.get("id")
        if not request_id:
            logger.warning("Response envelope missing id on session %s", session_id)
            return
        future = session.pending_requests.get(str(request_id))
        if future is None or future.done():
            logger.debug("Response envelope for unknown/completed request %s", request_id)
            return
        future.set_result(envelope)


# Module-level singleton. Tests use `reset_relay_manager_for_tests()` to start fresh.
_singleton: Optional[RelayManager] = None


def get_relay_manager() -> RelayManager:
    global _singleton
    if _singleton is None:
        _singleton = RelayManager()
    return _singleton


def reset_relay_manager_for_tests() -> None:
    global _singleton
    _singleton = None
