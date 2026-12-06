"""Publish each server's type definitions to Mantle, so its indexer can read their `offer`.

Crystal holds the type registry. One part of a type matters where Crystal is not: a type's
`offer` (which fields give its artifacts their title, description and tags) decides what
Mantle indexes. So every time a persona registers, and once for the builtin types at startup,
Crystal sends that server's definitions to `PUT /type-definitions/{server}` under its own service
identity. Mantle stores them system-owned and reindexes the artifacts of any type whose offer
changed.

Mantle may still be starting when Crystal is, so a publish retries on the shared backoff
(`crystal.backoff`) until Mantle answers; a 4xx is Mantle answering no, and stops it. Publishing
never blocks or fails a registration: until it lands Mantle indexes the server's types under the
default offer.
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional

from crystal.backoff import until_settled

logger = logging.getLogger(__name__)


async def publish_types(mantle, identity, server: str, definitions: List[dict], *,
                        sleep: Any = None) -> Optional[dict]:
    """Send ``server``'s definitions to Mantle. Returns Mantle's answer, or ``None`` when there is
    no identity to send them under or Mantle refused them. ``sleep`` is the backoff's wait, which a
    test replaces."""
    if identity is None:
        logger.info("type publish: no Crystal identity; Mantle indexes %s's types under the "
                    "default offer", server)
        return None
    answer: dict = {}

    async def attempt() -> bool:
        try:
            result = await mantle.put(f"/type-definitions/{server}", {"types": definitions},
                                      token=identity.service_jwt("mantle"))
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and 400 <= status < 500:
                logger.warning("type publish for %s refused by Mantle (%s)", server, status)
                return True
            logger.debug("type publish for %s failed (will retry): %s", server, exc)
            return False
        answer["result"] = result
        return True

    await until_settled(attempt, sleep=sleep)
    result = answer.get("result")
    if result is None:
        return None
    if result.get("refused"):
        logger.warning("type publish for %s: Mantle refused %s", server, result["refused"])
    logger.info("type publish for %s: stored %s, unchanged %s, archived %s, reindexing %s",
                server, result.get("stored"), result.get("unchanged"),
                result.get("archived"), result.get("offer_changed") or "nothing")
    return result
