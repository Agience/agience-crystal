"""A Search: an artifact that says how a recall ranks, how many hits it returns and where it looks.

Its context holds:

- `rank`: the ordered rank keys, each from `KEYS`.
- `size`: how many hits it returns.
- `scope`: the collection ids it looks in; empty means everything the caller may read.

Running it reads what the caller may read from Mantle, newest first, with the query stems each hit
matched, and orders those hits by the keys in turn:

- `title`: an exact title first, then a title the query begins, the query's filters left out.
- `rarity`: the rarest matched words first, a word's rarity counted over what the caller may read.
- `own`: the caller's own artifacts.
- `coverage`: more matched words first.
- `recency`: the newest first.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Iterable, Optional

from crystal.titles import context_dict

KEYS = ("title", "rarity", "own", "coverage", "recency")
DEFAULT_RANK = ("title", "rarity", "own", "recency")
DEFAULT_SIZE = 20
#: how many of the caller's newest readable hits one run orders
WINDOW = 1000
PAGE = 200


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().strip("\"'").casefold())


#: The filter and control tokens Mantle's query parser takes out of a query's words
#: (`search/query_parser.py`): `type:a,b`, `!tag:x`, `tag:="two words"`, `@sort:recency`.
_FILTER_TOKEN = re.compile(r'(?:^|\s)(?:@\w+:\S+|!?\w+:[~=<>]?(?:"[^"]*"|\S+))')


def _words(query_text: Any) -> str:
    """The query's words alone, as a title is compared with them: its filters taken out, and the
    `=` of an exact search. A picker's query names the types it lists (`type:...`), and a title is
    never equal to that."""
    text = _FILTER_TOKEN.sub(" ", str(query_text or ""))
    return _norm(re.sub(r'(?<!\S)[+=]', "", text).replace('"', ""))


def viewer(token: Optional[str]) -> Optional[str]:
    """The `sub` the caller's token names, or None. It orders hits only; Mantle decides access."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    sub = claims.get("sub") if isinstance(claims, dict) else None
    return str(sub) if sub else None


def rank_keys(rank: Any) -> tuple:
    keys = tuple(k for k in (rank or ()) if k in KEYS) if isinstance(rank, (list, tuple)) else ()
    return keys or DEFAULT_RANK


def order(hits: Iterable[dict], query_text: str, rank: Iterable[str],
          me: Optional[str]) -> list:
    """`hits` ordered by `rank`, the id breaking a tie."""
    hits = list(hits)
    carriers: dict = {}
    for h in hits:
        for stem in set(h.get("matched") or ()):
            carriers[stem] = carriers.get(stem, 0) + 1
    q = _words(query_text)

    def title(h):
        t = _norm(h.get("title"))
        return 2 if q and t == q else 1 if q and t.startswith(q) else 0

    measure = {
        "title": title,
        "rarity": lambda h: sum(1.0 / carriers[s] for s in set(h.get("matched") or ())),
        "own": lambda h: 1 if me and h.get("created_by") == me else 0,
        "coverage": lambda h: len(set(h.get("matched") or ())),
        "recency": lambda h: str(h.get("modified_time") or ""),
    }
    keys = [measure[k] for k in rank]
    out = sorted(hits, key=lambda h: str(h.get("id") or ""))
    for key in reversed(keys):
        out.sort(key=key, reverse=True)
    return out


def recall_body(query_text: str, scope: Any, start: int) -> dict:
    """One page of Mantle recall a Search reads: what the caller may read, newest first, each hit
    with the stems it matched."""
    req = {"query_text": query_text, "sort": "recency", "size": PAGE, "from": start,
           "highlight": True}
    if scope:
        req["scope"] = scope
    return req


def settings(artifact: Optional[dict], body: dict) -> dict:
    """The run's query, size, start, scope and rank: the caller's body over the Search's context."""
    body = body or {}
    ctx = context_dict((artifact or {}).get("context")) or {}
    return {"query_text": str(body.get("query_text") or ""),
            "size": int(body.get("size") or ctx.get("size") or DEFAULT_SIZE),
            "start": int(body.get("from") or 0),
            "scope": body.get("scope") or ctx.get("scope") or None,
            "rank": rank_keys(ctx.get("rank"))}


def answer(artifact: Optional[dict], s: dict, hits: list, total: int,
           token: Optional[str]) -> dict:
    ordered = order(hits, s["query_text"], s["rank"], viewer(token))
    return {"hits": ordered[s["start"]:s["start"] + s["size"]], "total": total,
            "search_id": (artifact or {}).get("id")}


async def run(mantle: Any, artifact: Optional[dict], body: dict, token: Optional[str]) -> dict:
    """Runs the Search `artifact` for `body.query_text`."""
    s = settings(artifact, body)
    hits: list = []
    total = 0
    while len(hits) < WINDOW:
        page = await mantle.search(recall_body(s["query_text"], s["scope"], len(hits)),
                                   token=token) or {}
        batch = page.get("hits") or []
        total = int(page.get("total") or 0)
        hits.extend(batch)
        if not batch or len(hits) >= total:
            break
    return answer(artifact, s, hits, total, token)
