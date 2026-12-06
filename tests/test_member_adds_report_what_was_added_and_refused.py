"""Adding members reports what was added and what was refused, with why.

`add_members` posted one at a time and raised on the first refusal after the earlier ones were
added, with no list of them, so a retry posted them again. Now it goes on past a refusal and
answers `{added, refused: [{id, reason}]}`.
"""
import asyncio

import httpx

from crystal import drop


class Mantle:
    def __init__(self, refuse):
        self.refuse = refuse
        self.posts = []

    async def post(self, path, body, *, token=None):
        self.posts.append(body["source_artifact_id"])
        if body["source_artifact_id"] in self.refuse:
            raise httpx.HTTPStatusError(
                "403", request=httpx.Request("POST", "http://m"),
                response=httpx.Response(403, json={"detail": "You may not add this artifact"}))
        return {"id": body["source_artifact_id"]}


def test_a_refused_third_member_returns_the_first_two_as_added():
    m = Mantle(refuse={"c"})
    got = asyncio.run(drop.add_members(m, "col-1", {"artifacts": ["a", "b", "c", "d"]}, "tok"))
    assert got == {"added": ["a", "b", "d"],
                   "refused": [{"id": "c", "reason": "You may not add this artifact"}]}
    assert m.posts == ["a", "b", "c", "d"]


def test_a_refusal_with_no_detail_names_its_status():
    class Bare(Mantle):
        async def post(self, path, body, *, token=None):
            raise httpx.HTTPStatusError("500", request=httpx.Request("POST", "http://m"),
                                        response=httpx.Response(500, text="boom"))
    got = asyncio.run(drop.add_members(Bare(set()), "col-1", {"artifacts": ["a"]}, "tok"))
    assert got == {"added": [], "refused": [{"id": "a", "reason": "refused (500)"}]}
