import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from rem.db import make_engine, utcnow
from rem.models import Card, Event, Resource, Route, Tracker
from rem.services.cards import allocate_card_number
from rem_shared.enums import CardType, ResourceType, TrackerSourceKind


def test_migrations_match_models(db_url):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from rem.models import Base

    with make_engine(db_url).connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_pragmas(db_url):
    with make_engine(db_url).connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 5000


def test_create_event_route_resource_card(Session):
    with Session() as s, s.begin():
        ev = Event(name="Turkey Roll", timezone="America/Chicago")
        s.add(ev)
        s.flush()
        s.add(
            Route(
                event_id=ev.id,
                name="44",
                geometry_json=[[1.0, 2.0], [1.1, 2.1]],
                cum_dist_m_json=[0.0, 15000.0],
                length_m=15000.0,
            )
        )
        sag = Resource(event_id=ev.id, name="SAG 1", type=ResourceType.SAG, seats_total=4)
        s.add(sag)
        s.flush()
        s.add(
            Tracker(
                event_id=ev.id,
                resource_id=sag.id,
                source_kind=TrackerSourceKind.APRS,
                identifier="W1XYZ-3",
            )
        )
        s.add(
            Card(
                event_id=ev.id,
                number=allocate_card_number(s, ev.id),
                type=CardType.SAG,
                assigned_resource_id=sag.id,
                party_size=2,
            )
        )
        ev_id = ev.id

    with Session() as s:
        card = s.query(Card).one()
        assert card.number == 1
        assert card.status.value == "requested"
        assert card.created_at.tzinfo is not None
        assert s.get(Event, ev_id).settings_json == {}
        assert s.query(Resource).one().trackers[0].identifier == "W1XYZ-3"


def test_naive_datetime_rejected(Session):
    from datetime import datetime

    with Session() as s, pytest.raises(Exception, match="naive"):
        s.add(Event(name="x"))
        s.flush()
        s.add(
            Resource(
                event_id=1, name="r", type=ResourceType.OTHER, last_seen_at=datetime(2026, 1, 1)
            )
        )
        s.flush()


def test_card_numbers_increment_per_event(Session):
    with Session() as s, s.begin():
        a, b = Event(name="A"), Event(name="B")
        s.add_all([a, b])
        s.flush()
        nums = [allocate_card_number(s, e.id) for e in (a, a, b, a, b)]
        assert nums == [1, 2, 1, 3, 2]
        ids = (a.id, b.id)

    with Session() as s, s.begin():
        assert allocate_card_number(s, ids[0]) == 4
        with pytest.raises(ValueError):
            allocate_card_number(s, 999)


def test_card_number_unique_constraint(Session):
    with Session() as s, s.begin():
        ev = Event(name="A")
        s.add(ev)
        s.flush()
        s.add(Card(event_id=ev.id, number=1, type=CardType.OTHER))
        s.flush()
        s.add(Card(event_id=ev.id, number=1, type=CardType.OTHER))
        with pytest.raises(IntegrityError):
            s.flush()


def test_concurrent_card_numbers_unique(Session):
    with Session() as s, s.begin():
        ev = Event(name="A")
        s.add(ev)
        s.flush()
        ev_id = ev.id

    results: list[int] = []
    errors: list[BaseException] = []

    def worker():
        try:
            for _ in range(10):
                with Session() as s, s.begin():
                    n = allocate_card_number(s, ev_id)
                    s.add(Card(event_id=ev_id, number=n, type=CardType.OTHER, created_at=utcnow()))
                    results.append(n)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert sorted(results) == list(range(1, 61))
