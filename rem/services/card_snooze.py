"""Card snooze: "remind me about this card in N minutes". No FastAPI imports.

* ``snooze`` sets ``snoozed_until`` (UTC) and ``snoozed_by``. The card keeps its status and
  column; the board dims it, sorts it to the bottom and stops age-highlighting it.
* ``unsnooze`` clears it right away.
* ``expire_due`` clears every snooze whose time is up. The scheduler in :mod:`rem.snooze` calls
  it about once a second from the app lifespan, so a card wakes up even when the operator who
  snoozed it has closed the browser. Each expiry publishes ``card.upsert`` and a
  ``card.timeline`` entry of kind ``snooze_expired`` (the board chimes on that).
* A status change clears the snooze too (``rem.services.cards._set_status``).

Each of the three writes a timeline entry and an activity-log row (through ``services/log.py``,
via the cards recorder).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.db import utcnow
from rem.models import Card, Event
from rem.schemas import CardSnoozeIn
from rem.services import cards as card_svc
from rem.services.errors import ServiceError
from rem_shared.enums import CardEventKind, CardStatus

PRESET_MINUTES = (5, 10, 15, 30)
MAX_SNOOZE = timedelta(hours=24)


def is_snoozed(card: Card, now: datetime | None = None) -> bool:
    return card.snoozed_until is not None and card.snoozed_until > (now or utcnow())


def _clock(session: Session, card: Card, at: datetime) -> str:
    """HH:MM in the event's timezone, for log lines."""
    event = session.get(Event, card.event_id)
    try:
        tz = ZoneInfo(event.timezone) if event else UTC
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    return at.astimezone(tz).strftime("%H:%M")


def snooze(
    session: Session,
    card_id: int,
    data: CardSnoozeIn,
    user_id: int | None,
    *,
    actor: str | None = None,
    now: datetime | None = None,
) -> card_svc.CardChange:
    """Snooze (or re-snooze) a card for ``data.minutes`` or until ``data.until``."""
    now = now or utcnow()
    card = card_svc._lock_card(session, card_id)
    label = card_svc._label(card)
    if card.status == CardStatus.COMPLETE:
        raise ServiceError(f"{label} is complete; there is nothing to snooze")
    if data.until is not None:
        until = data.until.astimezone(UTC)
    else:
        until = now + timedelta(minutes=data.minutes or 0)
    until = until.replace(microsecond=0)
    if until <= now:
        raise ServiceError("The snooze time must be in the future", 422)
    if until - now > MAX_SNOOZE:
        raise ServiceError("A card can be snoozed for at most 24 hours", 422)
    rec = card_svc._Recorder(session, card, user_id, actor)
    previous = card.snoozed_until if is_snoozed(card, now) else None
    card.snoozed_until = until
    card.snoozed_by = user_id
    minutes = max(1, round((until - now).total_seconds() / 60))
    rec.event(
        CardEventKind.SNOOZED,
        {"until": until, "minutes": minutes, "previous_until": previous},
    )
    rec.log(f"{label} snoozed {minutes} min (until {_clock(session, card, until)}){rec.by}")
    return rec.finish()


def unsnooze(
    session: Session,
    card_id: int,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> card_svc.CardChange:
    """Wake a card now. A card that isn't snoozed is left alone (no entries)."""
    card = card_svc._lock_card(session, card_id)
    rec = card_svc._Recorder(session, card, user_id, actor)
    if card.snoozed_until is None:
        return rec.finish()
    until = card.snoozed_until
    card.snoozed_until = None
    card.snoozed_by = None
    rec.event(CardEventKind.UNSNOOZED, {"until": until})
    rec.log(f"{card_svc._label(card)} unsnoozed{rec.by}")
    return rec.finish()


def expire_due(session: Session, now: datetime | None = None) -> list[int]:
    """Clear every snooze that is due (``snoozed_until <= now``). Returns the woken card ids.

    Runs as the system (no user). Re-checks each card under the write lock, so a snooze that was
    extended or cleared in the meantime is left alone."""
    now = now or utcnow()
    due = list(
        session.scalars(
            select(Card.id)
            .where(Card.snoozed_until.is_not(None), Card.snoozed_until <= now)
            .order_by(Card.snoozed_until, Card.id)
        )
    )
    woken = []
    for card_id in due:
        card = card_svc._lock_card(session, card_id)
        if card.snoozed_until is None or card.snoozed_until > now:
            continue
        rec = card_svc._Recorder(session, card, None, None)
        until, by = card.snoozed_until, card.snoozed_by
        by_name = card_svc._callsigns(session, [by]).get(by) if by is not None else None
        card.snoozed_until = None
        card.snoozed_by = None
        rec.event(CardEventKind.SNOOZE_EXPIRED, {"until": until, "snoozed_by": by_name})
        who = f" (snoozed by {by_name})" if by_name else ""
        rec.log(f"{card_svc._label(card)} snooze ended{who}")
        rec.finish()
        woken.append(card.id)
    return woken
