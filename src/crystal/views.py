"""A container's view: which of its members show, in what order, and the counts its chips carry.

The rules are the types'. Each type may declare a `view` block in its definition, read along its
lineage (its own first, then what it inherits, ending at the root `*/*`):

- `apart`: {key: {"label": ..., "always": bool, "when": predicate}}: what sets a member apart from
  the ordinary list (archived, closed). A member shows by default when nothing sets it apart; a
  chosen set of keys shows exactly the members set apart by that set.
- `kind`: [{"match": regex, "kind": name}]: the first rule matching a member's content type names
  its kind (`$1` is the rule's first group); `kind_default` names one nothing matches.
- `sorts`: {name: {"by": [path, ...], "order": "asc"|"desc", "text": bool}}: a sort with no `by`
  keeps the container's own order.
- `sections` (read from the root): how the shown members that another member produced stand
  aside from the main list. `derived` is a predicate naming such a member; `owner` follows
  {"follow": path, "depth": n} from it to the member that produced it, and gathers those under one
  section titled by `title` (`{title}` is the owner's first of `title_from`, else `untitled`);
  `groups` [{"key", "label", "when"}] take the derived members no shown owner holds, by the first
  group whose predicate holds; `counted` is a predicate naming the members whose derived members
  are counted per owner.
- `locks`: [{"actions": [name, ...], "when": predicate}]: the actions a member's type withholds
  while the predicate holds (while its content is still arriving, say). Every block along the
  lineage adds its own.

A view's choices may also filter and order by field: `where` is a predicate a member must meet to
show, and `order` is a list of sorts, each {"by": [path, ...], "order": "asc"|"desc", "text": bool},
the first deciding and each next one breaking its ties (priority, then age). `order` wins over a
named `sort`. `top` names an action: the answer's `top` is then the first shown member the caller
holds that action on (the next item a worker may take), or null.

A predicate is {"field": path, "equals" | "in" | "matches" | "reaches": ...}, optionally {"line": regex} to
read the first line of the field matching it (its first group, trimmed); or {"all" | "any": [...]}
or {"not": predicate}. `reaches` names a second path: it holds when both are numbers and the
field's is at least the other's. A path is dotted from the member (`state`, `context.state`, `content`).

Crystal runs this; Mantle stores and lists, and the web app shows what comes back.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional

from crystal.type_registry import TypeRegistry

DEFAULT_SORT = "recent"


def _context(item: dict) -> dict:
    ctx = item.get("context")
    if isinstance(ctx, str):
        try:
            ctx = json.loads(ctx)
        except ValueError:
            return {}
    return ctx if isinstance(ctx, dict) else {}


def _get(item: dict, path: str) -> Any:
    parts = (path or "").split(".")
    cur: Any = {**item, "context": _context(item)}
    for p in parts:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def holds(pred: Any, item: dict) -> bool:
    """Whether `item` meets the predicate."""
    if not isinstance(pred, dict):
        return False
    if "all" in pred:
        return all(holds(p, item) for p in pred["all"] or [])
    if "any" in pred:
        return any(holds(p, item) for p in pred["any"] or [])
    if "not" in pred:
        return not holds(pred["not"], item)
    value = _get(item, str(pred.get("field") or ""))
    if "line" in pred:
        m = re.search(str(pred["line"]), value if isinstance(value, str) else "", re.M)
        if not m:
            return False
        value = (m.group(1) if m.groups() else m.group(0)).strip()
    if "equals" in pred:
        return value == pred["equals"]
    if "in" in pred:
        return value in (pred["in"] or [])
    if "matches" in pred:
        return isinstance(value, str) and re.search(str(pred["matches"]), value) is not None
    if "reaches" in pred:
        bound = _get(item, str(pred["reaches"] or ""))
        numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (value, bound))
        return numbers and value >= bound
    return False


def _content_type(item: dict) -> str:
    return str(_context(item).get("content_type") or item.get("content_type") or "")


class Rules:
    """The view rules the registry's types declare, read per content type."""

    def __init__(self, types: TypeRegistry) -> None:
        self.types = types
        self._apart: Dict[str, Dict[str, dict]] = {}

    def _blocks(self, content_type: str) -> List[dict]:
        out = []
        for td in self.types._lineage(content_type):
            block = td.raw.get("view") if isinstance(td.raw, dict) else None
            if isinstance(block, dict):
                out.append(block)
        return out

    def apart(self, content_type: str) -> Dict[str, dict]:
        """{key: declaration} for a content type, its own declaration of a key winning."""
        ct = content_type.lower()
        if ct not in self._apart:
            keys: Dict[str, dict] = {}
            for block in reversed(self._blocks(ct)):
                for key, spec in (block.get("apart") or {}).items():
                    if isinstance(spec, dict):
                        keys[key] = spec
            self._apart[ct] = keys
        return self._apart[ct]

    def locks(self, content_type: str, item: dict) -> List[str]:
        """The actions `item`'s type withholds from it now, in declared order."""
        out: List[str] = []
        for block in self._blocks(content_type.lower()):
            for lock in block.get("locks") or []:
                if isinstance(lock, dict) and holds(lock.get("when"), item):
                    out.extend(a for a in lock.get("actions") or [] if a not in out)
        return out

    def root(self) -> List[dict]:
        return self._blocks("*/*")

    def kind(self, content_type: str) -> str:
        for block in self._blocks(content_type):
            for rule in block.get("kind") or []:
                m = re.search(str(rule.get("match") or "$^"), content_type) if content_type else None
                if m:
                    name = str(rule.get("kind") or "")
                    return re.sub(r"\$(\d)", lambda g: m.group(int(g.group(1))) or "", name)
            if "kind_default" in block:
                return str(block["kind_default"])
        return "unknown"

    def unnamed(self) -> str:
        """The kind a member gets when no rule names it; it is never offered as a choice."""
        for block in self.root():
            if "kind_default" in block:
                return str(block["kind_default"])
        return "unknown"

    def sorts(self) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for block in reversed(self.root()):
            out.update(block.get("sorts") or {})
        return out


def _key(item: dict) -> str:
    return str(item.get("root_id") or item.get("id") or "")


def _sorted(items: List[dict], spec: Optional[dict]) -> List[dict]:
    by = (spec or {}).get("by") or []
    if not by:
        return list(items)

    def value(item: dict) -> Any:
        for path in by:
            v = _get(item, path)
            if v not in (None, ""):
                return str(v).lower() if spec.get("text") else str(v)
        return ""

    present = [i for i in items if value(i) != ""]
    absent = [i for i in items if value(i) == ""]
    present.sort(key=value, reverse=spec.get("order") == "desc")
    return present + absent


def _ordered(items: List[dict], specs: List[dict]) -> List[dict]:
    """`items` by each sort of `specs` in turn: the first decides, each next one breaks its ties."""
    out = list(items)
    for spec in reversed([s for s in specs if isinstance(s, dict)]):
        out = _sorted(out, spec)
    return out


def _sections(spec: dict, shown: List[dict], every: List[dict]) -> dict:
    """The shown members split into the main list and the sections `spec` declares, and how many
    derived members each counted owner has."""
    derived = spec.get("derived")
    owner = spec.get("owner") or {}
    follow = str(owner.get("follow") or "")
    depth = int(owner.get("depth") or 8)

    def owner_of(item: dict, by_id: Dict[str, dict]) -> Optional[dict]:
        visited = set()
        current: Optional[dict] = item
        for _ in range(depth):
            if current is None:
                return None
            nxt = _get(current, follow) if follow else None
            if not nxt:
                return current if str(current.get("id")) != str(item.get("id")) else None
            nxt = str(nxt)
            if nxt in visited:
                return None
            visited.add(nxt)
            current = by_id.get(nxt)
        return None

    def title(item: dict) -> str:
        for path in owner.get("title_from") or []:
            v = _get(item, path)
            if v not in (None, "") and str(v).strip():
                return str(v).strip()
        return str(owner.get("untitled") or "")

    by_id = {str(i.get("id")): i for i in shown}
    primary: List[str] = []
    owned: Dict[str, dict] = {}
    grouped: Dict[str, dict] = {}
    groups = [g for g in spec.get("groups") or [] if isinstance(g, dict)]
    for item in shown:
        if not holds(derived, item):
            primary.append(_key(item))
            continue
        o = owner_of(item, by_id)
        if o is not None:
            sid = f"owner:{o.get('id')}"
            section = owned.setdefault(sid, {"id": sid, "title": str(owner.get("title") or "{title}")
                                             .replace("{title}", title(o)), "keys": []})
            section["keys"].append(_key(item))
            continue
        group = next((g for g in groups if holds(g.get("when"), item)), None)
        if group is None:
            primary.append(_key(item))
            continue
        gid = str(group.get("key"))
        grouped.setdefault(gid, {"id": gid, "title": str(group.get("label") or gid), "keys": []})["keys"].append(_key(item))

    counted = [i for i in every if holds(spec.get("counted"), i)] if "counted" in spec else list(every)
    all_by_id = {str(i.get("id")): i for i in counted}
    counts: Dict[str, int] = {}
    for item in counted:
        if holds(derived, item):
            o = owner_of(item, all_by_id)
            if o is not None and o.get("id"):
                counts[str(o["id"])] = counts.get(str(o["id"]), 0) + 1
    return {"primary": primary, "sections": [*owned.values(), *grouped.values()], "owned": counts}


def evaluate(rules: Rules, members: Iterable[dict], choices: dict, *, container_id: str = "") -> dict:
    """The members that show under `choices`, in order, with the chips' and kinds' counts.

    `choices`: `apart` (the chosen keys), `kinds` (show only these), `hidden_kinds` (never these),
    `where` (a predicate each shown member meets), `sort` (a declared sort's name) or `order` (a
    list of sorts)."""
    chosen = set(choices.get("apart") or [])
    only = set(choices.get("kinds") or [])
    hidden = set(choices.get("hidden_kinds") or [])

    seen = set()
    rows = []
    for item in members:
        key = _key(item)
        if not key or key in seen or (container_id and container_id in (key, str(item.get("id") or ""))):
            continue
        seen.add(key)
        ct = _content_type(item)
        declared = rules.apart(ct)
        rows.append((item, rules.kind(ct), {k for k, spec in declared.items() if holds(spec.get("when"), item)}))

    labels: Dict[str, dict] = {}
    for block in reversed(rules.root()):
        for k, spec in (block.get("apart") or {}).items():
            labels[k] = spec
    for item, _, _ in rows:
        for k, spec in rules.apart(_content_type(item)).items():
            labels.setdefault(k, spec)
    counts: Dict[str, int] = {}
    for _, _, apart in rows:
        for k in apart:
            counts[k] = counts.get(k, 0) + 1

    kinds: Dict[str, int] = {}
    for _, kind, apart in rows:
        if apart == chosen and kind != rules.unnamed():
            kinds[kind] = kinds.get(kind, 0) + 1

    where = choices.get("where")
    shown = [item for item, kind, apart in rows
             if apart == chosen and kind not in hidden and (not only or kind in only)
             and (not where or holds(where, item))]
    sorts = rules.sorts()
    order = choices.get("order")
    if isinstance(order, list) and order:
        shown = _ordered(shown, order)
    else:
        shown = _sorted(shown, sorts.get(str(choices.get("sort") or DEFAULT_SORT)))

    chips = [{"key": k, "label": str(spec.get("label") or k), "count": counts.get(k, 0)}
             for k, spec in labels.items() if spec.get("always") or counts.get(k, 0)]
    section_spec: dict = {}
    for block in reversed(rules.root()):
        section_spec.update(block.get("sections") or {})
    return {
        "artifacts": shown,
        **_sections(section_spec, shown, [item for item, _, _ in rows]),
        "chips": chips,
        "kinds": [{"key": k, "count": n} for k, n in sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))],
        "kind_of": {_key(item): kind for item, kind, _ in rows},
        "locked": {_key(item): locks for item, _, _ in rows
                   if (locks := rules.locks(_content_type(item), item))},
        "sorts": [name for name in sorts],
    }


async def run(mantle: Any, types: TypeRegistry, container_id: str, body: dict, token: Optional[str]) -> dict:
    """The container's view for the caller: its live and archived members, as the caller may read
    them, under the types' rules and the caller's choices.

    A caller that has read the members with its own token passes them as `members`, and the rules
    run on those: a member's sealed context opens only to the person, so a read on Crystal's
    narrowed delegation would miss the fields the rules test (a Backlog item's state). The result
    is a display of what the caller sent. The passed members are never stored, cached or logged.
    A caller that passes none gets the members as Crystal reads them."""
    body = dict(body or {})
    members = body.pop("members", None)
    if isinstance(members, list):
        items = [m for m in members if isinstance(m, dict)]
    else:
        live = await mantle.children(container_id, token=token)
        archived = await mantle.children(container_id, state="archived", token=token)
        items = [*live, *archived]
    choices = dict(body.get("params") or body)
    choices.pop("members", None)
    top = str(choices.pop("top", "") or "")
    out = evaluate(Rules(types), items, choices, container_id=container_id)
    if top:
        out["top"] = await _first_held(mantle, out["artifacts"], top, token)
    return out


async def _first_held(mantle: Any, shown: List[dict], action: str, token: Optional[str]) -> Optional[dict]:
    """The first of `shown` the caller holds `action` on, in order, or None."""
    for item in shown:
        if await mantle.my_access(_key(item), action, token=token):
            return item
    return None
