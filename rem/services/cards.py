"""Action-item cards (T15). No FastAPI imports.

Rules (ARCHITECTURE §1 "Board", "Card closure", "SAG capacity"; TASKS T15):

* Status order is requested → assigned → in_route → complete. Any forward move is allowed, and a
  backward move of exactly one step (to undo a mistake). Moving to ``complete`` needs a
  ``resolution``; moving back out of ``complete`` clears it. Moving back to ``requested``
  unassigns the resource ("requested" means "waiting for a resource").
* ``assigned_at`` / ``in_route_at`` / ``completed_at`` are set on the *first* entry to each status
  and never overwritten. ``status_changed_at`` tracks the latest change (board aging).
* Assigning a resource while ``requested`` moves the card to ``assigned``.
* ``ride.*`` cards' ``party_size`` counts against the assigned SAG's ``seats_total``. Going over
  is allowed; the result carries a warning instead.
* Every change writes ``card_events`` + ``activity_log`` rows and publishes (after commit)
  ``card.upsert``, ``card.timeline``, ``log.append``, and ``resource.upsert`` for every resource
  whose seat usage or assigned-card list changed.

Concurrency: each mutation first issues an ``UPDATE`` on the card row. With SQLite that takes the
database write lock before anything is read, so concurrent operators serialize and each decision
(e.g. "is this move one step back?") is made on the latest committed state.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic_core import to_jsonable_python
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from rem import realtime
from rem.db import utcnow
from rem.models import Card, CardEvent, Event, Marker, Resource, Route, User
from rem.schemas import (
    CandidateOut,
    CardCreate,
    CardEventOut,
    CardOut,
    CardResult,
    CardUpdate,
    LocationIn,
)
from rem.services import events as event_svc
from rem.services import geometry as geo
from rem.services import log as log_svc
from rem.services import resources as resource_svc
from rem.services import routes as route_svc
from rem.services.errors import ServiceError
from rem_shared.enums import (
    CardEventKind,
    CardStatus,
    CardSubtype,
    CardType,
    EventStatus,
    Precedence,
    Resolution,
    ResourceStatus,
    ResourceType,
)

STATUS_ORDER = [CardStatus.REQUESTED, CardStatus.ASSIGNED, CardStatus.IN_ROUTE, CardStatus.COMPLETE]
_RANK = {s: i for i, s in enumerate(STATUS_ORDER)}
_FIRST_ENTRY_FIELD = {
    CardStatus.ASSIGNED: "assigned_at",
    CardStatus.IN_ROUTE: "in_route_at",
    CardStatus.COMPLETE: "completed_at",
}
_STATUS_LABEL = {
    CardStatus.REQUESTED: "Requested",
    CardStatus.ASSIGNED: "Assigned",
    CardStatus.IN_ROUTE: "In Route",
    CardStatus.COMPLETE: "Complete",
}
_SUBTYPES = {s.value for s in CardSubtype}
# Plain fields CardUpdate may change (location is handled separately).
_EDIT_FIELDS = (
    "type",
    "subtype",
    "is_medical",
    "priority",
    "bib",
    "party_size",
    "requester_name",
    "callback_phone",
    "source",
    "description",
    "recipient",
    "precedence",
    "requester_resource_id",
    "requester_marker_id",
)
_NOT_NULL_FIELDS = {"type", "is_medical", "priority", "party_size", "source"}
# Per-type fields (ARCHITECTURE §4 "Card types"). A field listed here applies only to the given
# types: sending a value for it on another type is rejected (422), and changing a card's type
# clears it. ``party_size`` is "empty" at its default of 1.
_TYPE_ONLY: dict[str, tuple[CardType, ...]] = {
    "subtype": (CardType.SAG,),
    "bib": (CardType.SAG,),
    "party_size": (CardType.SAG,),
    "recipient": (CardType.TRAFFIC,),
    "precedence": (CardType.TRAFFIC,),
    "requester_resource_id": (CardType.SUPPLY,),
    "requester_marker_id": (CardType.SUPPLY,),
}
# Shared contact fields some types don't show: dropped (not rejected) on the other types.
_SOFT_FIELDS: dict[str, tuple[CardType, ...]] = {
    # traffic "From", supply "Requester", SAG "Requested by" (portal: who filled in the form,
    # may not be the rider of the bib; the callback phone is theirs)
    "requester_name": (CardType.TRAFFIC, CardType.SUPPLY, CardType.SAG),
    "callback_phone": (CardType.SAG, CardType.SUPPLY, CardType.OTHER),
}
_EMPTY: dict[str, Any] = {"party_size": 1}
_TYPE_LABEL = {
    CardType.SAG: "SAG",
    CardType.SUPPLY: "supply",
    CardType.TRAFFIC: "traffic",
    CardType.OTHER: "other",
}


def allocate_card_number(session: Session, event_id: int) -> int:
    """Return the next per-event card number.

    Uses a single atomic ``UPDATE ... RETURNING`` on the event row. In SQLite this takes the
    database write lock inside the caller's transaction, so concurrent writers serialize
    (waiting up to busy_timeout) and can never be handed the same number. The number is only
    consumed if the caller's transaction commits.
    """
    number = session.execute(
        update(Event)
        .where(Event.id == event_id)
        .values(next_card_number=Event.next_card_number + 1)
        .returning(Event.next_card_number - 1)
    ).scalar_one_or_none()
    if number is None:
        raise ValueError(f"event {event_id} does not exist")
    return number


# --- results & output -----------------------------------------------------------------------


@dataclass
class CardChange:
    """What a mutation returns: the card plus advisories for the operator."""

    card: Card
    warnings: list[str] = field(default_factory=list)
    candidates: list[CandidateOut] = field(default_factory=list)


def is_ride(subtype: str | None) -> bool:
    return bool(subtype) and subtype.startswith("ride.")


def urgency_rank(card: Card) -> int:
    """Sort rank within a column: 0 = medical or Emergency traffic (top), 1 = Priority traffic,
    2 = everything else. The board (board.js ``urgencyRank``) and the driver feed use it."""
    if card.is_medical or card.precedence == Precedence.EMERGENCY:
        return 0
    if card.precedence == Precedence.PRIORITY:
        return 1
    return 2


def list_out(session: Session, cards: list[Card]) -> list[CardOut]:
    if not cards:
        return []
    event_ids = {c.event_id for c in cards}
    units = dict(
        session.execute(select(Event.id, Event.units).where(Event.id.in_(event_ids))).all()
    )
    route_ids = {c.route_id for c in cards if c.route_id is not None}
    routes = (
        dict(session.execute(select(Route.id, Route.name).where(Route.id.in_(route_ids))).all())
        if route_ids
        else {}
    )
    res_ids = {c.assigned_resource_id for c in cards if c.assigned_resource_id is not None}
    resources = (
        dict(
            session.execute(
                select(Resource.id, Resource.name).where(Resource.id.in_(res_ids))
            ).all()
        )
        if res_ids
        else {}
    )
    snoozers = _callsigns(session, (c.snoozed_by for c in cards))
    return [
        CardOut(
            id=c.id,
            event_id=c.event_id,
            number=c.number,
            type=c.type,
            subtype=c.subtype,
            status=c.status,
            resolution=c.resolution,
            is_medical=c.is_medical,
            priority=c.priority,
            bib=c.bib,
            party_size=c.party_size,
            requester_name=c.requester_name,
            callback_phone=c.callback_phone,
            source=c.source,
            description=c.description,
            lat=c.lat,
            lon=c.lon,
            route_id=c.route_id,
            route_name=routes.get(c.route_id) if c.route_id is not None else None,
            route_mile_m=c.route_mile_m,
            route_mile=(
                geo.to_units(c.route_mile_m, units[c.event_id])
                if c.route_mile_m is not None
                else None
            ),
            marker_id=c.marker_id,
            location_text=c.location_text,
            assigned_resource_id=c.assigned_resource_id,
            assigned_resource_name=(
                resources.get(c.assigned_resource_id)
                if c.assigned_resource_id is not None
                else None
            ),
            created_by=c.created_by,
            created_at=c.created_at,
            assigned_at=c.assigned_at,
            in_route_at=c.in_route_at,
            completed_at=c.completed_at,
            status_changed_at=c.status_changed_at or c.created_at,
            updated_at=c.updated_at,
            portal_submission_id=c.portal_submission_id,
            recipient=c.recipient,
            precedence=c.precedence,
            requester_resource_id=c.requester_resource_id,
            requester_marker_id=c.requester_marker_id,
            snoozed_until=c.snoozed_until,
            snoozed_by=c.snoozed_by,
            snoozed_by_callsign=snoozers.get(c.snoozed_by) if c.snoozed_by is not None else None,
        )
        for c in cards
    ]


def card_out(session: Session, card: Card) -> CardOut:
    return list_out(session, [card])[0]


def result_out(session: Session, change: CardChange) -> CardResult:
    return CardResult(
        **card_out(session, change.card).model_dump(),
        warnings=change.warnings,
        candidates=change.candidates,
    )


def _callsigns(session: Session, user_ids: Iterable[int | None]) -> dict[int, str]:
    ids = {u for u in user_ids if u is not None}
    if not ids:
        return {}
    return dict(session.execute(select(User.id, User.callsign).where(User.id.in_(ids))).all())


def timeline_out(session: Session, entries: list[CardEvent]) -> list[CardEventOut]:
    names = _callsigns(session, (e.user_id for e in entries))
    return [
        CardEventOut(
            id=e.id,
            card_id=e.card_id,
            at=e.at,
            user_id=e.user_id,
            user_callsign=names.get(e.user_id) if e.user_id is not None else None,
            kind=e.kind,
            data=e.data_json or {},
        )
        for e in entries
    ]


# --- the mutation recorder ------------------------------------------------------------------


class _Recorder:
    """Collects one mutation's card_events + activity_log rows and seat-usage changes, then
    publishes everything (after commit) in :meth:`finish`."""

    def __init__(
        self, session: Session, card: Card, user_id: int | None, actor: str | None
    ) -> None:
        self.session = session
        self.card = card
        self.user_id = user_id
        if actor is None and user_id is not None:
            actor = _callsigns(session, [user_id]).get(user_id)
        self.actor = actor
        self.entries: list[CardEvent] = []
        self.warnings: list[str] = []
        self.candidates: list[CandidateOut] = []
        self._extra_rids: set[int] = set()
        self._usage_before = self._usage(self._touched())

    @property
    def by(self) -> str:
        if not self.actor:
            return ""
        # An actor phrased "via ..." (driver link, T24) is used as is: "via driver link (SAG 3)".
        return f" {self.actor}" if self.actor.startswith("via ") else f" by {self.actor}"

    def _touched(self) -> set[int]:
        rid = self.card.assigned_resource_id
        return ({rid} if rid is not None else set()) | self._extra_rids

    def _usage(self, rids: set[int]) -> dict[int, tuple[int, list[int]]]:
        return resource_svc.card_usage(self.session, sorted(rids))

    def touch_resource(self, rid: int | None) -> None:
        """Note a resource the mutation may affect (call *before* changing the assignment)."""
        if rid is not None and rid not in self._usage_before:
            self._usage_before.update(self._usage({rid}))
            self._extra_rids.add(rid)

    def event(self, kind: CardEventKind, data: dict[str, Any] | None = None) -> None:
        if self.user_id is None and self.actor:
            # Non-user actors (portal, driver link) have no callsign; keep who it was (T24).
            data = {**(data or {}), "by": self.actor}
        entry = CardEvent(
            card_id=self.card.id,
            user_id=self.user_id,
            kind=kind,
            data_json=to_jsonable_python(data or {}),
        )
        self.session.add(entry)
        self.entries.append(entry)

    def log(self, text: str, resource_id: int | None = None) -> None:
        log_svc.add_log(
            self.session,
            self.card.event_id,
            text,
            user_id=self.user_id,
            card_id=self.card.id,
            resource_id=resource_id,
        )

    def finish(self) -> CardChange:
        session, card = self.session, self.card
        session.flush()
        if not self.entries:  # nothing changed
            return CardChange(card, self.warnings, self.candidates)
        rids = set(self._usage_before) | self._touched()
        after = self._usage(rids)
        changed = [rid for rid in sorted(rids) if after[rid] != self._usage_before.get(rid)]
        for rid in changed:
            resource = session.get(Resource, rid)
            if resource is None:
                continue
            seats_used = after[rid][0]
            if (
                resource.type == ResourceType.SAG
                and resource.seats_total is not None
                and seats_used > resource.seats_total
                and seats_used > self._usage_before.get(rid, (0, []))[0]
            ):
                self.warnings.append(
                    f"{resource.name} over capacity: {seats_used}/{resource.seats_total} seats"
                )
        if self.warnings:
            # Keep the warning in the card's history too; operators look there afterwards.
            self.entries[-1].data_json = {**self.entries[-1].data_json, "warnings": self.warnings}
        session.flush()

        eid = card.event_id
        realtime.publish_on_commit(
            session, {"type": "card.upsert", "event_id": eid, "data": card_out(session, card)}
        )
        for entry in timeline_out(session, self.entries):
            data = {"card_id": card.id, "entry": entry}
            realtime.publish_on_commit(
                session, {"type": "card.timeline", "event_id": eid, "data": data}
            )
        for rid in changed:
            resource = session.get(Resource, rid)
            if resource is not None:
                resource_svc.publish_resource(session, resource)
        return CardChange(card, self.warnings, self.candidates)


# --- lookups ----------------------------------------------------------------------------------


def get_card(session: Session, card_id: int) -> Card:
    card = session.get(Card, card_id)
    if card is None:
        raise ServiceError("Card not found", 404)
    return card


def _lock_card(session: Session, card_id: int) -> Card:
    """Take the write lock (see module docstring), then load the latest committed card."""
    hit = session.execute(
        update(Card)
        .where(Card.id == card_id)
        .values(updated_at=Card.updated_at)  # no-op write: only the lock matters
        .execution_options(synchronize_session=False)
    ).rowcount
    if not hit:
        raise ServiceError("Card not found", 404)
    return session.get(Card, card_id, populate_existing=True)  # type: ignore[return-value]


def list_cards(
    session: Session,
    event_id: int,
    *,
    statuses: list[CardStatus] | None = None,
    types: list[str] | None = None,
    resource_id: int | None = None,
) -> list[Card]:
    stmt = select(Card).where(Card.event_id == event_id)
    if statuses:
        stmt = stmt.where(Card.status.in_(statuses))
    if types:
        stmt = stmt.where(Card.type.in_(types))
    if resource_id is not None:
        stmt = stmt.where(Card.assigned_resource_id == resource_id)
    return list(session.scalars(stmt.order_by(Card.number)))


def timeline(session: Session, card_id: int) -> list[CardEventOut]:
    get_card(session, card_id)
    stmt = select(CardEvent).where(CardEvent.card_id == card_id).order_by(CardEvent.id)
    entries = list(session.scalars(stmt))
    return timeline_out(session, entries)


# --- validation helpers -----------------------------------------------------------------------


def _check_subtype(card_type: CardType | str, subtype: str | None) -> None:
    """Subtypes exist only on SAG cards (OPEN_QUESTIONS Q2). Other types use ``description``."""
    if subtype is None:
        return
    if card_type != CardType.SAG:
        raise ServiceError(f"subtype applies only to SAG cards, not {card_type} cards", 422)
    if subtype not in _SUBTYPES:
        raise ServiceError(
            f"unknown subtype {subtype!r}; expected one of {', '.join(sorted(_SUBTYPES))}", 422
        )


def _apply_type_rules(card_type: CardType, values: dict[str, Any], sent: set[str]) -> None:
    """Validate and normalize the per-type fields in ``values`` (in place) for ``card_type``.

    A type-only field (``_TYPE_ONLY``) the caller *sent* with a value on another type is a 422;
    one that wasn't sent (e.g. left over from the card's previous type) is cleared. Shared contact
    fields the type doesn't use (``_SOFT_FIELDS``) are dropped. Traffic defaults to Routine."""
    card_type = CardType(card_type)
    for name, types in _TYPE_ONLY.items():
        if card_type in types:
            continue
        empty = _EMPTY.get(name)
        if name in sent and values.get(name) not in (None, empty):
            if name == "subtype":
                _check_subtype(card_type, values[name])  # raises the long-standing message
            allowed = "/".join(_TYPE_LABEL[t] for t in types)
            raise ServiceError(
                f"{name} applies only to {allowed} cards, not {_TYPE_LABEL[card_type]} cards", 422
            )
        values[name] = empty
    for name, types in _SOFT_FIELDS.items():
        if card_type not in types:
            values[name] = None
    if card_type == CardType.TRAFFIC and values.get("precedence") is None:
        values["precedence"] = Precedence.ROUTINE
    if values.get("requester_resource_id") is not None and values.get("requester_marker_id"):
        raise ServiceError("Pick the requester from a resource or a marker, not both", 422)
    _check_subtype(card_type, values.get("subtype"))


def _requester(
    session: Session, event_id: int, values: dict[str, Any]
) -> tuple[str | None, LocationIn | None]:
    """Supply requester link -> (its name, the location it fills). Validates the event."""
    rid, mid = values.get("requester_resource_id"), values.get("requester_marker_id")
    if rid is not None:
        res = session.get(Resource, rid)
        if res is None or res.event_id != event_id:
            raise ServiceError("Requester resource not found", 404)
        loc = LocationIn(lat=res.last_lat, lon=res.last_lon) if res.last_lat is not None else None
        return res.name, loc
    if mid is not None:
        marker = session.get(Marker, mid)
        if marker is None or marker.event_id != event_id:
            raise ServiceError("Requester marker not found", 404)
        return marker.name, LocationIn(marker_id=marker.id)
    return None, None


def _short(text: str | None, n: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _what(card: Card) -> str:
    """What a card is, for log lines: "ride.medical, bib 12", "traffic to Race Director"..."""
    if card.type == CardType.TRAFFIC:
        parts = ["traffic"]
        if card.recipient:
            parts.append(f"to {card.recipient}")
        if card.requester_name:
            parts.append(f"from {card.requester_name}")
        return " ".join(parts)
    if card.type == CardType.SUPPLY:
        who = f" for {card.requester_name}" if card.requester_name else ""
        item = f": {_short(card.description)}" if card.description else ""
        return f"supply{who}{item}"
    what = card.subtype or card.type.value
    return f"{what}, bib {card.bib}" if card.bib else what


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _label(card: Card) -> str:
    return f"#{card.number}"


def _fmt_mile(meters: float, units) -> str:
    return f"{geo.to_units(meters, units):.1f}"


# --- location -------------------------------------------------------------------------------


def _resolve_location(
    session: Session, event: Event, loc: LocationIn
) -> tuple[dict[str, Any], list[CandidateOut]]:
    """LocationIn -> (card column values, candidates the operator must choose from)."""
    lat, lon = loc.lat, loc.lon
    if (lat is None) != (lon is None):
        raise ServiceError("lat and lon go together", 422)
    if loc.mile is not None and loc.route_mile_m is not None:
        raise ServiceError("give mile or route_mile_m, not both", 422)
    dist_given = loc.mile is not None or loc.route_mile_m is not None
    if dist_given != (loc.route_id is not None):
        raise ServiceError("route_id and a mile (or route_mile_m) go together", 422)

    marker_id = loc.marker_id
    if marker_id is not None:
        marker = session.get(Marker, marker_id)
        if marker is None or marker.event_id != event.id:
            raise ServiceError("Marker not found", 404)
        if lat is None:
            lat, lon = marker.lat, marker.lon

    route_id: int | None = None
    mile_m: float | None = None
    candidates: list[CandidateOut] = []
    if loc.route_id is not None:
        route = route_svc.get_route(session, loc.route_id)
        if route.event_id != event.id:
            raise ServiceError("Route belongs to a different event", 422)
        if loc.route_mile_m is not None:
            wanted = loc.route_mile_m
        else:
            wanted = geo.from_units(loc.mile, event.units)
        mile_m = max(0.0, min(wanted, route.length_m))
        route_id = route.id
        if lat is None:
            lat, lon = geo.point_at(
                geo.RouteGeom(route.id, route.geometry_json, route.cum_dist_m_json), mile_m
            )
    elif lat is not None:
        found = route_svc.locate(session, lat, lon, event.id)
        if len(found) == 1:
            route_id, mile_m = found[0].route_id, found[0].distance_m
        elif len(found) > 1:
            candidates = found

    values = {
        "lat": lat,
        "lon": lon,
        "route_id": route_id,
        "route_mile_m": mile_m,
        "marker_id": marker_id,
        "location_text": _clean(loc.location_text),
    }
    return values, candidates


def _describe_location(session: Session, event: Event, v: dict[str, Any], n_cand: int) -> str:
    parts = []
    if v["route_id"] is not None:
        route = session.get(Route, v["route_id"])
        parts.append(
            f"{route.name if route else 'route'} {event.units.value} "
            f"{_fmt_mile(v['route_mile_m'], event.units)}"
        )
    elif v["lat"] is not None:
        parts.append(f"{v['lat']:.5f}, {v['lon']:.5f}")
        if n_cand:
            parts.append(f"({n_cand} route passes nearby)")
    if v["marker_id"] is not None:
        marker = session.get(Marker, v["marker_id"])
        if marker is not None:
            parts.append(f"at {marker.name}")
    if v["location_text"]:
        parts.append(f'"{v["location_text"]}"')
    return " ".join(parts) or "cleared"


def _apply_location(rec: _Recorder, event: Event, loc: LocationIn) -> None:
    card = rec.card
    values, candidates = _resolve_location(rec.session, event, loc)
    current = {k: getattr(card, k) for k in values}
    rec.candidates = candidates
    if current == values:
        return
    for k, v in values.items():
        setattr(card, k, v)
    rec.event(
        CardEventKind.LOCATED,
        {**values, "candidates": [c.model_dump() for c in candidates]},
    )
    where = _describe_location(rec.session, event, values, len(candidates))
    rec.log(f"{_label(card)} location: {where}{rec.by}")


# --- mutations --------------------------------------------------------------------------------


def create_card(
    session: Session,
    data: CardCreate,
    user_id: int | None,
    *,
    actor: str | None = None,
    portal_submission_id: str | None = None,
) -> CardChange:
    """Create a card in ``requested``. ``actor`` labels non-user creators (e.g. "portal")."""
    event_id = resource_svc.resolve_event_id(session, data.event_id)
    event = event_svc.get_event(session, event_id)
    if event.status == EventStatus.ARCHIVED:
        raise ServiceError("Event is archived")
    fields = {name: getattr(data, name) for name in _EDIT_FIELDS}
    fields = {k: _clean(v) if type(v) is str else v for k, v in fields.items()}  # not enums
    _apply_type_rules(data.type, fields, data.model_fields_set)
    req_name, req_loc = _requester(session, event_id, fields)
    if req_name and not fields["requester_name"]:
        fields["requester_name"] = req_name
    number = allocate_card_number(session, event_id)  # also takes the write lock
    now = utcnow()
    card = Card(
        event_id=event_id,
        number=number,
        type=data.type,
        subtype=fields["subtype"],
        status=CardStatus.REQUESTED,
        is_medical=data.is_medical or fields["subtype"] == CardSubtype.RIDE_MEDICAL,
        priority=data.priority,
        bib=fields["bib"],
        party_size=fields["party_size"],
        requester_name=fields["requester_name"],
        callback_phone=fields["callback_phone"],
        source=data.source,
        description=fields["description"],
        recipient=fields["recipient"],
        precedence=fields["precedence"],
        requester_resource_id=fields["requester_resource_id"],
        requester_marker_id=fields["requester_marker_id"],
        created_by=user_id,
        created_at=now,
        status_changed_at=now,
        updated_at=now,
        portal_submission_id=portal_submission_id,
    )
    session.add(card)
    session.flush()
    rec = _Recorder(session, card, user_id, actor)
    created: dict[str, Any] = {
        "type": card.type,
        "subtype": card.subtype,
        "source": card.source,
        "bib": card.bib,
        "party_size": card.party_size,
        "is_medical": card.is_medical,
    }
    for name in ("recipient", "precedence", "requester_name"):
        if getattr(card, name) is not None:
            created[name] = getattr(card, name)
    rec.event(CardEventKind.CREATED, created)
    flags = " MEDICAL" if card.is_medical else ""
    if card.precedence in (Precedence.PRIORITY, Precedence.EMERGENCY):
        flags += f" {Precedence(card.precedence).value.upper()}"
    rec.log(f"{_label(card)}{flags} created: {_what(card)} via {card.source.value}{rec.by}")
    location = data.location if data.location is not None else req_loc
    if location is not None:
        _apply_location(rec, event, location)
    return rec.finish()


def update_card(
    session: Session,
    card_id: int,
    data: CardUpdate,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> CardChange:
    """Edit fields and/or replace the location. Seat usage is re-checked if party_size or
    subtype changed."""
    card = _lock_card(session, card_id)
    event = event_svc.get_event(session, card.event_id)
    rec = _Recorder(session, card, user_id, actor)
    sent = data.model_fields_set
    for name in sent & _NOT_NULL_FIELDS:
        if getattr(data, name) is None:
            raise ServiceError(f"{name} cannot be null", 422)

    new = {name: getattr(card, name) for name in _EDIT_FIELDS}
    for name in _EDIT_FIELDS:
        if name in sent:
            value = getattr(data, name)
            new[name] = _clean(value) if isinstance(value, str) else value
    # Fields of another type are rejected when sent, and cleared when left over from the card's
    # previous type (e.g. a SAG card changed to supply drops its subtype, bib and party size).
    _apply_type_rules(new["type"], new, sent)
    req_loc = None
    if (new["requester_resource_id"], new["requester_marker_id"]) != (
        card.requester_resource_id,
        card.requester_marker_id,
    ):
        # A newly picked requester fills its name and the location (unless the edit sends them).
        req_name, req_loc = _requester(session, card.event_id, new)
        if req_name and "requester_name" not in sent:
            new["requester_name"] = req_name
    # ride.medical always means medical; leaving ride.medical clears the flag unless it's set
    # explicitly in the same edit.
    if new["subtype"] == CardSubtype.RIDE_MEDICAL:
        new["is_medical"] = True
    elif card.subtype == CardSubtype.RIDE_MEDICAL and "is_medical" not in sent:
        new["is_medical"] = False

    changes = {}
    for name, value in new.items():
        old = getattr(card, name)
        if old != value:
            changes[name] = [old, value]
            setattr(card, name, value)
    if changes:
        rec.event(CardEventKind.EDITED, {"changes": changes})
        rec.log(f"{_label(card)} edited ({', '.join(changes)}){rec.by}")
    if "location" in sent and data.location is not None:
        _apply_location(rec, event, data.location)
    elif req_loc is not None:
        _apply_location(rec, event, req_loc)
    return rec.finish()


def set_location(
    session: Session,
    card_id: int,
    location: LocationIn,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> CardChange:
    card = _lock_card(session, card_id)
    event = event_svc.get_event(session, card.event_id)
    rec = _Recorder(session, card, user_id, actor)
    _apply_location(rec, event, location)
    return rec.finish()


def check_transition(old: CardStatus, new: CardStatus) -> None:
    """Forward any number of steps, or back exactly one."""
    if _RANK[new] - _RANK[old] < -1:
        raise ServiceError(
            f"Can't move from {_STATUS_LABEL[old]} back to {_STATUS_LABEL[new]} "
            "(only one step back is allowed)"
        )


def _unassign(rec: _Recorder, reason: str | None = None) -> None:
    card = rec.card
    rid = card.assigned_resource_id
    if rid is None:
        return
    resource = rec.session.get(Resource, rid)
    name = resource.name if resource else f"resource {rid}"
    card.assigned_resource_id = None
    data: dict[str, Any] = {"resource_id": rid, "resource_name": name}
    if reason:
        data["reason"] = reason
    rec.event(CardEventKind.UNASSIGNED, data)
    rec.log(f"{_label(card)} unassigned from {name}{rec.by}", resource_id=rid)


def _set_status(rec: _Recorder, status: CardStatus, resolution: Resolution | None) -> None:
    card = rec.card
    old, old_res = card.status, card.resolution
    if status == CardStatus.COMPLETE:
        if resolution is None:
            raise ServiceError("A resolution is required to complete a card", 422)
    elif resolution is not None:
        raise ServiceError("resolution only applies to complete", 422)
    if old == status and old_res == resolution:
        return
    check_transition(old, status)
    now = utcnow()
    card.status = status
    card.resolution = resolution
    if old != status:
        card.status_changed_at = now
    first = _FIRST_ENTRY_FIELD.get(status)
    if first and getattr(card, first) is None:
        setattr(card, first, now)
    data: dict[str, Any] = {
        "from": old,
        "to": status,
        "resolution": resolution,
        "previous_resolution": old_res,
    }
    snooze_note = ""
    if card.snoozed_until is not None:  # moving a card wakes it (no expiry chime)
        data["snooze_cleared"] = True
        card.snoozed_until = None
        card.snoozed_by = None
        snooze_note = " (snooze cleared)"
    rec.event(CardEventKind.STATUS, data)
    if status == CardStatus.COMPLETE:
        what = f"closed ({resolution.value})" if old == status else f"complete ({resolution.value})"
        text = f"{_label(card)} {what}"
    else:
        text = f"{_label(card)} {_STATUS_LABEL[old]} → {_STATUS_LABEL[status]}"
    rec.log(f"{text}{snooze_note}{rec.by}", resource_id=card.assigned_resource_id)
    if status == CardStatus.REQUESTED:
        _unassign(rec, reason="moved back to Requested")


def move_status(
    session: Session,
    card_id: int,
    status: CardStatus,
    resolution: Resolution | None,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> CardChange:
    """Change status (see module rules). Repeating the current status is a no-op; on a complete
    card, sending ``complete`` with a different resolution changes the resolution."""
    card = _lock_card(session, card_id)
    rec = _Recorder(session, card, user_id, actor)
    _set_status(rec, CardStatus(status), Resolution(resolution) if resolution else None)
    return rec.finish()


def assign(
    session: Session,
    card_id: int,
    resource_id: int | None,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> CardChange:
    """Assign (or reassign) a resource, or unassign with ``None``. Assigning a ``requested``
    card moves it to ``assigned``. Over capacity is allowed and reported as a warning."""
    card = _lock_card(session, card_id)
    rec = _Recorder(session, card, user_id, actor)
    if resource_id is None:
        _unassign(rec)
        return rec.finish()

    resource = resource_svc.get_resource(session, resource_id)
    if resource.event_id != card.event_id:
        raise ServiceError("Resource belongs to a different event", 422)
    if card.status == CardStatus.COMPLETE:
        raise ServiceError(f"{_label(card)} is complete; move it back before assigning")
    if card.assigned_resource_id == resource.id:
        return rec.finish()
    rec.touch_resource(resource.id)
    old_rid = card.assigned_resource_id
    old = session.get(Resource, old_rid) if old_rid is not None else None
    card.assigned_resource_id = resource.id
    rec.event(
        CardEventKind.ASSIGNED,
        {
            "resource_id": resource.id,
            "resource_name": resource.name,
            "previous_resource_id": old_rid,
            "previous_resource_name": old.name if old else None,
        },
    )
    if old is not None:
        rec.log(
            f"{_label(card)} reassigned from {old.name} to "
            f"{resource_svc.operator_name(resource)}{rec.by}",
            resource_id=resource.id,
        )
    else:
        rec.log(
            f"{_label(card)} assigned to {resource_svc.operator_name(resource)}{rec.by}",
            resource_id=resource.id,
        )
    if resource.status == ResourceStatus.OUT_OF_SERVICE:
        rec.warnings.append(f"{resource.name} is marked out of service")
    if card.status == CardStatus.REQUESTED:
        _set_status(rec, CardStatus.ASSIGNED, None)
    return rec.finish()


def add_note(
    session: Session,
    card_id: int,
    text: str,
    user_id: int | None,
    *,
    actor: str | None = None,
) -> CardChange:
    text = text.strip()
    if not text:
        raise ServiceError("Note text is required", 422)
    card = _lock_card(session, card_id)
    rec = _Recorder(session, card, user_id, actor)
    rec.event(CardEventKind.NOTE, {"text": text})
    rec.log(f"{_label(card)} note{rec.by}: {text}")
    return rec.finish()


def notes(session: Session, card_id: int) -> list[CardEventOut]:
    """Just the card's notes, oldest first (driver view)."""
    return [e for e in timeline(session, card_id) if e.kind == CardEventKind.NOTE]
