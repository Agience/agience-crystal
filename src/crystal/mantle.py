"""Thin async client for Mantle's core, the store at `/core` that holds every artifact.

The gateway reads and writes everything it needs there: type-definition artifacts, the artifacts
it dispatches over, the records its operations keep. It forwards the caller's bearer token, so
Mantle enforces keyed access; the gateway never bypasses it. Pure reads and writes, no business
logic.

The core answers nodes. Every read here answers Crystal's artifact dict instead (`as_artifact`):
its id is its root id, its context a JSON string, its title its name, its times ISO-8601 and its
version a quoted tag. Callers read and write that one shape.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

#: The most members one children page carries; the core answers at most this many.
_CHILDREN_PAGE = 200
#: The most hits one core search answers.
_SEARCH_MAX = 100
#: The create keys the core carries; any other key a caller sends is logged and not sent.
_CREATE_KEYS = frozenset({"content_type", "context", "content", "name", "description",
                          "container_id", "before_id"})
#: The update keys the core carries.
_UPDATE_KEYS = frozenset({"context", "content", "name", "description"})


def _iso(seconds: Any) -> Optional[str]:
    if seconds is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(seconds)))


def context_object(value: Any) -> dict:
    """`value` as a context object: a dict as is, a JSON object string parsed, anything else {}.
    A string that is not a JSON object is refused with 422, as the core refuses it."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail="context is a JSON object")
        return parsed
    return {}


def as_artifact(node: dict) -> dict:
    """A core node in Crystal's artifact shape, as Mantle's own adapter answers it. A node listed
    with a link keeps its `relationship` and `direction`; a create that issued a token keeps
    `issued`."""
    ctx = node.get("context") or {}
    if not isinstance(ctx, dict):
        ctx = context_object(ctx)
    content = node.get("content")
    title, description = ctx.get("title"), ctx.get("description")
    out = {
        "id": node["id"], "root_id": node["id"], "collection_id": None,
        "state": node.get("state") or "live",
        "content": "" if content is None else content if isinstance(content, str)
        else json.dumps(content),
        "context": json.dumps(ctx),
        "created_time": _iso(node.get("created_at")),
        "modified_time": _iso(node.get("updated_at")),
        "name": title if isinstance(title, str) else None,
        "description": description if isinstance(description, str) else None,
        "content_type": node.get("content_type"),
        "allowed_actions": node.get("allowed_actions"),
        "created_by": node.get("created_by") or None,
        "version": f'"{node["version"]}"' if node.get("version") is not None else None,
    }
    for key in ("relationship", "direction", "issued"):
        if key in node:
            out[key] = node[key]
    return out


def _quoted(tag: str) -> str:
    return tag if tag.startswith('"') else f'"{tag}"'


class MantleClient:
    def __init__(self, base_uri: str, api_key: str = "", timeout: float = 15.0) -> None:
        self._base = base_uri.rstrip("/")
        self._api_key = api_key
        self._client = httpx.AsyncClient(base_url=self._base, timeout=timeout)

    def _headers(self, token: Optional[str]) -> dict:
        """Forward the caller's bearer token. Never substitute the service credential.

        A request with no `Authorization` header (`/create` and `/artifacts/{id}/op/{op}` carry
        no auth dependency, so `_bearer(request)` returns None for one) gets no bearer here
        either, and fails with a 401 from Mantle rather than running under the gateway's own
        service identity. Every data-path call site passes `token=token` (the caller's); `ping()`
        does not go through this method.

        `_api_key` is kept for an explicit service-identity call and is not reached by default."""
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def ping(self) -> bool:
        """True when Mantle is up and its store is reachable, keyed on the `store_status` field
        Mantle's `/status` answers."""
        try:
            r = await self._client.get("/status")
            return r.status_code == 200 and bool(r.json().get("store_status"))
        except Exception:
            logger.debug("Mantle ping failed", exc_info=True)
            return False

    async def personas(self) -> list[dict]:
        """Mantle's persona registry (`GET /internal/personas`): `[{"slug", "client_id",
        "artifact_id"}, ...]`, or `[]` when Mantle could not be read.

        The one read made under Crystal's own service identity: the registry is the deployment's
        slug-to-UUID map, which belongs to no caller. The host's startup has already called
        `init_service_identity`."""
        from prism.trust import service_identity
        try:
            token = service_identity.sign_service_jwt(audience="mantle")
            r = await self._client.get("/internal/personas", headers=self._headers(token))
        except Exception:                                             # noqa: BLE001
            logger.warning("Mantle unreachable during the persona registry read", exc_info=True)
            return []
        if r.status_code != 200:
            logger.warning("Mantle /internal/personas returned %d", r.status_code)
            return []
        try:
            return list(r.json().get("personas") or [])
        except ValueError:
            return []

    # -- reads ------------------------------------------------------------------------------------

    async def _node(self, artifact_id: str, token: Optional[str],
                    *, absent_ok: bool = True) -> Optional[dict]:
        r = await self._client.get(f"/core/nodes/{artifact_id}", headers=self._headers(token))
        if r.status_code == 404 and absent_ok:
            return None
        r.raise_for_status()
        return r.json()

    async def get_artifact(self, artifact_id: str, *, token: Optional[str] = None,
                           hydrate: bool = False) -> Optional[dict]:
        """The artifact (`GET /core/nodes/{id}`), or None when it is absent or the caller does not
        reach it. `hydrate` is accepted and has no effect: a core read answers the whole node."""
        node = await self._node(artifact_id, token)
        return as_artifact(node) if node is not None else None

    async def get_artifact_tagged(self, artifact_id: str, *,
                                  token: Optional[str] = None) -> tuple[Optional[dict], Optional[str]]:
        """The artifact and the version it was read at, for an `update(if_match=)` that writes
        only if nothing changed it since. `(None, None)` when there is none."""
        node = await self._node(artifact_id, token)
        if node is None:
            return None, None
        return as_artifact(node), str(node.get("version") or "") or None

    async def my_access(self, resource_id: str, action: str,
                        *, token: Optional[str] = None) -> bool:
        """The caller's effective verdict for one action on one resource, decided by
        Mantle's audited `check_access` chokepoint (`GET /grants/my-access`).
        Raises on transport/HTTP failure: the gate that calls this fails closed."""
        r = await self._client.get("/grants/my-access",
                                   params={"resource_id": resource_id, "action": action},
                                   headers=self._headers(token))
        r.raise_for_status()
        return bool(r.json().get("allowed"))

    async def grant(self, grant_id: str, *, token: Optional[str] = None) -> Optional[dict]:
        """One grant row, as Mantle shows it to its grantee, its granter or the resource's
        admin (`GET /grants/{id}`); None when the caller is none of those."""
        r = await self._client.get(f"/grants/{grant_id}", headers=self._headers(token))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def listed(self, content_type: str, *, action: str = "read",
                     token: Optional[str] = None) -> list:
        """Every live artifact of `content_type` the caller may perform `action` on
        (`GET /core/visible`)."""
        r = await self._client.get("/core/visible",
                                   params={"content_type": content_type, "action": action},
                                   headers=self._headers(token))
        r.raise_for_status()
        return [as_artifact(n) for n in (r.json() or {}).get("items") or []]

    async def visible(self, content_type: str, *, token: Optional[str] = None) -> list:
        """Every live artifact of `content_type` the caller may read, oldest first."""
        t0 = time.perf_counter()
        out = await self.listed(content_type, action="read", token=token)
        out.sort(key=lambda a: (a.get("created_time") or "", a.get("id") or ""))
        logger.info("Mantle visible %s: %d items in %.0f ms", content_type, len(out),
                    (time.perf_counter() - t0) * 1000)
        return out

    async def roots(self, content_type: str, *, token: Optional[str] = None) -> list:
        """The live artifacts of `content_type` the caller holds a grant on whole, oldest first
        (`GET /core/roots`): what it made at the top level, and what was given to it whole."""
        r = await self._client.get("/core/roots", params={"content_type": content_type},
                                   headers=self._headers(token))
        r.raise_for_status()
        return [as_artifact(n) for n in (r.json() or {}).get("items") or []]

    async def platform_operators(self, *, token: Optional[str] = None) -> list:
        """Every operator the platform provides, the persona tool it runs, and whether the caller
        may invoke it (`GET /artifacts/platform-operators`; the core has no such listing)."""
        r = await self._client.get("/artifacts/platform-operators", headers=self._headers(token))
        r.raise_for_status()
        return (r.json() or {}).get("items") or []

    async def links(self, artifact_id: str, name: str, *, token: Optional[str] = None) -> list:
        """The artifacts this one links out to under `name` or one of its `name.` sub-names
        (every link when `name` is `*`), each with its `relationship`, and each shown only when
        the caller may read it. A link confers nothing."""
        r = await self._client.get(f"/core/nodes/{artifact_id}/links",
                                   params={"direction": "out"}, headers=self._headers(token))
        r.raise_for_status()
        out = []
        for node in (r.json() or {}).get("items") or []:
            rel = str(node.get("relationship") or "")
            if name == "*" or rel == name or rel.startswith(name + "."):
                out.append(as_artifact(node))
        return out

    async def holders(self, artifact_id: str, *, token: Optional[str] = None) -> list:
        """The live containers holding the artifact that the caller reads
        (`POST /core/memberships`, a read when it names no change)."""
        r = await self._client.post("/core/memberships", json={"artifact_ids": [artifact_id]},
                                    headers=self._headers(token))
        r.raise_for_status()
        items = (r.json() or {}).get("items") or []
        return [str(c) for c in (items[0].get("container_ids") or [] if items else [])]

    async def children(self, artifact_id: str, *, state: str = "live",
                       token: Optional[str] = None) -> list:
        """Every member of the container in `state` (`live` or `archived`) the caller may read,
        in the container's order, read a page at a time until the core names no next page."""
        out: list = []
        after = ""
        while True:
            r = await self._client.get(f"/core/nodes/{artifact_id}/children",
                                       params={"after": after, "limit": _CHILDREN_PAGE,
                                               "state": state},
                                       headers=self._headers(token))
            r.raise_for_status()
            page = r.json() or {}
            out.extend(as_artifact(n) for n in page.get("items") or [])
            after = page.get("next")
            if not after:
                return out

    async def search(self, body: dict, *, token: Optional[str] = None) -> dict:
        """The core's search (`GET /core/search`) for `body["query_text"]`, answered in recall's
        shape: `hits` best covered first, each with its `title` and `modified_time`, and the
        artifacts themselves. `size` (default 20) and `from` choose the page; the core answers
        at most 100 hits. A recall's filters, scope and highlighting have no core counterpart and
        are not applied."""
        body = body or {}
        text = str(body.get("query_text") or body.get("query") or "")
        start = max(0, int(body.get("from_", body.get("from", 0)) or 0))
        size = max(1, int(body.get("size") or 20))
        limit = max(1, min(start + size, _SEARCH_MAX))
        found: list = []
        if text.strip():
            r = await self._client.get("/core/search", params={"q": text, "limit": limit},
                                       headers=self._headers(token))
            r.raise_for_status()
            found = ((r.json() or {}).get("items") or [])[start:start + size]
        artifacts = [as_artifact(n) for n in found]
        hits = [{"id": n["id"], "root_id": n["id"], "version_id": n["id"],
                 "score": float(n.get("covers") or 0), "title": a["name"],
                 "modified_time": a["modified_time"], "content_type": a["content_type"],
                 "created_by": a["created_by"]}
                for n, a in zip(found, artifacts)]
        return {"hits": hits, "total": len(hits), "query_text": text, "ordering": "coverage",
                "applied_filters": [], "corrections": [], "from_": start, "size": len(hits),
                "artifacts": artifacts}

    # -- writes -----------------------------------------------------------------------------------

    async def create(self, body: dict, *, token: Optional[str] = None) -> dict:
        """A new artifact (`POST /core/nodes`) from an artifact-shaped `body`: `content_type`
        (text/markdown when absent), `context` (an object or its JSON string), `content`, `name`
        and `description` (the context's `title` and `description` when it names none), and
        `container_id` with `before_id` to make it inside that container, just before that member.
        With no container it is a new top-level artifact the caller owns."""
        body = dict(body or {})
        ignored = sorted(set(body) - _CREATE_KEYS)
        if ignored:
            logger.warning("Mantle create carries no %s; not sent", ", ".join(ignored))
        ctx = context_object(body.get("context"))
        for key, into in (("name", "title"), ("description", "description")):
            if body.get(key) is not None and into not in ctx:
                ctx[into] = body[key]
        payload = {"content_type": body.get("content_type") or "text/markdown", "context": ctx,
                   "content": body.get("content"), "parent": body.get("container_id") or None}
        if body.get("before_id"):
            payload["before"] = body["before_id"]
        r = await self._client.post("/core/nodes", json=payload, headers=self._headers(token))
        r.raise_for_status()
        return as_artifact(r.json())

    async def create_once(self, body: dict, identity: str, *,
                          token: Optional[str] = None) -> dict:
        """The caller's one top-level artifact of `body`'s type that `identity` names, made from
        `body` when it has none. Its context records `identity`; one the caller holds and does not
        administer is someone else's and is not taken. Found, a `body` context is written over its
        context, so a second write updates rather than duplicates."""
        content_type = str(body.get("content_type") or "text/markdown")
        for item in await self.roots(content_type, token=token):
            ctx = context_object(item.get("context"))
            if ctx.get("identity") == identity and "admin" in (item.get("allowed_actions") or []):
                given = context_object(body.get("context"))
                if all(ctx.get(k) == v for k, v in given.items()):
                    return item
                return await self.update(item["id"], {"context": {**ctx, **given}}, token=token)
        ctx = {**context_object(body.get("context")), "identity": identity}
        return await self.create({**body, "context": ctx}, token=token)

    async def link(self, artifact_id: str, relationship: str, target_id: str, *,
                   token: Optional[str] = None) -> dict:
        """Link `artifact_id` to `target_id` as `relationship` (`POST /core/nodes/{id}/links`).
        A link confers nothing."""
        r = await self._client.post(f"/core/nodes/{artifact_id}/links",
                                    json={"relationship": relationship, "target": target_id},
                                    headers=self._headers(token))
        r.raise_for_status()
        return as_artifact(r.json())

    async def place(self, container_id: str, artifact_id: str, *, before: Optional[str] = None,
                    token: Optional[str] = None) -> dict:
        """Hold an existing artifact in `container_id` as well, last or just before `before`
        (`POST /core/nodes/{container}/children`)."""
        payload: dict = {"node": artifact_id}
        if before:
            payload["before"] = before
        r = await self._client.post(f"/core/nodes/{container_id}/children", json=payload,
                                    headers=self._headers(token))
        r.raise_for_status()
        return as_artifact(r.json())

    async def update(self, artifact_id: str, body: dict, *, token: Optional[str] = None,
                     if_match: Optional[str] = None) -> dict:
        """Write `body`'s `context` (an object or its JSON string; it replaces the context) and
        `content` to the artifact (`PUT /core/nodes/{id}`). A `name` or `description` with no
        context is written into the artifact's current context as its title or description.
        With `if_match` (a version), Mantle writes only if the artifact is still at that version,
        and answers 412 otherwise."""
        body = dict(body or {})
        ignored = sorted(set(body) - _UPDATE_KEYS)
        if ignored:
            logger.warning("Mantle update carries no %s; not sent", ", ".join(ignored))
        named = {into: body[key] for key, into in (("name", "title"), ("description", "description"))
                 if body.get(key) is not None}
        payload: dict = {}
        if body.get("context") is not None:
            ctx = context_object(body["context"])
            for into, value in named.items():
                ctx.setdefault(into, value)
            payload["context"] = ctx
        elif named:
            node = await self._node(artifact_id, token, absent_ok=False) or {}
            payload["context"] = {**context_object(node.get("context")), **named}
        if "content" in body:
            payload["content"] = body["content"]
        headers = self._headers(token)
        if if_match:
            headers["If-Match"] = _quoted(if_match)
        r = await self._client.put(f"/core/nodes/{artifact_id}", json=payload, headers=headers)
        r.raise_for_status()
        return as_artifact(r.json())

    async def trash(self, artifact_id: str, *, token: Optional[str] = None) -> dict:
        """Put the artifact in Trash (`POST /core/nodes/{id}/trash`); it reads as archived."""
        r = await self._client.post(f"/core/nodes/{artifact_id}/trash",
                                    headers=self._headers(token))
        r.raise_for_status()
        return as_artifact(r.json())

    async def delete_artifact(self, artifact_id: str, *, token: Optional[str] = None) -> dict:
        """Erase the artifact (`DELETE /core/nodes/{id}`): `{"deleted": [ids]}`."""
        r = await self._client.delete(f"/core/nodes/{artifact_id}", headers=self._headers(token))
        r.raise_for_status()
        return r.json() if r.content else {"deleted": [artifact_id]}

    async def unlink(self, artifact_id: str, relationship: str, *,
                     token: Optional[str] = None) -> dict:
        """Remove every link the artifact holds under `relationship`
        (`DELETE /core/nodes/{id}/links/{relationship}`)."""
        r = await self._client.delete(f"/core/nodes/{artifact_id}/links/{relationship}",
                                      headers=self._headers(token))
        r.raise_for_status()
        return r.json() if r.content else {"id": artifact_id, "relationship": relationship}

    async def put(self, path: str, body: dict, *, token: Optional[str] = None) -> Any:
        """PUT `body` to a Mantle route outside the core, such as `/type-definitions/{server}`."""
        r = await self._client.put(path, json=body, headers=self._headers(token))
        r.raise_for_status()
        return r.json()

    async def aclose(self) -> None:
        await self._client.aclose()
