"""Event management (no FastAPI imports)."""

from __future__ import annotations

import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import realtime
from rem.models import Event, User
from rem.schemas import EventCreate, EventOut, EventSettings, EventSettingsUpdate, EventUpdate
from rem.services import log as log_svc
from rem_shared.enums import EventStatus


class EventError(ValueError):
    """Business-rule violation; ``status`` is a suggested HTTP status."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def new_portal_token() -> str:
    return secrets.token_urlsafe(16)  # 22 url-safe chars


def check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise EventError(f"unknown timezone: {name}", 422) from e
    return name


def to_out(event: Event) -> EventOut:
    return EventOut(
        id=event.id,
        name=event.name,
        date=event.date,
        timezone=event.timezone,
        status=event.status,
        units=event.units,
        portal_token=event.portal_token,
        portal_open=event.portal_open,
        net_control_phone=event.net_control_phone,
        settings=EventSettings.model_validate(event.settings_json or {}),
    )


def _publish(session: Session, event: Event) -> None:
    realtime.publish_on_commit(
        session, {"type": "event.updated", "event_id": event.id, "data": to_out(event)}
    )


def _log_action(session: Session, event: Event, action: str, user_id: int | None) -> None:
    user = session.get(User, user_id) if user_id is not None else None
    actor = f" by {user.callsign}" if user else ""
    log_svc.add_log(session, event.id, f"Event {action}{actor}", user_id=user_id)


def _merged_settings(current: dict | None, patch: EventSettingsUpdate | None) -> dict:
    changes = patch.model_dump(exclude_none=True) if patch else {}
    return EventSettings.model_validate({**(current or {}), **changes}).model_dump()


def list_events(session: Session) -> list[Event]:
    return list(session.scalars(select(Event).order_by(Event.date.desc(), Event.id.desc())))


def get_event(session: Session, event_id: int) -> Event:
    event = session.get(Event, event_id)
    if event is None:
        raise EventError("Event not found", 404)
    return event


def get_active(session: Session) -> Event | None:
    return session.scalar(select(Event).where(Event.status == EventStatus.ACTIVE).limit(1))


def create_event(session: Session, data: EventCreate) -> Event:
    event = Event(
        name=data.name.strip(),
        date=data.date,
        timezone=check_timezone(data.timezone),
        units=data.units,
        net_control_phone=data.net_control_phone,
        portal_open=data.portal_open,
        portal_token=new_portal_token(),
        status=EventStatus.DRAFT,
        settings_json=_merged_settings(None, data.settings),
    )
    session.add(event)
    session.flush()
    _publish(session, event)
    return event


def update_event(
    session: Session, event_id: int, data: EventUpdate, user_id: int | None = None
) -> Event:
    event = get_event(session, event_id)
    was_test = bool((event.settings_json or {}).get("portal_test_mode", False))
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        event.name = data.name.strip()
    if "date" in fields:
        event.date = data.date
    if "timezone" in fields and data.timezone is not None:
        event.timezone = check_timezone(data.timezone)
    if "units" in fields and data.units is not None:
        event.units = data.units
    if "net_control_phone" in fields:
        event.net_control_phone = data.net_control_phone
    if "portal_open" in fields and data.portal_open is not None:
        event.portal_open = data.portal_open
    if data.settings is not None:
        event.settings_json = _merged_settings(event.settings_json, data.settings)
    now_test = bool((event.settings_json or {}).get("portal_test_mode", False))
    session.flush()
    if now_test != was_test:
        user = session.get(User, user_id) if user_id is not None else None
        actor = f" by {user.callsign}" if user else ""
        state = "on" if now_test else "off"
        log_svc.add_log(session, event.id, f"Portal test mode {state}{actor}", user_id=user_id)
    _publish(session, event)
    return event


def activate_event(session: Session, event_id: int, user_id: int | None = None) -> Event:
    """Make ``event_id`` the only active event. The previous one returns to draft (not archived)."""
    event = get_event(session, event_id)
    if event.status == EventStatus.ARCHIVED:
        raise EventError("Archived events cannot be activated")
    others = list(
        session.scalars(
            select(Event).where(Event.status == EventStatus.ACTIVE, Event.id != event.id)
        )
    )
    for other in others:
        other.status = EventStatus.DRAFT
        other.portal_open = False  # a deactivated event must not keep accepting submissions
    event.status = EventStatus.ACTIVE
    session.flush()
    for other in others:
        _log_action(session, other, "deactivated", user_id)
    _log_action(session, event, "activated", user_id)
    for other in others:
        _publish(session, other)
    _publish(session, event)
    return event


def archive_event(session: Session, event_id: int, user_id: int | None = None) -> Event:
    event = get_event(session, event_id)
    event.status = EventStatus.ARCHIVED
    event.portal_open = False
    session.flush()
    _log_action(session, event, "archived", user_id)
    _publish(session, event)
    return event


def regenerate_portal_token(session: Session, event_id: int) -> Event:
    event = get_event(session, event_id)
    event.portal_token = new_portal_token()
    session.flush()
    _publish(session, event)
    return event


def delete_event(session: Session, event_id: int) -> None:
    event = get_event(session, event_id)
    if event.status == EventStatus.ACTIVE:
        raise EventError("Cannot delete the active event")
    session.delete(event)
    session.flush()
