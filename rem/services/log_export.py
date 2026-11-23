"""Activity-log queries, manual entries and exports (T25). No FastAPI imports."""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.models import ActivityLog, Card, Event, Marker, Resource
from rem.schemas import ActivityLogOut
from rem.services import events as event_svc
from rem.services import log as log_svc
from rem.services.errors import ServiceError


def list_log(
    session: Session,
    event_id: int,
    *,
    card_id: int | None = None,
    resource_id: int | None = None,
    user_id: int | None = None,
) -> list[ActivityLogOut]:
    stmt = select(ActivityLog).where(ActivityLog.event_id == event_id)
    if card_id is not None:
        stmt = stmt.where(ActivityLog.card_id == card_id)
    if resource_id is not None:
        stmt = stmt.where(ActivityLog.resource_id == resource_id)
    if user_id is not None:
        stmt = stmt.where(ActivityLog.user_id == user_id)
    rows = list(session.scalars(stmt.order_by(ActivityLog.at, ActivityLog.id)))
    return log_svc.log_out(session, rows)


def add_manual_entry(
    session: Session,
    event_id: int,
    text: str,
    user_id: int | None,
    *,
    card_id: int | None = None,
    resource_id: int | None = None,
) -> ActivityLogOut:
    text = text.strip()
    if not text:
        raise ServiceError("Log entry text is required", 422)
    if card_id is not None:
        card = session.get(Card, card_id)
        if card is None or card.event_id != event_id:
            raise ServiceError("Card not found in this event", 404)
    if resource_id is not None:
        res = session.get(Resource, resource_id)
        if res is None or res.event_id != event_id:
            raise ServiceError("Resource not found in this event", 404)
    row = log_svc.add_log(
        session,
        event_id,
        text,
        user_id=user_id,
        card_id=card_id,
        resource_id=resource_id,
        auto=False,
    )
    return log_svc.log_out(session, [row])[0]


# --- exports --------------------------------------------------------------------------------


def _safe(value: object) -> str:
    """Stringify for CSV, defusing spreadsheet formula injection."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _tz(event: Event) -> ZoneInfo | dt.timezone:
    try:
        return ZoneInfo(event.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return dt.UTC


def _local(value: dt.datetime | None, tz: ZoneInfo | dt.timezone) -> str:
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _iso(value: dt.datetime | None) -> str:
    return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z") if value else ""


def _csv(header: list[str], rows: list[list[object]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    for r in rows:
        w.writerow([_safe(c) for c in r])
    return buf.getvalue()


def _names(session: Session, event_id: int) -> dict[int, str]:
    return {
        r.id: r.name for r in session.scalars(select(Resource).where(Resource.event_id == event_id))
    }


def log_csv(session: Session, event_id: int) -> str:
    event = event_svc.get_event(session, event_id)
    tz = _tz(event)
    resources = _names(session, event_id)
    rows = list_log(session, event_id)
    return _csv(
        ["time_utc", "time_local", "operator", "card_id", "resource", "auto", "text"],
        [
            [
                _iso(r.at),
                _local(r.at, tz),
                r.user_callsign,
                r.card_id,
                resources.get(r.resource_id) if r.resource_id else "",
                "auto" if r.auto else "manual",
                r.text,
            ]
            for r in rows
        ],
    )


def cards_csv(session: Session, event_id: int) -> str:
    event_svc.get_event(session, event_id)
    resources = _names(session, event_id)
    cards = list(
        session.scalars(select(Card).where(Card.event_id == event_id).order_by(Card.number))
    )
    header = [
        "number", "type", "subtype", "status", "resolution", "is_medical", "bib",
        "party_size", "requester_name", "callback_phone", "source", "description",
        "location_text", "lat", "lon", "route_id", "route_mile_m", "assigned_resource",
        "created_at", "assigned_at", "in_route_at", "completed_at",
        "recipient", "precedence", "requester_resource", "requester_marker", "snoozed_until",
    ]  # fmt: skip
    markers = {
        m.id: m.name for m in session.scalars(select(Marker).where(Marker.event_id == event_id))
    }
    rows: list[list[object]] = [
        [
            c.number,
            c.type.value,
            c.subtype,
            c.status.value,
            c.resolution.value if c.resolution else "",
            c.is_medical,
            c.bib,
            c.party_size,
            c.requester_name,
            c.callback_phone,
            c.source.value,
            c.description,
            c.location_text,
            c.lat,
            c.lon,
            c.route_id,
            c.route_mile_m,
            resources.get(c.assigned_resource_id) if c.assigned_resource_id else "",
            _iso(c.created_at),
            _iso(c.assigned_at),
            _iso(c.in_route_at),
            _iso(c.completed_at),
            c.recipient,
            c.precedence.value if c.precedence else "",
            resources.get(c.requester_resource_id) if c.requester_resource_id else "",
            markers.get(c.requester_marker_id) if c.requester_marker_id else "",
            _iso(c.snoozed_until),
        ]  # fmt: skip
        for c in cards
    ]
    return _csv(header, rows)


def card_summary(card: Card) -> str:
    """Short per-type description of a card for the ICS-214 "Related" column."""
    if card.type.value == "traffic":
        parts = ["Traffic"]
        if card.recipient:
            parts.append(f"to {card.recipient}")
        if card.requester_name:
            parts.append(f"from {card.requester_name}")
        if card.precedence and card.precedence.value != "routine":
            parts.append(f"({card.precedence.value.upper()})")
        return " ".join(parts)
    if card.type.value == "supply":
        return f"Supply for {card.requester_name}" if card.requester_name else "Supply"
    what = card.subtype or card.type.value
    return f"{what}, bib {card.bib}" if card.bib else what


_PRINT_CSS = """
body{font:13px/1.35 sans-serif;margin:1.5rem;color:#000}
h1{font-size:1.3rem;margin:0 0 .5rem}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.15rem 1rem;margin:0 0 1rem}
dt{font-weight:bold}dd{margin:0}
table{border-collapse:collapse;width:100%}
th,td{border:1px solid #666;padding:.25rem .4rem;text-align:left;vertical-align:top}
th{background:#eee}
tr{break-inside:avoid}
@media print{body{margin:0}thead{display:table-header-group}}
"""


def log_printable_html(session: Session, event_id: int, operator: str | None) -> str:
    """ICS-214-style activity log as a self-contained printable HTML page."""
    event = event_svc.get_event(session, event_id)
    tz = _tz(event)
    resources = _names(session, event_id)
    rows = list_log(session, event_id)
    esc = html.escape
    if rows:
        period = f"{_local(rows[0].at, tz)} to {_local(rows[-1].at, tz)} ({event.timezone})"
    else:
        period = "No activity recorded"

    cards = {c.id: c for c in session.scalars(select(Card).where(Card.event_id == event_id))}

    def related(r: ActivityLogOut) -> str:
        card = cards.get(r.card_id) if r.card_id else None
        parts = [
            f"card #{r.card_id}" if r.card_id else "",
            card_summary(card) if card else "",
            resources.get(r.resource_id, "") if r.resource_id else "",
        ]
        return ", ".join(p for p in parts if p)

    body = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            esc(_local(r.at, tz)),
            esc(r.user_callsign or ("system" if r.auto else "")),
            esc(related(r)),
            esc(r.text),
        )
        for r in rows
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>Activity Log (ICS 214) - {esc(event.name)}</title>"
        f"<style>{_PRINT_CSS}</style></head><body>"
        "<h1>Activity Log (ICS 214)</h1><dl>"
        f"<dt>Incident / event name</dt><dd>{esc(event.name)}</dd>"
        f"<dt>Operational period</dt><dd>{esc(period)}</dd>"
        f"<dt>Prepared by</dt><dd>{esc(operator or '')}</dd>"
        f"<dt>Prepared at</dt><dd>{esc(_local(dt.datetime.now(dt.UTC), tz))}</dd></dl>"
        "<table><thead><tr><th>Time</th><th>Operator</th><th>Related</th><th>Activity</th></tr>"
        f"</thead><tbody>{body}</tbody></table></body></html>"
    )
