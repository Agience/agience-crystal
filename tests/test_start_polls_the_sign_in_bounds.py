"""Crystal polls Origin's sign-in bounds from its start, not on its first signed-in call."""
from __future__ import annotations

import asyncio


def test_crystal_polls_origin_s_sign_in_bounds_from_its_start(monkeypatch):
    from prism.trust import not_before

    from crystal import main

    started = []
    monkeypatch.setattr(not_before, "shared",
                        lambda *a, **k: started.append(1) or not_before.NotBefore(""))

    async def run():
        async with main.lifespan(main.app):
            assert started, "the poller is started before the first call"

    asyncio.run(run())
