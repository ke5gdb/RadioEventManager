"""Public, unauthenticated, read-only endpoints (volunteer map, T31)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from rem.db import get_db
from rem.services import public_state
from rem_shared.public import MapState

router = APIRouter(tags=["public"])


@router.get(
    "/api/public/map-state",
    response_model=MapState,
    response_model_exclude={"received_at", "server_now"},  # VPS-only fields
)
def map_state(db: Annotated[Session, Depends(get_db)]) -> MapState:
    return public_state.build_map_state(db)
