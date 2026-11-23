"""CRUD for ``ingest_sources`` rows (no FastAPI imports). Callers restart the affected source
after commit (see ``rem.ingest.supervisor.Supervisor.reload``)."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from rem.ingest import registry
from rem.models import IngestSource
from rem.schemas import IngestSourceCreate, IngestSourceUpdate
from rem.services.errors import ServiceError


def validate_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """Validate ``config`` against the kind's schema; return it with defaults filled in."""
    try:
        cls = registry.source_class(kind)
    except KeyError:
        known = ", ".join(registry.known_kinds())
        raise ServiceError(f"Unknown source kind {kind!r} (known: {known})", 422) from None
    try:
        return cls.Config.model_validate(config).model_dump(mode="json")
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'config'}: {err['msg']}"
            for err in e.errors()
        )
        raise ServiceError(f"Invalid {kind} config: {problems}", 422) from None


def list_sources(session: Session) -> list[IngestSource]:
    return list(session.scalars(select(IngestSource).order_by(IngestSource.id)))


def get_source(session: Session, source_id: int) -> IngestSource:
    row = session.get(IngestSource, source_id)
    if row is None:
        raise ServiceError("Ingest source not found", 404)
    return row


def _check_name(session: Session, name: str, exclude_id: int | None = None) -> str:
    name = name.strip()
    if not name:
        raise ServiceError("name is required", 422)
    stmt = select(IngestSource.id).where(IngestSource.name == name)
    if exclude_id is not None:
        stmt = stmt.where(IngestSource.id != exclude_id)
    if session.scalar(stmt) is not None:
        raise ServiceError(f"An ingest source named {name!r} already exists")
    return name


def create_source(session: Session, data: IngestSourceCreate) -> IngestSource:
    row = IngestSource(
        name=_check_name(session, data.name),
        kind=data.kind,
        enabled=data.enabled,
        config_json=validate_config(data.kind, data.config),
    )
    session.add(row)
    session.flush()
    return row


def update_source(session: Session, source_id: int, data: IngestSourceUpdate) -> IngestSource:
    row = get_source(session, source_id)
    fields = data.model_fields_set
    if "name" in fields and data.name is not None:
        row.name = _check_name(session, data.name, exclude_id=row.id)
    kind = data.kind if "kind" in fields and data.kind is not None else row.kind
    if kind != row.kind or ("config" in fields and data.config is not None):
        config = data.config if data.config is not None else row.config_json
        row.config_json = validate_config(kind, config)
        row.kind = kind
    if "enabled" in fields and data.enabled is not None:
        row.enabled = data.enabled
    session.flush()
    return row


def delete_source(session: Session, source_id: int) -> None:
    session.delete(get_source(session, source_id))
    session.flush()
