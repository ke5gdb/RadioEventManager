import asyncio
import json
import threading
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rem import auth, realtime
from rem.app import create_app
from rem.models import Event, User
from rem_shared.enums import EventStatus


def login(client, callsign="KE5ABC", password="password1"):
    r = client.post("/api/auth/login", json={"callsign": callsign, "password": password})
    assert r.status_code == 200


def make_event(Session, status=EventStatus.DRAFT) -> int:
    with Session() as s, s.begin():
        ev = Event(name="Turkey Roll", status=status)
        s.add(ev)
        s.flush()
        return ev.id


@pytest.fixture
def authed(client, make_user, Session):
    """Logged-in client with an active event; returns (client, event_id)."""
    make_user("KE5ABC")
    login(client)
    ev_id = make_event(Session)
    realtime.set_active_event(ev_id)
    return client, ev_id


def hello(ws) -> dict:
    msg = ws.receive_json()
    assert msg["type"] == "hello"
    return msg


# --- WebSocket integration -------------------------------------------------------------------


def test_two_clients_receive_published_message(authed):
    client, ev_id = authed
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        h = hello(a)
        assert h["data"]["active_event_id"] == ev_id
        assert h["data"]["user"]["callsign"] == "KE5ABC"
        assert h["data"]["server_time"].endswith("Z")
        hello(b)
        # Published from this (non-loop) thread, as sync service code would.
        realtime.publish({"type": "card.upsert", "event_id": ev_id, "data": {"id": 1}})
        expected = {"type": "card.upsert", "event_id": ev_id, "data": {"id": 1}}
        assert a.receive_json() == expected
        assert b.receive_json() == expected


def test_publish_from_worker_thread(authed):
    client, ev_id = authed
    with client.websocket_connect("/ws") as ws:
        hello(ws)
        t = threading.Thread(
            target=realtime.publish,
            args=({"type": "log.append", "event_id": ev_id, "data": {"text": "hi"}},),
        )
        t.start()
        t.join()
        assert ws.receive_json()["data"] == {"text": "hi"}


def test_unauthenticated_socket_rejected(client):
    with client.websocket_connect("/ws") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == realtime.WS_CLOSE_UNAUTHORIZED


def test_forged_cookie_rejected(client, make_user):
    uid = make_user("KE5ABC")
    client.cookies.set(auth.COOKIE_NAME, auth.make_session_token(uid) + "x")
    with client.websocket_connect("/ws") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == realtime.WS_CLOSE_UNAUTHORIZED


def test_cross_origin_handshake_rejected(authed):
    client, _ = authed
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"origin": "http://evil.example"}):
            pass
    # Same-origin browser handshake is fine.
    with client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
        hello(ws)


def test_filtered_to_active_event(authed):
    client, ev_id = authed
    with client.websocket_connect("/ws") as ws:
        hello(ws)
        realtime.publish({"type": "card.upsert", "event_id": ev_id + 100, "data": {"id": 9}})
        realtime.publish({"type": "card.upsert", "event_id": ev_id, "data": {"id": 1}})
        realtime.publish({"type": "event.updated", "event_id": ev_id + 100, "data": {}})
        assert ws.receive_json()["data"] == {"id": 1}  # other event's card was dropped
        assert ws.receive_json()["type"] == "event.updated"  # event.* always passes

        realtime.set_active_event(ev_id + 100)
        realtime.publish({"type": "card.upsert", "event_id": ev_id, "data": {"id": 2}})
        realtime.publish({"type": "card.upsert", "event_id": ev_id + 100, "data": {"id": 3}})
        assert ws.receive_json()["data"] == {"id": 3}


def test_publish_on_commit(authed, Session):
    client, ev_id = authed
    with client.websocket_connect("/ws") as ws:
        hello(ws)
        with Session() as s:
            s.begin()
            realtime.publish_on_commit(
                s, {"type": "card.upsert", "event_id": ev_id, "data": {"id": "rolled-back"}}
            )
            s.rollback()
            with s.begin():
                realtime.publish_on_commit(
                    s, {"type": "card.upsert", "event_id": ev_id, "data": {"id": "committed"}}
                )
        assert ws.receive_json()["data"] == {"id": "committed"}


def test_deactivated_user_disconnected(authed, Session, monkeypatch):
    client, _ = authed
    monkeypatch.setattr(realtime, "REVALIDATE_INTERVAL_S", 0.1)
    with client.websocket_connect("/ws") as ws:
        hello(ws)
        with Session() as s, s.begin():
            s.query(User).filter_by(callsign="KE5ABC").one().active = False
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == realtime.WS_CLOSE_UNAUTHORIZED


def test_lifespan_loads_active_event(db_url, Session):
    ev_id = make_event(Session, status=EventStatus.ACTIVE)
    with TestClient(create_app()):
        assert realtime.bus.active_event_id == ev_id


# --- Bus unit tests --------------------------------------------------------------------------


def test_encode_datetimes_and_validation():
    enc = realtime.encode(
        {"type": "x", "event_id": 1, "data": {"at": datetime(2026, 1, 1, tzinfo=UTC)}}
    )
    assert json.loads(enc.text)["data"]["at"] == "2026-01-01T00:00:00Z"
    with pytest.raises(ValueError):
        realtime.encode({"event_id": 1})


def test_publish_without_loop_is_noop():
    realtime.Bus().publish({"type": "card.upsert", "event_id": 1, "data": {}})


async def test_resource_upsert_coalesced():
    b = realtime.Bus(coalesce_interval=0.2)
    b.bind(asyncio.get_running_loop())
    b.set_active_event(1)
    sub = b.subscribe()

    def pub(rid, n):
        b.publish({"type": "resource.upsert", "event_id": 1, "data": {"id": rid, "n": n}})

    def take():
        return json.loads(sub.queue.get_nowait())["data"]

    t0 = asyncio.get_running_loop().time()
    for n in range(5):
        pub(7, n)
    pub(8, 0)
    b.publish({"type": "card.upsert", "event_id": 1, "data": {"id": 7}})  # not coalesced
    assert take() == {"id": 7, "n": 0}  # leading edge goes out immediately
    assert take() == {"id": 8, "n": 0}  # other resources aren't held back
    assert take() == {"id": 7}
    assert sub.queue.empty()

    trailing = json.loads(await asyncio.wait_for(sub.queue.get(), 1))["data"]
    assert trailing == {"id": 7, "n": 4}  # one trailing message with the latest data
    assert asyncio.get_running_loop().time() - t0 >= 0.18
    await asyncio.sleep(0.3)
    assert sub.queue.empty()

    pub(7, 5)  # quiet for a full interval: goes out immediately again
    assert take() == {"id": 7, "n": 5}
    b.unbind()


async def test_resource_upsert_rate_bounded():
    b = realtime.Bus(coalesce_interval=0.1)
    b.bind(asyncio.get_running_loop())
    b.set_active_event(1)
    sub = b.subscribe()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for n in range(50):  # a burst of updates for one resource
        b.publish({"type": "resource.upsert", "event_id": 1, "data": {"id": 1, "n": n}})
        await asyncio.sleep(0.01)
    elapsed = loop.time() - t0
    await asyncio.sleep(0.15)
    got = []
    while not sub.queue.empty():
        got.append(json.loads(sub.queue.get_nowait())["data"]["n"])
    # At most one per interval (+ leading and trailing edges), and far fewer than published.
    assert 2 <= len(got) <= elapsed / 0.1 + 2
    assert len(got) < 25
    assert got[-1] == 49  # the final state is always delivered
    b.unbind()


async def test_slow_subscriber_dropped():
    b = realtime.Bus(queue_size=3)
    b.bind(asyncio.get_running_loop())
    sub = b.subscribe()
    for n in range(4):
        b.publish({"type": "log.append", "event_id": None, "data": {"n": n}})
    assert sub.overflowed
    assert b.subscriber_count == 0
    assert sub.queue.get_nowait() is None and sub.queue.empty()
    b.unbind()
