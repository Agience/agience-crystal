"""The one retry loop for everything Crystal pushes to a service that may still be starting.

Persona registration, the operator manifests and the type definitions all reach Mantle (or the
gateway) from a background task at boot, and that service may come up minutes later. Each push is
an attempt that answers one question: stop asking, or ask again. `until_settled` asks again on one
growing backoff, with no attempt limit, so a push lands whenever the service comes up.

An attempt says "stop" when its push landed and also when the service answered no (a 4xx): that
answer will not change on a later try. It says "again" only when the service did not answer (a
transport error or a 5xx).
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Optional

#: Seconds before the first retry, the factor each retry grows by, and the most it waits.
FIRST_DELAY_S = 2.0
GROWTH = 1.5
CEILING_S = 15.0

Sleep = Callable[[float], Awaitable[Any]]


async def until_settled(attempt: Callable[[], Awaitable[bool]], *,
                        sleep: Optional[Sleep] = None,
                        first_delay: float = FIRST_DELAY_S,
                        ceiling: float = CEILING_S) -> None:
    """Await `attempt()` until it returns True, sleeping on the backoff between tries.

    `sleep` defaults to `asyncio.sleep`; a test passes its own to run the loop without waiting.
    """
    sleep = sleep or asyncio.sleep
    delay = first_delay
    while not await attempt():
        await sleep(delay)
        delay = min(delay * GROWTH, ceiling)
