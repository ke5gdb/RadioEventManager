"""Helpers shared by API routers."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from rem.services.errors import ServiceError
from rem.services.events import EventError


def run(fn, db: Session, *args, **kwargs):
    """Run a service call, commit, and translate business errors to HTTP errors."""
    try:
        result = fn(db, *args, **kwargs)
    except (ServiceError, EventError) as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    db.commit()
    return result
