"""Mantle reads; the Search artifact ranks. Crystal runs a Search over what Mantle answers the
caller may read, ordered by the rank keys its context names."""
from __future__ import annotations

import asyncio
import base64
import json

from crystal import search
from crystal.dispatcher import Dispatcher


def _token(sub):
    claims = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"h.{claims}.s"


def _hit(id_, matched=(), by="other", when="2026-01-01", title=None):
    return {"id": id_, "matched": list(matched), "created_by": by, "modified_time": when,
            "title": title or id_}


class _Mantle:
    def __init__(self, hits):
        self.hits, self.asked = hits, []

    async def search(self, body, *, token=None):
        self.asked.append(body)
        start, size = body["from"], body["size"]
        return {"hits": self.hits[start:start + size], "total": len(self.hits)}

    async def get_artifact(self, artifact_id, *, token=None):
        return {"id": artifact_id, "context": {"rank": ["title", "rarity", "own", "recency"]}}


def _run(hits, query="plan trip", rank=None, token=None, **body):
    mantle = _Mantle(hits)
    art = {"id": "s-1", "context": {"rank": rank} if rank else {}}
    out = asyncio.run(search.run(mantle, art, {"query_text": query, **body}, token))
    return [h["id"] for h in out["hits"]], mantle, out


def test_a_rare_word_outranks_a_common_one():
    hits = [_hit("common", ["plan"], when="2026-03"), _hit("rare", ["trip"], when="2026-01"),
            _hit("c2", ["plan"]), _hit("c3", ["plan"])]
    ids, _, _ = _run(hits)
    assert ids[0] == "rare"


def test_the_callers_own_artifact_breaks_a_tie():
    hits = [_hit("theirs", ["plan"], when="2026-03"), _hit("mine", ["plan"], by="me", when="2026-01")]
    ids, _, _ = _run(hits, token=_token("me"))
    assert ids == ["mine", "theirs"]


def test_rarity_counts_only_what_the_caller_may_read():
    """Mantle answers only what the caller may read, so a word's carriers are counted there."""
    hits = [_hit("a", ["plan"], when="2026-02"), _hit("b", ["trip"], when="2026-01")]
    ids, _, _ = _run(hits)
    assert ids == ["a", "b"]                       # equal rarity: recency decides


def test_an_exact_title_leads():
    hits = [_hit("rare", ["trip"], when="2026-03"),
            _hit("exact", ["plan"], when="2026-01", title="Plan Trip"),
            _hit("c2", ["plan"])]
    ids, _, _ = _run(hits)
    assert ids[0] == "exact"


COLLECTION_CT = "application/vnd.agience.collection+json"
WORKSPACE_CT = "application/vnd.agience.workspace+json"


def test_a_picker_finds_a_collection_by_its_full_name_among_many_like_it():
    """A picker's query names the types it lists. Among 50 collections named alike, the oldest one
    typed in full still leads: its title is compared with the query's words, not its filter."""
    hits = [_hit(f"c{i:02d}", ["member", "check"], by="me", when=f"2026-12-05T04:{i:02d}",
                 title=f"Members check 2026120504{i:02d}") for i in range(50)]
    hits[0]["matched"].append("202612050400")
    hits.sort(key=lambda h: h["modified_time"], reverse=True)          # Mantle reads newest first
    ids, _, _ = _run(hits, query=f"Members check 202612050400 type:{COLLECTION_CT},{WORKSPACE_CT}",
                     rank=["title", "own", "recency"], token=_token("me"))
    assert ids[0] == "c00"


def test_a_title_is_compared_with_the_query_s_words_alone():
    assert search._words(f"Members check 7 type:{COLLECTION_CT},{WORKSPACE_CT}") == "members check 7"
    assert search._words('Plan trip !tag:old tag:="two words" @sort:recency') == "plan trip"
    assert search._words('="Plan Trip"') == "plan trip"
    assert search._words("Note: plan") == "note: plan"


def test_the_search_reads_newest_first_and_pages_until_total():
    hits = [_hit(f"h{i:04d}", ["plan"]) for i in range(450)]
    ids, mantle, out = _run(hits, rank=["recency"], size=5)
    assert all(b["sort"] == "recency" and b["highlight"] for b in mantle.asked)
    assert [b["from"] for b in mantle.asked] == [0, 200, 400]
    assert out["total"] == 450 and len(ids) == 5 and out["search_id"] == "s-1"


def test_an_unknown_rank_key_is_ignored():
    assert search.rank_keys(["rarity", "bogus"]) == ("rarity",)
    assert search.rank_keys(["bogus"]) == search.DEFAULT_RANK


def test_an_opaque_token_names_no_viewer():
    assert search.viewer("opaque-key") is None
    assert search.viewer(_token("u-1")) == "u-1"


def test_the_search_type_dispatches_to_search_run():
    import pathlib
    root = pathlib.Path(search.__file__).parent / "types" / "application"
    td = json.loads((root / "vnd.agience.search+json" / "type.json").read_text(encoding="utf-8"))
    assert td["operations"]["invoke"]["dispatch"] == {"kind": "native", "target": "search.run"}
    assert {"rank", "size", "scope"} <= set(td["context_schema"])


def test_the_dispatcher_routes_search_run():
    class Op:
        target = "search.run"
    d = Dispatcher.__new__(Dispatcher)
    d.mantle = _Mantle([_hit("x", ["plan"])])
    out = asyncio.run(d._native(Op(), "s-1", {"query_text": "plan"}, None))
    assert [h["id"] for h in out["hits"]] == ["x"]
