from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from rem import auth
from rem.db import get_db
from rem.models import User
from rem.schemas import LoginIn, UserOut
from rem.services import users as user_svc

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=UserOut)
def login(body: LoginIn, response: Response, db: Annotated[Session, Depends(get_db)]):
    user = user_svc.get_by_callsign(db, body.callsign)
    ok = auth.verify_password(user.password_hash if user else None, body.password)
    if not (ok and user and user.active):
        raise HTTPException(status_code=401, detail="Invalid callsign or password")
    auth.set_session_cookie(response, user.id)
    return user


@router.post("/logout")
def logout(response: Response) -> dict:
    auth.clear_session_cookie(response)
    return {"ok": True}


@router.get("/me", response_model=UserOut)
def me(user: Annotated[User, Depends(auth.require_user)]):
    return user
