"""How artifacts of one type that share a name are told apart where they are listed by name.

A type declares it in `view.tell_apart`: `{"by": "made" | "place", "unnamed": "<shown name>"}`.
The type's own declaration wins over one it inherits. Marks are worked out over every artifact of
the type the caller can reach, so they do not change with the page a client shows.

- `made`: where several share a name (ignoring case), each gets `label_at`, the least of `day`,
  `minute` or `second` of the time it was made that no other of them shares. Those still alike,
  made in the same second or with no time, get `label_n`, their place from 2 in the order made.
- `place`: where several share a name, each gets `name_shared: true`; `place_in`, the shown name
  of the artifact holding it when that one is reachable too; and `place_yours`, whether the caller
  made it, when both are known.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

Marks = Dict[str, Dict[str, Any]]


def declared(types, content_type: str) -> Optional[dict]:
    """The `view.tell_apart` the type declares or inherits, the most specific first."""
    for td in types._lineage(content_type):
        block = td.raw.get("view") if isinstance(td.raw, dict) else None
        spec = block.get("tell_apart") if isinstance(block, dict) else None
        if isinstance(spec, dict):
            return spec
    return None


def shown_name(doc: Dict[str, Any], unnamed: str = "") -> str:
    """The name a list shows: the title in context, else the name, else the type's unnamed."""
    context = doc.get("context")
    if isinstance(context, str):
        try:
            context = json.loads(context) if context else {}
        except ValueError:
            context = {}
    title = context.get("title") if isinstance(context, dict) else None
    return str(title if title is not None else doc.get("name") or "").strip() or unnamed


def _made(doc: Dict[str, Any]) -> Optional[datetime]:
    raw = str(doc.get("created_time") or "")
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _groups(docs: Sequence[Dict[str, Any]], unnamed: str) -> List[List[Dict[str, Any]]]:
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for doc in docs:
        by_name.setdefault(shown_name(doc, unnamed).casefold(), []).append(doc)
    return [group for group in by_name.values() if len(group) > 1]


def by_made(docs: Sequence[Dict[str, Any]], unnamed: str = "") -> Marks:
    marks: Marks = {}
    for group in _groups(docs, unnamed):
        made = {str(d.get("id")): _made(d) for d in group}
        days: Dict[str, int] = {}
        minutes: Dict[str, int] = {}
        for when in made.values():
            if when:
                days[f"{when:%Y-%m-%d}"] = days.get(f"{when:%Y-%m-%d}", 0) + 1
                minutes[f"{when:%Y-%m-%d %H:%M}"] = minutes.get(f"{when:%Y-%m-%d %H:%M}", 0) + 1
        shown_as: Dict[str, Tuple[Optional[str], str]] = {}
        for aid, when in made.items():
            if not when:
                shown_as[aid] = (None, "")
            elif days[f"{when:%Y-%m-%d}"] < 2:
                shown_as[aid] = ("day", f"{when:%Y-%m-%d}")
            elif minutes[f"{when:%Y-%m-%d %H:%M}"] < 2:
                shown_as[aid] = ("minute", f"{when:%Y-%m-%d %H:%M}")
            else:
                shown_as[aid] = ("second", f"{when:%Y-%m-%d %H:%M:%S}")
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        seen: Dict[Tuple[Optional[str], str], int] = {}
        for aid in sorted(made, key=lambda a: (made[a] or epoch, a)):
            at = shown_as[aid][0]
            n = seen.get(shown_as[aid], 0) + 1
            seen[shown_as[aid]] = n
            mark: Dict[str, Any] = {}
            if at:
                mark["label_at"] = at
            if n > 1:
                mark["label_n"] = n
            if mark:
                marks[aid] = mark
    return marks


def by_place(docs: Sequence[Dict[str, Any]], user_id: Optional[str], unnamed: str = "") -> Marks:
    by_id = {str(d.get("id")): d for d in docs}
    marks: Marks = {}
    for group in _groups(docs, unnamed):
        for doc in group:
            mark: Dict[str, Any] = {"name_shared": True}
            holder = by_id.get(str(doc.get("collection_id") or ""))
            if holder is not None and holder is not doc:
                mark["place_in"] = shown_name(holder, unnamed)
            if user_id and doc.get("created_by"):
                mark["place_yours"] = str(doc.get("created_by")) == str(user_id)
            marks[str(doc.get("id"))] = mark
    return marks


def marks_for(types, content_type: str, docs: Sequence[Dict[str, Any]],
              user_id: Optional[str]) -> Marks:
    """`{id: marks}` for the artifacts in `docs` that need any, as `content_type` declares."""
    spec = declared(types, content_type)
    if not spec:
        return {}
    unnamed = str(spec.get("unnamed") or "")
    if spec.get("by") == "made":
        return by_made(docs, unnamed)
    if spec.get("by") == "place":
        return by_place(docs, user_id, unnamed)
    return {}
