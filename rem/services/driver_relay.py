"""Pi side of the driver relay through the VPS (T33). No FastAPI imports.

Builds the feeds pushed to the VPS (one per valid driver link, the same
:func:`rem.services.driver_actions.feed_for_resource` the Pi-local API serves) and applies the
actions pulled back from it through :func:`rem.services.driver_actions.apply_action`, so a relayed
tap behaves exactly like a tap on the Pi's LAN: idempotent per ``action_id``, rejected with a
timeline note when stale. Protocol: ``rem_shared/sync.py`` ("driver relay"). Links are identified
to the VPS only by ``driver_token_hash``.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.db import utcnow
from rem.models import Event, Resource
from rem.services import driver_actions as driver_svc
from rem.services.errors import ServiceError
from rem_shared.enums import EventStatus
from rem_shared.public import DriverActionResult, DriverFeed
from rem_shared.sync import RelayedDriverAction, driver_token_hash

LINK_INVALID = "This driver link is no longer valid"


@dataclass
class LinkFeed:
    token_hash: str
    event_id: int
    feed: DriverFeed


def _valid_links(session: Session) -> list[Resource]:
    """Resources whose driver link works (the same rule as ``resource_for_token``)."""
    return list(
        session.scalars(
            select(Resource)
            .join(Event, Event.id == Resource.event_id)
            .where(Resource.driver_token.is_not(None), Event.status != EventStatus.ARCHIVED)
            .order_by(Resource.id)
        )
    )


def build_feeds(session: Session) -> list[LinkFeed]:
    """The current feed of every valid driver link."""
    return [
        LinkFeed(
            token_hash=driver_token_hash(r.driver_token or ""),
            event_id=r.event_id,
            feed=driver_svc.feed_for_resource(session, r),
        )
        for r in _valid_links(session)
    ]


def token_for_hash(session: Session, token_hash: str) -> str | None:
    for r in _valid_links(session):
        if r.driver_token and driver_token_hash(r.driver_token) == token_hash:
            return r.driver_token
    return None


def _rejected(item: RelayedDriverAction, reason: str) -> DriverActionResult:
    return DriverActionResult(
        action_id=item.action.action_id,
        card_id=item.action.card_id,
        kind=item.action.kind.value,
        status="rejected",
        reason=reason,
        at=utcnow(),
    )


def apply_relayed(session: Session, item: RelayedDriverAction) -> DriverActionResult:
    """Apply one tap pulled from the VPS. Always returns a final result (``applied`` or
    ``rejected``) for the ack, so a tap that can never apply doesn't block the queue."""
    token = token_for_hash(session, item.token_hash)
    if token is None:
        return _rejected(item, LINK_INVALID)
    try:
        return driver_svc.apply_action(session, token, item.action)
    except ServiceError as e:
        session.rollback()
        return _rejected(item, LINK_INVALID if e.status == 404 else str(e))
