"""T22 follow-up: a repeat request on a completed card opens a new card, and the VPS orders status
updates by the Pi's per-card ``status_seq`` instead of the Pi's clock.

Reuses the T22 rig (the real portal app in-process behind a fault-injecting transport)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import inspect, select, text
from test_t22_sync import SECRET, Rig, _vps_subs, portal_settings, world  # noqa: F401

from portal.db import init_db, make_engine
from rem import realtime
from rem.models import ActivityLog, Card, CardEvent
from rem.services import cards as card_svc
from rem.services import portal_sync as svc
from rem_shared.enums import CardSource, CardStatus, Resolution
from rem_shared.sync import CardStatusUpdate, StatusBatch

HEADERS = {"Authorization": f"Bearer {SECRET}", "content-type": "application/json"}


@pytest.fixture
async def rig(Session, world, tmp_path):  # noqa: F811
    r = Rig(Session, world, tmp_path)
    await r.push_event()
    yield r
    await r.close()


@pytest.fixture
def sent(monkeypatch):
    """Realtime messages actually published (i.e. after commit)."""
    out = []
    monkeypatch.setattr(realtime.bus, "publish_encoded", lambda enc: out.append(enc))
    return out


def _complete(rig, card_id: int) -> None:
    with rig.Session() as s, s.begin():
        card_svc.move_status(s, card_id, CardStatus.COMPLETE, Resolution.COMPLETED, None)


def _notes(rig, card_id: int) -> list[CardEvent]:
    with rig.Session() as s:
        return list(
            s.scalars(
                select(CardEvent)
                .where(CardEvent.card_id == card_id, CardEvent.kind == "note")
                .order_by(CardEvent.id)
            )
        )


async def _closed_then_repeat(rig, **kw) -> dict:
    """Bib 77 asks for help; the Pi completes the card but the VPS hasn't heard yet when the
    rider asks again, so the VPS files the repeat as a note on the (to it) open request."""
    first = await rig.submit(bib="77", **kw)
    await rig.poll()
    await rig.push_status()  # ack: the VPS knows card #1, status "requested"
    [card] = rig.cards()
    _complete(rig, card.id)  # not pushed yet
    again = await rig.submit(bib="77", description="nobody came, still at mile 12")
    assert again["deduped"] is True and again["status_token"] == first["status_token"]
    return first


# --- 1. repeat request after close --------------------------------------------------------------


async def test_note_on_completed_card_opens_one_new_card_even_when_replayed(rig, sent):
    await _closed_then_repeat(rig)
    await rig.poll()
    old, new = rig.cards()
    assert old.status == CardStatus.COMPLETE
    assert new.source == CardSource.PORTAL and new.status == CardStatus.REQUESTED
    assert (new.bib, new.callback_phone, new.subtype, new.party_size) == (
        old.bib,
        old.callback_phone,
        old.subtype,
        old.party_size,
    )
    assert (new.lat, new.lon, new.route_id, new.location_text) == (
        old.lat,
        old.lon,
        old.route_id,
        old.location_text,
    )
    assert "nobody came, still at mile 12" in (new.description or "")

    # Linked both ways in the timeline, and in the activity log.
    [new_note] = _notes(rig, new.id)
    assert new_note.data_json["text"] == f"Repeat request after #{old.number} was closed."
    assert new_note.data_json["repeat_of_card_id"] == old.id
    [old_note] = _notes(rig, old.id)
    assert f"opened as #{new.number}" in old_note.data_json["text"]
    assert old_note.data_json["portal_note_id"] and old_note.data_json["repeat_card_id"] == new.id
    with rig.Session() as s:
        texts = list(s.scalars(select(ActivityLog.text).where(ActivityLog.card_id == new.id)))
    assert any(f"Repeat request after #{old.number} was closed" in t for t in texts)
    assert any("created" in t and "via portal" in t for t in texts)

    # Published like any new portal card (the board chimes on a new card.upsert from the portal).
    upserts = [json.loads(e.text)["data"] for e in sent if e.type == "card.upsert"]
    assert any(d["id"] == new.id and d["source"] == "portal" for d in upserts)

    # The link uses the note id; the status token is the one the requester holds.
    first_link, link = rig.links()
    assert (
        link.card_id == new.id and link.remote_submission_id == old_note.data_json["portal_note_id"]
    )
    assert link.repeat_of_submission_id == first_link.remote_submission_id
    assert link.status_token == first_link.status_token

    # Replays: the transport answers with an old feed response, and the cursor is rewound.
    rig.transport.plan.append(("/sync/submissions", "replay"))
    await rig.poll()
    with rig.Session() as s, s.begin():
        svc.put_state(s, svc.KEY_CURSOR, "0")
    await rig.poll()
    assert len(rig.cards()) == 2 and len(rig.links()) == 2
    assert len(_notes(rig, old.id)) == 1 and len(_notes(rig, new.id)) == 1


def test_replayed_note_batch_makes_one_card(Session, world):  # noqa: F811
    """The same note item applied twice through ``apply_batch`` (service level)."""
    from test_t22_sync import _batch, _sub

    from rem_shared.sync import PortalNote

    sub = _sub(world, n=1, status_token="tok-1")
    with Session() as s, s.begin():
        svc.apply_batch(s, _batch(sub), 0)
    with Session() as s, s.begin():
        [card] = s.scalars(select(Card)).all()
        card_svc.move_status(s, card.id, CardStatus.COMPLETE, Resolution.NO_CONTACT, None)
    note = PortalNote(note_id="n-1", submission_id="s-1", text="again", at=datetime.now(UTC))
    batch = _batch(sub, notes=[note])
    with Session() as s, s.begin():
        res = svc.apply_batch(s, batch, 1)
    assert len(res.created) == 1 and res.repeats == res.created and res.notes == 0
    with Session() as s, s.begin():
        svc.put_state(s, svc.KEY_CURSOR, "0")
        res = svc.apply_batch(s, batch, 0)
    assert res.created == [] and set(res.duplicates) == {"s-1", "n-1"}
    with Session() as s:
        assert len(s.scalars(select(Card)).all()) == 2


async def test_note_on_open_card_is_still_a_note(rig, world):  # noqa: F811
    await rig.submit(bib="88")
    await rig.poll()
    await rig.push_status()
    [card] = rig.cards()
    with rig.Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    out = await rig.submit(bib="88", description="I'm by the red barn")
    assert out["deduped"] is True
    await rig.poll()
    assert len(rig.cards()) == 1 and len(rig.links()) == 1
    [note] = _notes(rig, card.id)
    assert "red barn" in note.data_json["text"] and note.data_json["portal_note_id"]


async def test_status_page_follows_the_new_card(rig, world):  # noqa: F811
    first = await _closed_then_repeat(rig)
    await rig.poll()
    old, new = rig.cards()
    await rig.push_status()  # old card "complete" + ack of the new card (with repeat_of)
    ack_bodies = [json.loads(b) for b in rig.transport.bodies["/sync/ack"]]
    [repeat_ack] = [a for a in ack_bodies[-1]["acks"] if a["card_id"] == new.id]
    assert repeat_ack["repeat_of"] == rig.links()[0].remote_submission_id
    assert repeat_ack["status_token"] is None

    st = await rig.portal_status(first["status_token"])
    assert st["card_number"] == new.number and st["stage"] == "received"
    assert st["bib"] == "77"

    with rig.Session() as s, s.begin():
        card_svc.assign(s, new.id, world["sag"], None)
    await rig.push_status()
    st = await rig.portal_status(first["status_token"])
    assert st["stage"] == "assigned" and st["sag_name"] == "SAG 3"
    assert st["requester"] == [0.0, 0.05]

    # A third request for the bib now dedupes onto the new (open) request, as a note on #2.
    out = await rig.submit(bib="77", description="third time")
    assert out["deduped"] is True
    await rig.poll()
    assert len(rig.cards()) == 2
    assert any("third time" in n.data_json["text"] for n in _notes(rig, new.id))

    # Closed again, and the VPS hasn't heard: the next repeat opens #3, and the page follows.
    _complete(rig, new.id)
    out = await rig.submit(bib="77", description="fourth")
    await rig.poll()
    assert len(rig.cards()) == 3
    third = rig.cards()[2]
    assert rig.links()[2].repeat_of_submission_id == rig.links()[1].remote_submission_id
    await rig.push_status()
    st = await rig.portal_status(first["status_token"])
    assert st["card_number"] == third.number and st["stage"] == "received"
    st = await rig.portal_status(out["status_token"])
    assert st["card_number"] == third.number

    # Re-acking (lost response) is a no-op.
    for body in rig.transport.bodies["/sync/ack"]:
        r = await rig.web.post("/sync/ack", content=body, headers=HEADERS)
        assert r.json()["mismatched"] == [] and r.json()["unknown"] == []
    assert len(_vps_subs(rig)) == 3


async def test_repeat_ack_with_unknown_original_is_unknown(rig):
    r = await rig.web.post(
        "/sync/ack",
        json={"acks": [{"submission_id": "n-x", "card_id": 9, "repeat_of": "nope"}]},
        headers=HEADERS,
    )
    assert r.json()["unknown"] == ["n-x"]


async def test_repeat_chain_acks_in_any_order(rig):
    """Acks for a chain (S1 repeat of X, S2 repeat of S1) in one batch, S2 first."""
    out = await rig.submit(bib="5")
    x = next(iter(_vps_subs(rig)))
    body = {
        "acks": [
            {"submission_id": "s2", "card_id": 3, "repeat_of": "s1"},
            {"submission_id": "s1", "card_id": 2, "repeat_of": x},
        ]
    }
    r = await rig.web.post("/sync/ack", json=body, headers=HEADERS)
    assert sorted(r.json()["acked"]) == ["s1", "s2"]
    subs = _vps_subs(rig)
    assert subs[x].followed_by == "s1" and subs["s1"].followed_by == "s2"
    assert subs["s2"].bib == "5"
    st = await rig.portal_status(out["status_token"])
    assert st["stage"] == "received"


# --- 2. status ordering by status_seq -----------------------------------------------------------


async def test_pi_clock_jumping_backwards_still_updates(rig, world):  # noqa: F811
    out = await rig.submit()
    await rig.poll()
    await rig.push_status()
    [card] = rig.cards()
    with rig.Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    await rig.push_status()
    assert (await rig.portal_status(out["status_token"]))["stage"] == "assigned"

    sid = rig.links()[0].remote_submission_id
    stored_before = _vps_subs(rig)[sid].status_changed_at

    # The Pi reboots with its clock two hours behind: the next change carries an older time.
    with rig.Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.IN_ROUTE, None, None)
        c = s.get(Card, card.id)
        c.updated_at = c.updated_at - timedelta(hours=2)
        c.status_changed_at = c.status_changed_at - timedelta(hours=2)
    await rig.push_status()
    last = json.loads(rig.transport.bodies["/sync/status"][-1])["updates"][0]
    assert datetime.fromisoformat(last["changed_at"]) < stored_before  # the old rule: "stale"
    assert (await rig.portal_status(out["status_token"]))["stage"] == "picked_up"
    sub = _vps_subs(rig)[sid]
    assert sub.status_seq == last["status_seq"] == rig.links()[0].status_seq == 3


async def test_seq_increases_per_push_and_lost_response_is_not_stale(rig, world):  # noqa: F811
    out = await rig.submit()
    await rig.poll()
    await rig.push_status()
    assert rig.links()[0].status_seq == 1
    [card] = rig.cards()
    with rig.Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    # The VPS applies "assigned" but the response is lost; the Pi doesn't mark it pushed.
    rig.transport.plan.append(("/sync/status", "drop_after"))
    with pytest.raises(httpx.ReadError):
        await rig.push_status()
    assert rig.links()[0].status_seq == 2
    # The card changes before the retry: the retry has a higher number, so it is not stale.
    with rig.Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.IN_ROUTE, None, None)
    await rig.push_status()
    assert rig.links()[0].status_seq == 3
    assert (await rig.portal_status(out["status_token"]))["stage"] == "picked_up"

    # Replays and out-of-order deliveries of the earlier pushes are stale.
    sid = rig.links()[0].remote_submission_id
    for body in rig.transport.bodies["/sync/status"][:-1]:
        r = await rig.web.post("/sync/status", content=body, headers=HEADERS)
        assert r.json()["stale"] == [sid]
    # Even an exact replay of the latest push (same number) is dropped.
    r = await rig.web.post(
        "/sync/status", content=rig.transport.bodies["/sync/status"][-1], headers=HEADERS
    )
    assert r.json()["stale"] == [sid]
    assert (await rig.portal_status(out["status_token"]))["stage"] == "picked_up"


def _upd(sid: str, status: CardStatus, at: datetime, seq: int | None) -> dict:
    return CardStatusUpdate(
        submission_id=sid, status=status, changed_at=at, status_seq=seq
    ).model_dump(mode="json", exclude_none=seq is None)


async def test_out_of_order_seq_within_and_across_batches(rig):
    out = await rig.submit()
    sid = next(iter(_vps_subs(rig)))
    t = datetime.now(UTC)
    body = StatusBatch.model_validate(
        {
            "updates": [
                _upd(sid, CardStatus.IN_ROUTE, t - timedelta(hours=3), 5),
                _upd(sid, CardStatus.ASSIGNED, t, 4),  # newer clock, older number
            ]
        }
    ).model_dump(mode="json")
    r = await rig.web.post("/sync/status", json=body, headers=HEADERS)
    assert r.json() == {"applied": [sid], "stale": [sid], "unknown": []}
    assert (await rig.portal_status(out["status_token"]))["stage"] == "picked_up"


async def test_old_payload_without_seq_uses_changed_at(rig):
    out = await rig.submit()
    sid = next(iter(_vps_subs(rig)))
    t = datetime.now(UTC)

    async def post(*updates: dict) -> dict:
        r = await rig.web.post("/sync/status", json={"updates": list(updates)}, headers=HEADERS)
        assert r.status_code == 200, r.text
        return r.json()

    old_style = _upd(sid, CardStatus.ASSIGNED, t, None)
    assert "status_seq" not in old_style  # what a Pi from before this change sends
    assert (await post(old_style))["applied"] == [sid]
    assert (await post(_upd(sid, CardStatus.REQUESTED, t - timedelta(minutes=1), None)))[
        "stale"
    ] == [sid]
    assert (await post(_upd(sid, CardStatus.IN_ROUTE, t + timedelta(minutes=1), None)))[
        "applied"
    ] == [sid]
    assert (await rig.portal_status(out["status_token"]))["stage"] == "picked_up"
    assert _vps_subs(rig)[sid].status_seq is None

    # An upgraded Pi's first numbered update wins even with an older clock...
    assert (await post(_upd(sid, CardStatus.COMPLETE, t - timedelta(hours=1), 1)))["applied"] == [
        sid
    ]
    # ...and a late old-style update is still judged by changed_at.
    assert (await post(_upd(sid, CardStatus.ASSIGNED, t - timedelta(hours=2), None)))["stale"] == [
        sid
    ]
    assert (await rig.portal_status(out["status_token"]))["stage"] == "complete"


def test_existing_portal_db_gets_new_columns(tmp_path):
    settings = portal_settings(tmp_path, "old.db")
    engine = make_engine(settings.DATABASE_URL)
    init_db(engine)
    with engine.begin() as conn:  # make it look like a portal.db from before this change
        conn.execute(text("ALTER TABLE submissions DROP COLUMN status_seq"))
        conn.execute(text("ALTER TABLE submissions DROP COLUMN followed_by"))
    cols = {c["name"] for c in inspect(engine).get_columns("submissions")}
    assert not {"status_seq", "followed_by"} & cols
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("submissions")}
    assert {"status_seq", "followed_by"} <= cols
    engine.dispose()
