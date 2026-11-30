"""The relay server artifact a desktop's relay socket serves, kept in Mantle.

When a desktop runtime connects to `/relay/v1/connect`, its owner gets one
`vnd.agience.mcp-server+json` artifact with `context.mcp_server.kind = "relay"`: the server a
`/{server_id}/mcp` call names to reach that desktop. The artifact is written with the identity
`relay:<owner>`, so a reconnect finds the same artifact (and the same grants on it) rather than
making a new one. A connect marks it online; a drop marks it offline. Sharing the desktop's tools
is an Invoke grant on that artifact, which the gateway checks before it relays a call.

Mantle is written as the owner, on the token `exchange` returns for the socket's relay delegation.
When there is none (Origin refused the exchange), the socket is not registered: it still serves
its owner, who reaches it as before, and no one else.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

MCP_SERVER_CONTENT_TYPE = "application/vnd.agience.mcp-server+json"


def relay_identity(user_id: str) -> str:
    """The identity of `user_id`'s relay server artifact: one per owner, stable across connects."""
    return f"relay:{user_id}"


def _server_block(online: bool) -> dict:
    return {"mcp_server": {"kind": "relay", "online": online}}


class MantleRelayRegistry:
    """`RelayRegistry` over Mantle's artifact routes, written as the socket's owner."""

    def __init__(self, mantle: Any, exchange: Callable[[str], Awaitable[Optional[str]]]) -> None:
        self._mantle = mantle
        self._exchange = exchange
        self._refused_logged = False

    async def _owner_token(self, token: str) -> Optional[str]:
        owner = await self._exchange(token) if token else None
        if not owner and not self._refused_logged:
            self._refused_logged = True
            logger.warning("Relay server artifacts are not registered: no Mantle token for the "
                           "relay delegation; each socket serves only its owner")
        return owner or None

    async def register(self, *, user_id: str, token: str) -> Optional[str]:
        owner = await self._owner_token(token)
        if owner is None:
            return None
        body = {
            "content_type": MCP_SERVER_CONTENT_TYPE,
            "name": "Desktop relay",
            "identity": relay_identity(user_id),
            "context": _server_block(True),
        }
        created = await self._mantle.post("/artifacts", body, token=owner)
        server_id = (created or {}).get("id")
        return str(server_id) if server_id else None

    async def offline(self, *, server_id: str, user_id: str, token: str) -> None:
        owner = await self._owner_token(token)
        if owner is None:
            return
        await self._mantle.patch(f"/artifacts/{server_id}", {"context": _server_block(False)},
                                 token=owner)
