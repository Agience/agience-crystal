"""Push the operator catalog to Mantle at chorus startup — same pattern as type registration.

Operators are organons — the invoked instruments (``op.*`` abbreviates organon); the catalog
pushed here is the organon registry's content (OPERATOR-ARCHITECTURE §12).

Operators are artifacts (the canon): chorus defines them, Mantle stores them. Mantle is
passive — it never scans chorus; we push at boot with retry and Mantle persists. Idempotent:
upsert is keyed by operator id; `spec_hash` is stamped by the registry so an edited definition
is a different operator (zero inherited evidence).

Auth (wire-verified against a live lattice-backed Mantle): mantle's `resolve_auth` accepts the
plain platform mutual JWT (aud="mantle", principal_type="service") — but the artifacts surface
then rejects it downstream, because the service branch deliberately carries no user:
GET /artifacts/visible → 401 "Missing authorization" (list_visible requires user_id or a
bearer grant) and POST /artifacts → 401 "User identification required" (create_artifact).
The platform's own identity for request-less automation writes is the system principal
(mantle services/acting_principal.py `system_acting_context` — a principal, not a bypass), so
the push signs the existing delegation shape chorus already holds the key for:
`origin.service_identity.sign_delegation_jwt(audience="mantle", user_sub=<system principal>)`
with act.sub=chorus and host_id from the shared instance.uuid — the full identity chain
mantle's delegation branch requires.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import requests

from .registry import OperatorRegistry
from crystal.operator_schema import OPERATOR_CONTENT_TYPE, spec_hash as _spec_hash, validate_operator

log = logging.getLogger("operators.push")

# Same sentinels and meaning as `crystal.type_registration`: retry is for "not yet", not for "no".
PUSH_FAILED = -1
PUSH_REFUSED = -2

#: Rows per request while scanning. Above mantle's default of 100 to cut round trips;
#: the scan follows `has_more` regardless, so this is a batch size and never a ceiling.
_PAGE = 200



def platform_operators_id() -> Optional[str]:
    """The platform operators' collection, which Mantle seeds under the instance namespace and the
    pushed definitions live in. The platform's principal holds create on it, made by Origin as the
    operator's own grant; it is also where inline content is encrypted, under the collection's
    origin root. None without an instance namespace."""
    import uuid
    from prism.trust import service_identity as si
    ns = si.get_instance_namespace()
    return str(uuid.uuid5(ns, "platform/platform-operators")) if ns else None

# The definition fields that ride in the artifact's context JSON (everything except the
# pattern itself, which is the artifact's `content`).
# `spec_hash` is not in this list: it is derived from `offer`/`needs`/`kind`/`spec`, all of which
# are already here, so shipping it too would send the same fact twice and give the receiver a copy
# that could disagree with the definition beside it. Derive, never carry.
_DEF_FIELDS = ("id", "content_type", "state", "offer", "needs",
               "content_ref", "entry", "created_by")


class PushRefused(RuntimeError):
    """A push that cannot authenticate to Mantle, so it sends nothing."""


def _service_token() -> Optional[str]:
    """Sign the delegation JWT described in the module docstring."""
    from prism.trust import service_identity as si
    try:
        si.get_service_identity()
    except RuntimeError:
        si.init_service_identity("chorus")
    sub = si.get_system_principal_id()
    if not sub:
        raise RuntimeError("system principal unresolvable (KEYS_DIR/instance.uuid missing)")
    return si.sign_delegation_jwt(audience="mantle", user_sub=sub)


class _MantleArtifactClient:
    """The minimal mantle surface the registry needs, over Mantle's REST artifact API.

    Mantle's create model (`CreateArtifactRequest`) has no operator fields — extra body
    keys are dropped and mantle mints its own artifact id — so the wire shape is: the
    operator definition (spec_hash and created_by included) rides as the artifact's
    `context` JSON, the pattern is the artifact `content`, `name` carries the operator id,
    `content_type` is the operator content type. Upsert is client-side (POST cannot name
    an id): match existing by operator id, PATCH when spec_hash changed, no-op otherwise.
    """

    def __init__(self, base: str | None = None) -> None:
        from crystal import config

        self._base = (base or config.MANTLE_URI).rstrip("/")
        self._token: Optional[str] = None
        self._catalog_id: Optional[str] = None
        self._existing: Optional[Dict[str, Tuple[str, Dict[str, Any]]]] = None

    def _headers(self) -> Dict[str, str]:
        """The request headers, with the service token. A push with no token is refused: Mantle
        would answer it as nobody, and an operator catalogue written as nobody is not one."""
        if self._token is None:
            try:
                self._token = _service_token() or ""
            except Exception as e:  # noqa: BLE001 — every cause is the same refusal
                log.error("push refused: no service token (%s: %s)", type(e).__name__, e)
                raise PushRefused("no service token for Mantle") from e
            if not self._token:
                log.error("push refused: the service token is empty")
                raise PushRefused("no service token for Mantle")
        return {"Content-Type": "application/json", "Authorization": "Bearer %s" % self._token}

    # -- HTTP ------------------------------------------------------------------
    def _get(self, path: str, params: Optional[Dict[str, str]] = None):
        r = requests.get(self._base + path, params=params, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json()

    def _list(self, path: str, params: Optional[Dict[str, str]] = None):
        """Every row a LIST endpoint has, following pagination to exhaustion.

        `/artifacts/visible` and `/children` return `{items, total, has_more}` since
        2026-08-25 (P-6/P-7); a bare list is still read so a push pointed at an older node
        keeps working.

        `_index` is find-then-create: it builds the operator-id → existing-artifact map the
        upsert depends on, so a truncated read would leave every operator past the page
        invisible and re-create it on every push. The server default is 100 rows, so the scan
        reads every page.

        `has_more` is the terminator, never `len(items) < limit` — a page can legitimately
        come back short. An empty page with `has_more` still set would loop for ever, so
        that is a stop too: a server that cannot make progress ends the scan rather than
        hanging the boot.
        """
        rows: list = []
        offset = 0
        while True:
            page = dict(params or {})
            page.update(offset=str(offset), limit=str(_PAGE))
            body = self._get(path, page)
            if not isinstance(body, dict):
                # An older node: a bare list, and no pagination to follow.
                return body or []
            got = body.get("items", [])
            rows.extend(got)
            if not body.get("has_more") or not got:
                return rows
            offset += len(got)

    def _post(self, path: str, body: Dict[str, Any]):
        r = requests.post(self._base + path, json=body, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json() if r.content else {}

    def _patch(self, path: str, body: Dict[str, Any]):
        r = requests.patch(self._base + path, json=body, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json() if r.content else {}

    # -- wire shape ------------------------------------------------------------
    @staticmethod
    def _definition_of(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Reconstruct the operator definition from a stored artifact, or None."""
        try:
            ctx = json.loads(raw.get("context") or "")
        except (ValueError, TypeError):
            return None
        if not isinstance(ctx, dict) or not str(ctx.get("id", "")).startswith("op."):
            return None
        doc = {k: v for k, v in ctx.items() if k in _DEF_FIELDS}
        doc["content"] = raw.get("content") or ""
        return doc

    def _ensure_catalog(self) -> str:
        """The platform operators' collection the definitions are created in; never created here."""
        if self._catalog_id is None:
            self._catalog_id = platform_operators_id()
            if not self._catalog_id:
                raise RuntimeError("no instance namespace, so no platform operators' collection")
        return self._catalog_id

    def _index(self) -> Dict[str, Tuple[str, Dict[str, Any]]]:
        """operator id -> (mantle artifact id, stored definition), built once per push."""
        if self._existing is None:
            self._existing = {}
            for raw in self._list("/artifacts/visible",
                                 {"content_type": OPERATOR_CONTENT_TYPE}) or []:
                d = self._definition_of(raw)
                if d:
                    self._existing[d["id"]] = (raw["id"], d)
        return self._existing

    # -- the registry's duck-typed surface ------------------------------------
    def put_artifact(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        catalog_id = self._ensure_catalog()
        existing = self._index()
        definition = {k: doc[k] for k in _DEF_FIELDS if doc.get(k) is not None}
        body = {"container_id": catalog_id,
                "name": doc["id"],
                "content_type": OPERATOR_CONTENT_TYPE,
                "context": json.dumps(definition),
                "content": doc.get("content") or ""}
        prior = existing.get(doc["id"])
        if prior is None:
            stored = self._post("/artifacts", body)
            existing[doc["id"]] = (stored["id"], definition)
        # Computed on both sides, never read from a stored field: comparing two stored `spec_hash`
        # values would make the answer depend on whether each side happened to have one written, and
        # a value nobody wrote compares equal to another value nobody wrote. Asking the question of
        # the specs themselves is the same rule as `evolution.preserve_fitness`: no side-cars, and
        # the answer cannot depend on when a row happened to be written.
        elif _spec_hash(prior[1]) != _spec_hash(doc):
            self._patch("/artifacts/%s" % prior[0],
                        {"context": body["context"], "content": body["content"]})
            existing[doc["id"]] = (prior[0], definition)
        return dict(doc)

    def list_artifacts(self, content_type: str | None = None) -> List[Dict[str, Any]]:
        params = {"content_type": content_type} if content_type else None
        out = []
        for raw in self._list("/artifacts/visible", params) or []:
            d = self._definition_of(raw)
            out.append(d if d else raw)
        return out


def _schema_problems(op: Dict[str, Any]) -> List[str]:
    """The problems `OperatorRegistry.register` would raise for `op`, with the same defaults."""
    doc = dict(op)
    doc.setdefault("content_type", OPERATOR_CONTENT_TYPE)
    doc.setdefault("state", "live")
    return validate_operator(doc)


def _split_valid(operators: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The operators that pass the schema. The rest are named in one warning and not pushed:
    a definition that fails the schema fails it on every attempt, so it is not retried."""
    valid: List[Dict[str, Any]] = []
    tally: Counter = Counter()
    for op in operators:
        problems = _schema_problems(op)
        if problems:
            tally.update(problems)
        else:
            valid.append(op)
    rejected = len(operators) - len(valid)
    if rejected:
        log.warning("%d of %d operator definitions fail the operator schema and are not pushed: %s",
                    rejected, len(operators),
                    "; ".join("%s (%d)" % (p, n) for p, n in tally.most_common()))
    return valid


def _attempt(operators: List[Dict[str, Any]], base: str | None = None) -> Tuple[int, str]:
    """One push of schema-valid definitions: (count, "") on success, else (sentinel, the error).

    A transport error or a 5xx is Mantle not answering yet: PUSH_FAILED, retried. A 4xx is Mantle
    answering no, and a push with no service token sends nothing: PUSH_REFUSED, not retried."""
    try:
        reg = OperatorRegistry(_MantleArtifactClient(base))
        n = 0
        for op in operators:
            reg.register(op)
            n += 1
        return n, ""
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else 0
        err = "HTTP %d from %s" % (status, e.request.url if e.request is not None else "mantle")
        return (PUSH_REFUSED if 400 <= status < 500 else PUSH_FAILED), err
    except PushRefused as e:
        return PUSH_REFUSED, str(e)
    except Exception as e:
        return PUSH_FAILED, "%s: %s" % (type(e).__name__, e)


def push_operator_manifests(operators: List[Dict[str, Any]], base: str | None = None) -> int:
    """Register a list of operator definitions (the per-persona manifests, collected by the host from
    each persona binding) with Mantle. No shared catalog. Returns the count pushed, PUSH_FAILED
    (retry) or PUSH_REFUSED (do not retry)."""
    n, err = _attempt(_split_valid(operators), base)
    if err:
        log.warning("operator manifest push failed: %s", err)
    else:
        log.info("operator manifests pushed: %d operators", n)
    return n


async def register_manifests(operators: List[Dict[str, Any]], *, sleep: Any = None) -> None:
    """Boot task: push the per-persona operator manifests on the shared backoff
    (`crystal.backoff`) until Mantle answers, however long it takes to come up. A 4xx is Mantle
    answering no, and stops it. `operators` is the concatenation of every persona's own manifest;
    `sleep` is the backoff's wait, which a test replaces."""
    import asyncio

    from crystal.backoff import until_settled

    if not operators:
        log.info("no operator manifests to register (no persona declared operators)")
        return
    valid = _split_valid(operators)
    if not valid:
        return

    async def attempt() -> bool:
        n, err = await asyncio.to_thread(_attempt, valid)
        if not err:
            log.info("operator manifests registered with Mantle (%d operators)", n)
            return True
        if n == PUSH_REFUSED:
            log.warning("operator manifest registration refused by Mantle (%s); not retrying — "
                        "%d operators", err, len(valid))
            return True
        log.debug("operator manifest push failed (will retry): %s", err)
        return False

    await until_settled(attempt, sleep=sleep)
