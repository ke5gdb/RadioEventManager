import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from rem.app import create_app
from rem.cli import main
from rem.config import get_settings
from rem.db import get_engine, get_sessionmaker, make_engine
from rem.services import users as user_svc
from rem_shared.enums import Role


def _clear_caches() -> None:
    get_settings.cache_clear()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()


@pytest.fixture
def db_url(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("REM_DATABASE_URL", url)
    _clear_caches()
    main(["init-db"])
    yield url
    _clear_caches()


@pytest.fixture
def Session(db_url):
    return sessionmaker(bind=make_engine(db_url), expire_on_commit=False)


@pytest.fixture
def client(db_url):
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def make_user(Session):
    def _make(callsign, password="password1", role=Role.OPERATOR):
        with Session() as s, s.begin():
            return user_svc.create_user(s, callsign, password, role).id

    return _make
