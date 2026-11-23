"""Portal database: its own SQLite file, created with ``create_all``.

The VPS holds only disposable copies plus queued inbound items (ARCHITECTURE "Pi <-> VPS"), so
there are no Alembic migrations here; a schema change can rebuild the file. ``feed_id`` changes
when that happens, which tells the Pi to restart its cursor (rem_shared/sync.py).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.types import DateTime, TypeDecorator


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes (SQLite drops tzinfo, so restore it on read)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime not allowed; use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        return None if value is None else value.replace(tzinfo=UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


def _set_sqlite_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def make_engine(url: str) -> Engine:
    parsed = make_url(url)
    kwargs: dict = {}
    sqlite = parsed.get_backend_name() == "sqlite"
    if sqlite:
        kwargs["connect_args"] = {"check_same_thread": False}
        if parsed.database and parsed.database != ":memory:":
            Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, **kwargs)
    if sqlite:
        event.listen(engine, "connect", _set_sqlite_pragmas)
    return engine


def _add_missing_columns(engine: Engine) -> None:
    """Additive upgrade for an existing portal.db (create_all never alters tables)."""
    from sqlalchemy import inspect, text

    cols = {c["name"] for c in inspect(engine).get_columns("portal_events")}
    if "test_mode" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE portal_events ADD COLUMN test_mode BOOLEAN DEFAULT 0"))
    sub_cols = {c["name"] for c in inspect(engine).get_columns("submissions")}
    for name, ddl in (
        ("status_seq", "INTEGER"),
        ("followed_by", "VARCHAR(64)"),
        ("requester_name", "VARCHAR(100)"),
        ("for_someone_else", "BOOLEAN DEFAULT 0"),
        ("assigned_driver_name", "VARCHAR(100)"),
        ("assigned_vehicle_desc", "VARCHAR(200)"),
    ):
        if name not in sub_cols:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE submissions ADD COLUMN {name} {ddl}"))


def init_db(engine: Engine) -> None:
    from portal.models import Base

    Base.metadata.create_all(engine)
    _add_missing_columns(engine)


def session_scope(maker: sessionmaker[Session]) -> Iterator[Session]:
    with maker() as session:
        yield session
