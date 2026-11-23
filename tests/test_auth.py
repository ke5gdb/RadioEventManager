from fastapi.testclient import TestClient

from rem import auth
from rem.models import User
from rem_shared.enums import Role


def login(client, callsign="ke5abc", password="password1"):
    return client.post("/api/auth/login", json={"callsign": callsign, "password": password})


def test_login_success_sets_cookie_and_me(client, make_user):
    make_user("KE5ABC")
    r = login(client, "ke5abc")  # case-insensitive
    assert r.status_code == 200
    assert r.json()["callsign"] == "KE5ABC"
    assert "password" not in r.text
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["role"] == "operator"


def test_login_failures(client, make_user):
    make_user("KE5ABC")
    assert login(client, password="wrong-pass").status_code == 401
    assert login(client, callsign="NOBODY").status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_logout(client, make_user):
    make_user("KE5ABC")
    login(client)
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_tampered_cookie_rejected(client, make_user):
    uid = make_user("KE5ABC")
    client.cookies.set(auth.COOKIE_NAME, auth.make_session_token(uid) + "x")
    assert client.get("/api/auth/me").status_code == 401


def test_deactivated_user_rejected(client, make_user, Session):
    uid = make_user("KE5ABC")
    assert login(client).status_code == 200
    with Session() as s, s.begin():
        s.get(User, uid).active = False
    assert client.get("/api/auth/me").status_code == 401  # existing session dies
    assert login(client).status_code == 401  # and can't log in again


def test_role_enforcement(client, make_user):
    make_user("OP1")
    make_user("ADM", role=Role.ADMIN)
    assert client.get("/api/users").status_code == 401
    login(client, "OP1")
    assert client.get("/api/users").status_code == 403
    login(client, "ADM")
    assert client.get("/api/users").status_code == 200


def test_users_crud(client, make_user):
    admin_id = make_user("ADM", role=Role.ADMIN)
    login(client, "ADM")
    r = client.post("/api/users", json={"callsign": "w1xyz", "password": "longenough"})
    assert r.status_code == 201 and r.json()["callsign"] == "W1XYZ"
    uid = r.json()["id"]
    dup = client.post("/api/users", json={"callsign": "W1XYZ", "password": "longenough"})
    assert dup.status_code == 409
    short = client.post("/api/users", json={"callsign": "A1B", "password": "short"})
    assert short.status_code == 422

    r = client.patch(f"/api/users/{uid}", json={"role": "admin", "display_name": "Zed"})
    assert r.json()["role"] == "admin" and r.json()["display_name"] == "Zed"

    # password reset and deactivate
    client.patch(f"/api/users/{uid}", json={"password": "newpassword", "active": False})
    other = TestClient(client.app)
    assert login(other, "W1XYZ", "newpassword").status_code == 401  # inactive
    client.patch(f"/api/users/{uid}", json={"active": True})
    assert login(other, "W1XYZ", "newpassword").status_code == 200
    assert login(other, "W1XYZ", "longenough").status_code == 401

    # no self lockout, no delete endpoint
    assert client.patch(f"/api/users/{admin_id}", json={"active": False}).status_code == 409
    assert client.patch(f"/api/users/{admin_id}", json={"role": "operator"}).status_code == 409
    assert client.delete(f"/api/users/{uid}").status_code == 405
    assert client.patch("/api/users/999", json={}).status_code == 404


def test_login_page(client):
    r = client.get("/login")
    assert r.status_code == 200 and "Sign in" in r.text
