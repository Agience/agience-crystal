"""Notices: what a workflow rule or a reminder told a person, in their Inbox (Pharos
design/reminders.md, 'Done, snooze and open').

- `done`: the notice is closed, and the artifact it is about records `last_done` (the time and who)
  when the person may update it. With no Update on it, only the notice closes. No per-type code: a
  checklist item is an artifact of its own and records it the same way.
- `snooze`: the notice is put away until `until`; its type's workflow brings it back open then.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException

from crystal.titles import context_dict


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


async def _notice(mantle: Any, notice_id: str, token: Optional[str]) -> dict:
    notice = await mantle.get_artifact(notice_id, token=token)
    if notice is None:
        raise HTTPException(status_code=404, detail="Notice not found")
    return notice


async def done(mantle: Any, notice_id: str, token: Optional[str]) -> dict:
    """Closes the notice; the artifact it is about records `last_done` when the caller may update it.
    Answers `{done, recorded}`."""
    notice = await _notice(mantle, notice_id, token)
    ctx = context_dict(notice.get("context")) or {}
    recorded = False
    about = str(ctx.get("about") or "")
    target = await mantle.get_artifact(about, token=token) if about else None
    if target is not None and "update" in (target.get("allowed_actions") or []):
        tctx = context_dict(target.get("context")) or {}
        tctx["last_done"] = {"at": _now(), "by": notice.get("created_by") or ""}
        await mantle.update(about, {"context": tctx}, token=token)
        recorded = True
    await mantle.update(notice_id, {"context": {**ctx, "status": "done"}}, token=token)
    return {"done": notice_id, "recorded": recorded}


async def snooze(mantle: Any, notice_id: str, body: dict, token: Optional[str]) -> dict:
    """Puts the notice away until `body["until"]`, an ISO time with its offset."""
    until = str((body or {}).get("until") or "")
    try:
        at = datetime.fromisoformat(until.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="until is an ISO 8601 time") from None
    if at.tzinfo is None:
        raise HTTPException(status_code=422, detail="until names its offset")
    notice = await _notice(mantle, notice_id, token)
    ctx = context_dict(notice.get("context")) or {}
    await mantle.update(notice_id, {"context": {**ctx, "status": "snoozed", "snoozed_until": until}}, token=token)
    return {"snoozed": notice_id, "until": until}
