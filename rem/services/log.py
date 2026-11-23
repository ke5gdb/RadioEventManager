"""The one place activity-log rows are written (OPEN_QUESTIONS Q5).

``add_log`` writes an ``activity_log`` row and queues a ``log.append`` realtime message that is
published after the session's transaction commits (dropped on rollback). Every service that
writes log rows must go through it, so the live log never misses an entry.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from rem import realtime
from rem.models import ActivityLog, User
from rem.schemas import ActivityLogOut


def _callsigns(session: Session, ids: Iterable[int | None]) -> dict[int, str]:
    wanted = {i for i in ids if i is not None}
    if not wanted:
        return {}
    users = session.query(User).filter(User.id.in_(wanted)).all()
    return {u.id: u.callsign for u in users}


def log_out(session: Session, rows: list[ActivityLog]) -> list[ActivityLogOut]:
    names = _callsigns(session, (r.user_id for r in rows))
    return [
        ActivityLogOut(
            id=r.id,
            event_id=r.event_id,
            at=r.at,
            user_id=r.user_id,
            user_callsign=names.get(r.user_id) if r.user_id is not None else None,
            text=r.text,
            card_id=r.card_id,
            resource_id=r.resource_id,
            auto=r.auto,
        )
        for r in rows
    ]


def add_log(
    session: Session,
    event_id: int,
    text: str,
    *,
    user_id: int | None = None,
    card_id: int | None = None,
    resource_id: int | None = None,
    auto: bool = True,
) -> ActivityLog:
    """Write one activity-log row and publish ``log.append`` after commit."""
    row = ActivityLog(
        event_id=event_id,
        user_id=user_id,
        text=text,
        card_id=card_id,
        resource_id=resource_id,
        auto=auto,
    )
    session.add(row)
    session.flush()
    for out in log_out(session, [row]):
        realtime.publish_on_commit(
            session, {"type": "log.append", "event_id": event_id, "data": out}
        )
    return row
