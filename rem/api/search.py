"""Search endpoint (T20): local matches plus Nominatim places."""

from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from rem import auth
from rem.db import get_db
from rem.geocode import Geocoder
from rem.models import Event, User
from rem.schemas import SearchOut, SearchResult
from rem.services import events as event_svc
from rem.services import search as svc
from rem_shared.enums import Role

router = APIRouter(tags=["search"])
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


def _local(db: Session, event_id: int | None, q: str):
    """(local results, place-search viewbox); an event is optional so places still work."""
    event = db.get(Event, event_id) if event_id is not None else event_svc.get_active(db)
    if event is None:
        if event_id is not None:
            raise HTTPException(404, "Event not found")
        return [], None
    return svc.local_search(db, event, q), svc.event_viewbox(db, event.id)


@router.get("/api/search", response_model=SearchOut)
async def search(
    request: Request,
    _: Staff,
    db: DB,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    event_id: int | None = None,
    places: bool = True,
):
    """Mile markers, markers, resources, cards (``#14`` or bib) and, with ``places=true``,
    Nominatim places biased to the event area. Pass ``places=false`` for search-as-you-type:
    Nominatim's policy forbids per-keystroke queries, so only an explicit search should set it.
    ``online`` is false when a place search was wanted but Nominatim could not be reached."""
    local, viewbox = await anyio.to_thread.run_sync(_local, db, event_id, q)
    if not places:
        return SearchOut(results=local, online=None)
    geocoder: Geocoder = request.app.state.geocoder
    found, online = await geocoder.search(q, viewbox)
    hits = [
        SearchResult(
            kind="place", label=p["label"], detail=p.get("place_type"), lat=p["lat"], lon=p["lon"]
        )
        for p in found
    ]
    return SearchOut(results=[*local, *hits], online=online)
