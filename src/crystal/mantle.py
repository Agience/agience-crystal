"""Thin async client for the label-blind Mantle database.

The gateway reads everything it needs — type-definition artifacts, persona
records, the artifacts it dispatches over — from Mantle's API, and forwards the
caller's bearer token so Mantle enforces keyed access (the gateway never bypasses
it). Pure CRUD/search; no business logic here.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)


class MantleClient:
    def __init__(self, base_uri: str, api_key: str = "", timeout: float = 15.0) -> None:
        self._base = base_uri.rstrip("/")
        self._api_key = api_key
        self._client = httpx.AsyncClient(base_url=self._base, timeout=timeout)

    def _headers(self, token: Optional[str]) -> dict:
        """Forward the caller's bearer token. Never substitute the service credential.

        A request with no `Authorization` header — `/create` and `/artifacts/{id}/op/{op}` carry
        no auth dependency, so `_bearer(request)` returns None for one — gets no bearer here
        either, and fails with a 401 from Mantle rather than running under the gateway's own
        service identity. Every data-path call site passes `token=token` (the caller's); `ping()`
        does not go through this method.

        `_api_key` is retained for an explicit service-identity call and is not reached by
        default."""
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def ping(self) -> bool:
        """True when Mantle is up and its store is reachable.

        Keyed on `store_status`, the field Mantle's `/status` returns for its single-store
        backend (`mantle/db/backend.py`)."""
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
        slug↔UUID map, which belongs to no caller. The host's startup has already called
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

    async def get_artifact(self, artifact_id: str, *, token: Optional[str] = None,
                           hydrate: bool = False) -> Optional[dict]:
        params = {"hydrate": "true"} if hydrate else None
        r = await self._client.get(f"/artifacts/{artifact_id}", params=params,
                                   headers=self._headers(token))
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def get_artifact_tagged(self, artifact_id: str, *,
                                  token: Optional[str] = None) -> tuple[Optional[dict], Optional[str]]:
        """The artifact and the version tag (`ETag`) Mantle read it at, for a `patch(if_match=)`
        that writes only if nothing changed it since. `(None, None)` when there is none."""
        r = await self._client.get(f"/artifacts/{artifact_id}", headers=self._headers(token))
        if r.status_code == 404:
            return None, None
        r.raise_for_status()
        return r.json(), r.headers.get("ETag")

    async def my_access(self, resource_id: str, action: str,
                        *, token: Optional[str] = None) -> bool:
        """The caller's effective verdict for one action on one resource, decided by
        Mantle's audited `check_access` chokepoint (`GET /grants/my-access`).
        Raises on transport/HTTP failure — the gate that calls this fails closed."""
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
        """Every artifact of `content_type` the caller may perform `action` on
        (`GET /artifacts/visible`), read a page at a time until Mantle says there is no more."""
        out: list = []
        offset = 0
        while True:
            r = await self._client.get("/artifacts/visible",
                                       params={"content_type": content_type, "action": action,
                                               "limit": 1000, "offset": offset},
                                       headers=self._headers(token))
            r.raise_for_status()
            page = r.json()
            items = page.get("items", []) if isinstance(page, dict) else list(page or [])
            out.extend(items)
            if not (isinstance(page, dict) and page.get("has_more")) or not items:
                return out
            offset += len(items)

    async def platform_operators(self, *, token: Optional[str] = None) -> list:
        """Every operator the platform provides, the persona tool it runs, and whether the caller
        may invoke it (`GET /artifacts/platform-operators`)."""
        r = await self._client.get("/artifacts/platform-operators", headers=self._headers(token))
        r.raise_for_status()
        return (r.json() or {}).get("items") or []

    async def links(self, artifact_id: str, name: str, *, token: Optional[str] = None) -> list:
        """The artifact's typed links named `name` (with its `name.` sub-names), each shown only
        when the caller may read what it links. A link confers nothing."""
        r = await self._client.get(f"/artifacts/{artifact_id}/children",
                                   params={"links": name, "limit": 100},
                                   headers=self._headers(token))
        r.raise_for_status()
        page = r.json()
        return page.get("items", []) if isinstance(page, dict) else list(page or [])

    async def children(self, artifact_id: str, *, state: str = "live",
                       token: Optional[str] = None) -> list:
        """Every member of the container in `state` the caller may read, in the container's
        order, read a page at a time until Mantle says there is no more."""
        out: list = []
        offset = 0
        while True:
            r = await self._client.get(f"/artifacts/{artifact_id}/children",
                                       params={"state": state, "limit": 1000, "offset": offset},
                                       headers=self._headers(token))
            r.raise_for_status()
            page = r.json()
            items = page.get("items", []) if isinstance(page, dict) else list(page or [])
            out.extend(items)
            if not (isinstance(page, dict) and page.get("has_more")) or not items:
                return out
            offset += len(items)

    async def visible(self, content_type: str, *, token: Optional[str] = None) -> list:
        """Every artifact of `content_type` the caller may act on, oldest first, a page at a time
        until Mantle says there is no more. Listed without bodies (`bodies=false`): every caller
        reads names, context and actions only, and a body Mantle cannot open is not fetched."""
        out: list = []
        offset = 0
        pages = 0
        t0 = time.perf_counter()
        while True:
            r = await self._client.get("/artifacts/visible",
                                       params={"order": "created", "content_type": content_type,
                                               "limit": 1000, "offset": offset, "bodies": "false"},
                                       headers=self._headers(token))
            r.raise_for_status()
            pages += 1
            page = r.json()
            items = page.get("items", []) if isinstance(page, dict) else list(page or [])
            out.extend(items)
            if not (isinstance(page, dict) and page.get("has_more")) or not items:
                logger.info("Mantle visible %s: %d items, %d pages in %.0f ms", content_type,
                            len(out), pages, (time.perf_counter() - t0) * 1000)
                return out
            offset += len(items)

    async def search(self, body: dict, *, token: Optional[str] = None) -> dict:
        """Mantle's retrieval endpoint, reached by the dispatcher's `search` verb.

        This posted to `/search` and nothing serves that. Mantle's route is `/artifacts/recall`;
        the earlier `/artifacts/search` was deleted deliberately — 404, never a redirect, on the
        stated reasoning that *"every consumer is in-house"*. Four in-house consumers were not
        migrated and this was one of them.

        This one failed LOUDLY, which is why it is the least harmful of the four: `raise_for_status`
        turns the 404 into an exception the dispatcher surfaces. The three in chorus swallowed it —
        a dedup that always answered "unique", grounding silently skipped, a search always empty.
        """
        r = await self._client.post("/artifacts/recall", json=body, headers=self._headers(token))
        r.raise_for_status()
        return r.json()

    async def post(self, path: str, body: dict, *, token: Optional[str] = None) -> Any:
        r = await self._client.post(path, json=body, headers=self._headers(token))
        r.raise_for_status()
        return r.json()

    async def put(self, path: str, body: dict, *, token: Optional[str] = None) -> Any:
        r = await self._client.put(path, json=body, headers=self._headers(token))
        r.raise_for_status()
        return r.json()

    async def patch(self, path: str, body: dict, *, token: Optional[str] = None,
                    if_match: Optional[str] = None) -> Any:
        """PATCH `path`. With `if_match` (a version tag), Mantle writes only if the artifact is
        still at that version, and answers 412 otherwise."""
        headers = self._headers(token)
        if if_match:
            headers["If-Match"] = if_match
        r = await self._client.patch(path, json=body, headers=headers)
        r.raise_for_status()
        return r.json()

    async def delete(self, path: str, *, token: Optional[str] = None) -> Any:
        r = await self._client.delete(path, headers=self._headers(token))
        r.raise_for_status()
        return r.json() if r.content else {"deleted": True}

    async def aclose(self) -> None:
        await self._client.aclose()
