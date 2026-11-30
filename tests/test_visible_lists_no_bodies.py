"""Crystal lists a type without its bodies: no caller of `visible` reads one, and each body
Mantle cannot open cost it a fetch and a refusal on every listing."""
import asyncio

import httpx

from crystal.mantle import MantleClient


def test_visible_asks_for_no_bodies_on_every_page():
    seen = []

    def answer(request):
        seen.append(dict(request.url.params))
        more = len(seen) == 1
        return httpx.Response(200, json={"items": [{"id": str(len(seen))}], "has_more": more})

    m = MantleClient("https://mantle.test")
    m._client = httpx.AsyncClient(base_url="https://mantle.test", transport=httpx.MockTransport(answer))
    out = asyncio.run(m.visible("application/vnd.agience.workspace+json", token="t"))
    assert [d["id"] for d in out] == ["1", "2"]
    assert [q["bodies"] for q in seen] == ["false", "false"]
    assert [q["offset"] for q in seen] == ["0", "1"]
