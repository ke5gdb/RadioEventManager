from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from rem import auth
from rem.api._util import run
from rem.db import get_db
from rem.ingest import registry
from rem.ingest.http_push import PayloadError, parse_payload
from rem.ingest.supervisor import Supervisor
from rem.models import User
from rem.schemas import (
    IngestKindOut,
    IngestSourceCreate,
    IngestSourceOut,
    IngestSourceUpdate,
    IngestStatusOut,
)
from rem.services import ingest_sources as svc
from rem_shared.enums import Role

router = APIRouter(prefix="/api/ingest", tags=["ingest"])
Admin = Annotated[User, Depends(auth.require_role(Role.ADMIN))]
Staff = Annotated[User, Depends(auth.require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[Session, Depends(get_db)]


def _supervisor(request: Request) -> Supervisor:
    sup = getattr(request.app.state, "ingest", None)
    if sup is None:
        raise HTTPException(status_code=503, detail="Ingest is not running")
    return sup


def _reload(request: Request, source_id: int) -> None:
    """Restart the changed source. Called after commit so the supervisor reads the new row."""
    sup = getattr(request.app.state, "ingest", None)
    if sup is not None:
        sup.reload_threadsafe(source_id)


@router.get("/status", response_model=IngestStatusOut)
async def ingest_status(request: Request, _: Staff):
    """Live per-source state and counters. Async so runner state is read on the loop thread."""
    return _supervisor(request).status()


@router.post("/position")
async def push_position(
    request: Request,
    body: Annotated[Any, Body()],
    x_api_key: Annotated[str | None, Header()] = None,
):
    """Receive position(s) from an HTTP source. Authenticated by ``X-API-Key``, not a session.

    OwnTracks clients get ``[]`` back, which is what its HTTP mode expects."""
    sup = _supervisor(request)
    runner = sup.find_push_runner("http", x_api_key) if x_api_key else None
    if runner is None:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key")
    try:
        reports, owntracks = parse_payload(body)
    except PayloadError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    results = await sup.push(runner, reports)
    if owntracks:
        return []
    counts = {"accepted": 0, "duplicate": 0, "no_event": 0, "invalid": 0}
    for r in results:
        key = "accepted" if r.status == "ok" else r.status
        counts[key] += 1
    return counts


@router.get("/kinds", response_model=list[IngestKindOut])
def list_kinds(_: Admin):
    """Configurable source kinds with the JSON schema of their ``config`` (for the admin UI)."""
    return [
        IngestKindOut(kind=k, config_schema=registry.source_class(k).Config.model_json_schema())
        for k in registry.known_kinds()
    ]


@router.get("/sources", response_model=list[IngestSourceOut])
def list_sources(_: Admin, db: DB):
    return svc.list_sources(db)


@router.post("/sources", response_model=IngestSourceOut, status_code=201)
def create_source(body: IngestSourceCreate, request: Request, _: Admin, db: DB):
    row = run(svc.create_source, db, body)
    _reload(request, row.id)
    return row


@router.get("/sources/{source_id}", response_model=IngestSourceOut)
def get_source(source_id: int, _: Admin, db: DB):
    return run(svc.get_source, db, source_id)


@router.patch("/sources/{source_id}", response_model=IngestSourceOut)
def update_source(source_id: int, body: IngestSourceUpdate, request: Request, _: Admin, db: DB):
    row = run(svc.update_source, db, source_id, body)
    _reload(request, row.id)
    return row


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: int, request: Request, _: Admin, db: DB):
    run(svc.delete_source, db, source_id)
    _reload(request, source_id)
