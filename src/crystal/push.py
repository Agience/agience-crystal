"""Publish the persona tools' operator definitions to Mantle at boot.

Operators are organons, the invoked instruments (``op.*`` abbreviates organon); what is published
here is the organon registry's content (OPERATOR-ARCHITECTURE §12).

Each persona declares its tools' definitions; the host collects them and sends them all, in one
idempotent call, to `PUT /operator-definitions/{server}` under its own service identity. Mantle
stores each one system-owned, with no grant and no edge, as it stores type definitions, so a
definition changes no one's reach and the authority ledger never sees it; it persists in Mantle's
store, so a Mantle restart serves every definition before this push runs again. Mantle may still
be starting when the host is, so the push retries on the shared backoff until Mantle answers; any
4xx is Mantle answering no, named once, and not retried.
"""
from __future__ import annotations

import logging
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import requests

from .registry import OperatorRegistry
from crystal.operator_schema import OPERATOR_CONTENT_TYPE, validate_operator

log = logging.getLogger("operators.push")

# Same sentinels and meaning as `crystal.type_registration`: retry is for "not yet", not for "no".
PUSH_FAILED = -1
PUSH_REFUSED = -2

#: The server the host publishes its personas' definitions under.
SERVER = "personas"


class PushRefused(RuntimeError):
    """A push that cannot authenticate to Mantle, so it sends nothing."""


def _service_token() -> Optional[str]:
    """The host's own service token for Mantle: a peer service identifying itself, which Mantle
    takes from the persona host alone on `/operator-definitions`."""
    from prism.trust import service_identity as si
    try:
        si.get_service_identity()
    except RuntimeError:
        si.init_service_identity("chorus")
    return si.sign_service_jwt(audience="mantle")


class _MantleArtifactClient:
    """The registry's duck-typed store over Mantle's `/operator-definitions`: `put_artifact`
    gathers each validated definition, `publish` sends them all in one call, and `list_artifacts`
    reads back what Mantle holds."""

    def __init__(self, base: str | None = None) -> None:
        from crystal import config

        self._base = (base or config.MANTLE_URI).rstrip("/")
        self._token: Optional[str] = None
        self._gathered: Dict[str, Dict[str, Any]] = {}

    def _headers(self) -> Dict[str, str]:
        """The request headers, with the service token. A push with no token is refused: Mantle
        would answer it as nobody."""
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

    # -- the registry's duck-typed surface ------------------------------------
    def put_artifact(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        self._gathered[str(doc["id"])] = dict(doc)
        return dict(doc)

    def publish(self) -> Dict[str, Any]:
        """Send every gathered definition; Mantle archives one the host no longer sends."""
        r = requests.put(self._base + "/operator-definitions/" + SERVER,
                         json={"operators": list(self._gathered.values())},
                         headers=self._headers(), timeout=30)
        r.raise_for_status()
        return r.json() if r.content else {}

    def list_artifacts(self, content_type: str | None = None) -> List[Dict[str, Any]]:
        r = requests.get(self._base + "/operator-definitions", headers=self._headers(), timeout=30)
        r.raise_for_status()
        found = (r.json() or {}).get("operators") or []
        return [d for d in found
                if not content_type or d.get("content_type", OPERATOR_CONTENT_TYPE) == content_type]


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
        client = _MantleArtifactClient(base)
        reg = OperatorRegistry(client)
        n = 0
        for op in operators:
            reg.register(op)
            n += 1
        publish = getattr(client, "publish", None)
        if publish is not None:
            publish()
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
    (`crystal.backoff`) until Mantle answers, however long that takes. A 4xx is Mantle answering
    no, and stops it. `operators` is the concatenation of every persona's own manifest; `sleep` is
    the backoff's wait, which a test replaces."""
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
