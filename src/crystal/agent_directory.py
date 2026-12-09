"""Agent directory driver.

Subscribes to Mantle's `/events` change-feed with the crystal service identity
and, for each agent artifact made, changed or removed, asks Origin to keep the
identity provider's agent directory in step (POST /internal/agent-directory).
The artifact's ``created_by`` is the agent's owner. Origin holds the provider's
configuration and answers 204 when no provider directory is set.

Best-effort: the connection retries on drop; a failed post is logged and the
next change of the same agent puts it again.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import httpx
import websockets

logger = logging.getLogger("agience.crystal.agent_directory")

#: Content type -> the directory kind Origin records it as.
AGENT_TYPES = {"application/vnd.agience.agent+json": "agent"}

_CHANGES = {
    "artifact.created": "made",
    "artifact.updated": "changed",
    "artifact.deleted": "removed",
}


def _name(art: dict) -> str:
    ctx = art.get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except (json.JSONDecodeError, TypeError):
            ctx = None
    if isinstance(ctx, dict) and isinstance(ctx.get("title"), str):
        return ctx["title"]
    return str(art.get("name") or "")


def directory_change(msg: dict) -> Optional[dict]:
    """The body to post to Origin for one feed event, or None when the event is not
    a change to an agent artifact."""
    change = _CHANGES.get(msg.get("event") or "")
    if change is None:
        return None
    payload = msg.get("payload") or {}
    art = payload.get("artifact") if isinstance(payload.get("artifact"), dict) else payload
    if not isinstance(art, dict):
        return None
    kind = AGENT_TYPES.get(art.get("content_type") or "")
    ref = art.get("root_id") or art.get("id")
    if kind is None or not ref:
        return None
    return {"change": change, "ref": str(ref), "name": _name(art), "kind": kind,
            "owner": str(art.get("created_by") or "")}


class AgentDirectoryDriver:
    def __init__(self, ws_url: str, identity, reconnect_delay: float = 5.0) -> None:
        self.ws_url = ws_url
        self.identity = identity
        self.reconnect_delay = reconnect_delay
        self._stop = False

    async def run(self) -> None:
        while not self._stop:
            try:
                await self._session()
            except Exception as exc:
                logger.warning("agent-directory session ended: %s", exc)
            if self._stop:
                break
            await asyncio.sleep(self.reconnect_delay)

    async def _session(self) -> None:
        token = self.identity.service_jwt("mantle")
        async with websockets.connect(
            self.ws_url, additional_headers={"Authorization": f"Bearer {token}"}
        ) as ws:
            # One subscription per agent type: the feed filters on one content type.
            for i, content_type in enumerate(AGENT_TYPES):
                await ws.send(json.dumps({
                    "op": "subscribe", "id": f"agent-directory-{i}",
                    "filter": {"event_names": list(_CHANGES), "content_type": content_type},
                }))
            logger.info("agent directory: subscribed at %s", self.ws_url)
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(msg, dict) and "event" in msg:
                    await self.handle(msg)

    async def handle(self, msg: dict) -> None:
        body = directory_change(msg)
        if body is None:
            return
        try:
            await self.post(body)
        except Exception as exc:  # best-effort
            logger.warning("agent-directory %s failed for %s: %s", body["change"], body["ref"], exc)

    async def post(self, body: dict) -> None:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                f"{self.identity.origin_uri}/internal/agent-directory",
                headers={"Authorization": f"Bearer {self.identity.service_jwt('origin')}"},
                json=body,
            )
            resp.raise_for_status()

    def stop(self) -> None:
        self._stop = True
