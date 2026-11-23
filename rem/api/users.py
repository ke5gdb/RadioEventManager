from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from rem import auth
from rem.db import get_db
from rem.models import User
from rem.schemas import UserCreate, UserOut, UserUpdate
from rem.services import users as user_svc
from rem_shared.enums import Role

router = APIRouter(prefix="/api/users", tags=["users"])
Admin = Annotated[User, Depends(auth.require_role(Role.ADMIN))]
DB = Annotated[Session, Depends(get_db)]


@router.get("", response_model=list[UserOut])
def list_users(_: Admin, db: DB):
    return db.scalars(select(User).order_by(User.callsign)).all()


@router.post("", response_model=UserOut, status_code=201)
def create_user(body: UserCreate, _: Admin, db: DB):
    try:
        user = user_svc.create_user(db, body.callsign, body.password, body.role, body.display_name)
    except user_svc.UserError as e:
        raise HTTPException(status_code=409 if "exists" in str(e) else 422, detail=str(e)) from e
    db.commit()
    return user


@router.patch("/{user_id}", response_model=UserOut)
def update_user(user_id: int, body: UserUpdate, admin: Admin, db: DB):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.id == admin.id and (body.active is False or body.role not in (None, Role.ADMIN)):
        raise HTTPException(status_code=409, detail="You cannot deactivate or demote yourself")
    if body.display_name is not None:
        user.display_name = body.display_name
    if body.role is not None:
        user.role = body.role
    if body.active is not None:
        user.active = body.active
    if body.password is not None:
        try:
            user_svc.check_password(body.password)
        except user_svc.UserError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        user.password_hash = auth.hash_password(body.password)
    db.commit()
    return user
