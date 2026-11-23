"""SAG portal: requesting for someone else, "request another", this device's requests, no card
number on the status page; plus rider-facing SAG driver names / vehicles alongside callsigns
(resources.driver_name / vehicle_desc), on the Pi and through the VPS, never in map-state."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import inspect, select

from portal.db import init_db, make_engine
from portal.models import PortalEvent, Submission
from portal.services import sync as vps_sync
from rem.models import ActivityLog, Card, CardEvent, Resource
from rem.schemas import ResourceUpdate
from rem.services import cards as card_svc
from rem.services import driver_actions, portal_sync
from rem.services import resources as res_svc
from rem.simulator import DEMO_DRIVERS, setup_demo
from rem_shared.enums import CardStatus, Resolution
from rem_shared.portal import PortalRequestIn, build_status
from rem_shared.portal_pages import closed_page
from rem_shared.sync import CardStatusUpdate, StatusBatch
from tests import test_t22_sync as t22

# Reuse T22's world (active event, routes, "SAG 3") and Pi<->VPS rig fixtures.
world = t22.world
rig = t22.rig
_vps_subs = t22._vps_subs

ROOT = Path(__file__).resolve().parent.parent
PORTAL = ROOT / "rem_shared" / "static" / "portal"
DRIVER = "Jane Driverly"
VEHICLE = "white Ford pickup"
CALLSIGN = "KE5ABC-3"


def req(**kw) -> dict:
    body = {
        "bib": "123",
        "callback_phone": "(555) 123-4567",
        "subtype": "ride.mechanical",
        "party_size": 1,
        "lat": 0.0,
        "lon": 0.05,
    }
    body.update(kw)
    return body


def pi_submit(client, token, **kw):
    r = client.post(f"/api/portal/{token}/requests", json=req(**kw))
    assert r.status_code == 201, r.text
    return r.json()


def pi_status(client, status_token) -> dict:
    r = client.get(f"/api/portal/status/{status_token}")
    assert r.status_code == 200, r.text
    return r.json()


def cards(Session) -> list[Card]:
    with Session() as s:
        return list(s.scalars(select(Card).order_by(Card.id)))


def name_the_sag(Session, sag_id, driver=DRIVER, vehicle=VEHICLE, label=CALLSIGN) -> None:
    with Session() as s, s.begin():
        res_svc.update_resource(
            s,
            sag_id,
            ResourceUpdate(driver_name=driver, vehicle_desc=vehicle, label=label),
            None,
        )


# --- requesting for someone else ------------------------------------------------------------


def test_request_schema_requester_fields():
    data = PortalRequestIn(**req(requester_name="  Pat Q.  ", for_someone_else=True))
    assert data.requester_name == "Pat Q." and data.for_someone_else is True
    assert PortalRequestIn(**req(requester_name="   ")).requester_name is None
    assert PortalRequestIn(**req()).for_someone_else is False  # old clients: unchanged


def test_pi_someone_else_stores_requester_and_dedupes_per_rider_bib(client, world, Session):
    first = pi_submit(
        client, world["token"], bib="88", requester_name="Pat Q.", for_someone_else=True
    )
    [card] = cards(Session)
    assert card.bib == "88" and card.requester_name == "Pat Q."
    assert card.callback_phone == "(555) 123-4567"  # the requester's phone
    with Session() as s:
        created = s.scalars(
            select(CardEvent).where(CardEvent.card_id == card.id, CardEvent.kind == "created")
        ).one()
        assert created.data_json["requester_name"] == "Pat Q."

    # Another person asks for the same rider: dedupe stays per rider bib (a note, same status).
    again = pi_submit(
        client,
        world["token"],
        bib="88",
        callback_phone="555-222-3333",
        requester_name="Lee",
        for_someone_else=True,
    )
    assert again["deduped"] is True and again["status_token"] == first["status_token"]
    assert len(cards(Session)) == 1
    with Session() as s:
        note = s.scalars(
            select(CardEvent).where(CardEvent.card_id == card.id, CardEvent.kind == "note")
        ).one()
        assert "Requested by Lee" in note.data_json["text"]
        assert "555-222-3333" in note.data_json["text"]

    # The same requester asking for a different rider is a separate request.
    other = pi_submit(client, world["token"], bib="89", requester_name="Pat Q.")
    assert other["deduped"] is False and other["status_token"] != first["status_token"]
    assert [c.bib for c in cards(Session)] == ["88", "89"]


def test_someone_else_without_a_name(client, world, Session):
    pi_submit(client, world["token"], for_someone_else=True)
    assert cards(Session)[0].requester_name == portal_sync.SOMEONE_ELSE
    pi_submit(client, world["token"], bib="5")  # asking for myself, no name: nothing stored
    assert cards(Session)[1].requester_name is None


def test_operator_edit_keeps_sag_requester(client, world, Session):
    from rem.schemas import CardUpdate

    pi_submit(client, world["token"], requester_name="Pat Q.")
    [card] = cards(Session)
    with Session() as s, s.begin():
        card_svc.update_card(s, card.id, CardUpdate(description="flat"), None)
    assert cards(Session)[0].requester_name == "Pat Q."


async def test_vps_requester_reaches_pi_card_and_is_purged(rig, world, Session):
    out = await rig.submit(bib="321", requester_name="Pat Q.", for_someone_else=True)
    await rig.poll()
    [card] = rig.cards()
    assert card.bib == "321" and card.requester_name == "Pat Q."
    sub = next(iter(_vps_subs(rig).values()))
    assert sub.requester_name == "Pat Q." and sub.for_someone_else is True
    # Purged with the other card details 24 h after completion.
    with rig.portal.state.sessionmaker() as s, s.begin():
        row = s.get(Submission, sub.id)
        row.status = CardStatus.COMPLETE.value
        row.completed_at = datetime.now(UTC) - timedelta(hours=25)
        assert vps_sync.purge_expired(s, datetime.now(UTC)) == 1
    sub = next(iter(_vps_subs(rig).values()))
    assert sub.requester_name is None and sub.bib is None
    assert (await rig.portal_status(out["status_token"]))["details_purged"] is True


# --- status page ------------------------------------------------------------------------------


def test_status_page_shows_no_card_number():
    html = (PORTAL / "status.html").read_text(encoding="utf-8")
    js = (PORTAL / "js" / "status.js").read_text(encoding="utf-8")
    assert "card_number" not in js and "Request no." not in js
    assert not re.search(r"#\$\{", js)  # no "#14" built from data
    assert "#" not in re.sub(r"<[^>]+>", "", html).replace("&#", "")  # no number in the markup
    # Still there: stages with times, the phone, the SAG while assigned, the history list.
    for needed in ("st-steps", "st-phone", "st-sag", "st-another", "pt-history"):
        assert needed in html, needed


def test_request_another_prefill_source_check():
    status_js = (PORTAL / "js" / "status.js").read_text(encoding="utf-8")
    request_js = (PORTAL / "js" / "request.js").read_text(encoding="utf-8")
    common_js = (PORTAL / "js" / "common.js").read_text(encoding="utf-8")
    assert "saveCarry(findRequest(token))" in status_js and "#another" in status_js
    assert "data.request_url" in status_js
    # The form fills in phone + name (+ "someone else"), never the bib; location only on a tap.
    fill = request_js[
        request_js.index("function applyCarry") : request_js.index("function formError")
    ]
    assert "$('f-phone').value = carry.phone" in fill and "$('f-name').value = carry.name" in fill
    assert "f-bib" not in fill
    assert "btn.addEventListener('click'" in fill and "placePin([loc.lat, loc.lon]" in fill
    assert fill.index("btn.addEventListener('click'") < fill.index("placePin([loc.lat, loc.lon]")
    carry = common_js[
        common_js.index("export function saveCarry") : common_js.index("export function takeCarry")
    ]
    assert "bib" not in carry.replace("never carried over", "")
    # Neutral labels (no "asking for someone else" checkbox): whose bib and whose phone it is.
    request_html = (PORTAL / "request.html").read_text(encoding="utf-8")
    assert "Rider's bib number" in request_html and "Your callback phone" in request_html
    assert "f-other" not in request_html and "f-other" not in request_js


def test_history_storage_is_guarded_and_capped():
    js = (PORTAL / "js" / "common.js").read_text(encoding="utf-8")
    assert "MAX_HISTORY = 10" in js
    # Every localStorage access sits inside a try block.
    for m in re.finditer(r"localStorage\.", js):
        before = js[: m.start()]
        assert before.rfind("try {") > before.rfind("\n}\n"), js[m.start() - 80 : m.end()]
    assert "No longer available" in js and "Clear this list" in (PORTAL / "status.html").read_text(
        encoding="utf-8"
    )
    assert "list.unshift(" in js  # newest first


def test_request_url_for_request_another(client, world):
    token = pi_submit(client, world["token"])["status_token"]
    assert pi_status(client, token)["request_url"] == f"/e/{world['token']}"


async def test_vps_request_url(rig, world):
    out = await rig.submit()
    st = await rig.portal_status(out["status_token"])
    assert st["request_url"] == f"/e/{world['token']}"


# --- SAG name + driver on the status page ----------------------------------------------------


def test_pi_status_shows_driver_only_while_assigned(client, world, Session):
    name_the_sag(Session, world["sag"])
    token = pi_submit(client, world["token"])["status_token"]
    [card] = cards(Session)
    st = pi_status(client, token)
    assert st["sag_driver_name"] is None and st["sag_vehicle"] is None

    with Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    r = client.get(f"/api/portal/status/{token}")
    st = r.json()
    assert st["stage"] == "assigned" and st["sag_name"] == "SAG 3"
    assert st["sag_driver_name"] == DRIVER and st["sag_vehicle"] == VEHICLE
    assert CALLSIGN not in r.text  # riders never see the callsign

    with Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.IN_ROUTE, None, None)
    st = pi_status(client, token)
    assert st["sag_driver_name"] is None and st["sag_vehicle"] is None
    with Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.COMPLETE, Resolution.COMPLETED, None)
    st = pi_status(client, token)
    assert st["sag_driver_name"] is None and st["sag_vehicle"] is None


def test_build_status_driver_fields_only_assigned():
    now = datetime(2026, 11, 22, 15, 0, tzinfo=UTC)
    common = dict(
        event_name="E",
        net_control_phone=None,
        timezone="UTC",
        card_number=3,
        bib="1",
        subtype="ride.other",
        party_size=1,
        resolution=None,
        submitted_at=now,
        assigned_at=now,
        in_route_at=None,
        completed_at=None,
        sag_name="SAG 3",
        requester_lat=None,
        requester_lon=None,
        sag=None,
        now=now,
        sag_driver_name=DRIVER,
        sag_vehicle=VEHICLE,
    )
    assert build_status(status="assigned", **common).sag_driver_name == DRIVER
    for st in ("requested", "in_route"):
        out = build_status(status=st, **common)
        assert out.sag_driver_name is None and out.sag_vehicle is None


async def test_vps_gets_driver_via_status_update(rig, world, Session):
    name_the_sag(Session, world["sag"])
    out = await rig.submit()
    await rig.poll()
    await rig.push_status()
    [card] = rig.cards()
    with Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], None)
    await rig.push_status()
    st = await rig.portal_status(out["status_token"])
    assert st["sag_name"] == "SAG 3"
    assert st["sag_driver_name"] == DRIVER and st["sag_vehicle"] == VEHICLE
    body = rig.transport.bodies["/sync/status"][-1].decode()
    assert DRIVER in body and VEHICLE in body and CALLSIGN not in body

    # A driver change while assigned is pushed again (status signature includes it).
    name_the_sag(Session, world["sag"], driver="Sam T.")
    await rig.push_status()
    assert (await rig.portal_status(out["status_token"]))["sag_driver_name"] == "Sam T."

    # From "Picked up" on: not sent, and cleared on the VPS.
    with Session() as s, s.begin():
        card_svc.move_status(s, card.id, CardStatus.IN_ROUTE, None, None)
    await rig.push_status()
    st = await rig.portal_status(out["status_token"])
    assert st["sag_driver_name"] is None and st["sag_vehicle"] is None
    sub = next(iter(_vps_subs(rig).values()))
    assert sub.assigned_driver_name is None and sub.assigned_vehicle_desc is None
    assert '"assigned_driver_name":null' in rig.transport.bodies["/sync/status"][-1].decode()


def test_signature_unchanged_without_driver_details(Session, world):
    card = type("C", (), {})()
    card.status, card.resolution, card.assigned_resource_id = CardStatus.ASSIGNED, None, 3
    assert portal_sync.status_signature(card) == "assigned||3"  # as before: no re-push storm
    assert portal_sync.status_signature(card, (DRIVER, None)) == f"assigned||3|{DRIVER}|"


def _vps_session(tmp_path):
    from sqlalchemy.orm import sessionmaker

    engine = make_engine(f"sqlite:///{tmp_path / 'vps.db'}")
    init_db(engine)
    return sessionmaker(bind=engine)


def test_vps_purges_driver_details(tmp_path):
    maker = _vps_session(tmp_path)
    now = datetime.now(UTC)
    with maker() as s, s.begin():
        s.add(PortalEvent(id=1, name="E", status="active", portal_token="tok-12345678"))
        s.add(
            Submission(
                id="s1",
                event_id=1,
                status_token="st1",
                bib="1",
                subtype="ride.other",
                requester_name="Pat",
            )
        )
    with maker() as s, s.begin():
        upd = CardStatusUpdate(
            submission_id="s1",
            status=CardStatus.ASSIGNED,
            assigned_resource_id=3,
            assigned_resource_name="SAG 3",
            assigned_driver_name=DRIVER,
            assigned_vehicle_desc=VEHICLE,
            changed_at=now,
            status_seq=1,
        )
        assert vps_sync.apply_status(s, StatusBatch(updates=[upd])).applied == ["s1"]
        row = s.get(Submission, "s1")
        assert (row.assigned_driver_name, row.assigned_vehicle_desc) == (DRIVER, VEHICLE)
        # Even if a completed row still carried them (e.g. an old Pi), the 24 h purge drops them.
        row.status, row.completed_at = "complete", now - timedelta(hours=25)
    with maker() as s, s.begin():
        assert vps_sync.purge_expired(s, now) == 1
        row = s.get(Submission, "s1")
        assert row.assigned_driver_name is None and row.assigned_vehicle_desc is None
        assert row.requester_name is None


def test_vps_db_upgrade_adds_columns(tmp_path):
    """An existing portal.db from before this change gets the new columns on start."""
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE portal_events (id INTEGER PRIMARY KEY, name TEXT, status TEXT, "
        "portal_token TEXT, test_mode BOOLEAN)"
    )
    con.execute("CREATE TABLE submissions (id TEXT PRIMARY KEY, status_seq INTEGER)")
    con.commit()
    con.close()
    engine = make_engine(f"sqlite:///{path}")
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("submissions")}
    assert {
        "requester_name",
        "for_someone_else",
        "assigned_driver_name",
        "assigned_vehicle_desc",
    } <= cols


# --- resources: fields, API, operators, driver page, simulator -------------------------------


def test_migration_applied(db_url):
    from rem.db import make_engine as rem_engine

    cols = {c["name"] for c in inspect(rem_engine(db_url)).get_columns("resources")}
    assert {"driver_name", "vehicle_desc", "label", "name"} <= cols


def _login(client, make_user):
    make_user("KE5OPS")
    assert (
        client.post(
            "/api/auth/login", json={"callsign": "KE5OPS", "password": "password1"}
        ).status_code
        == 200
    )


def test_resources_api_driver_fields(client, world, make_user):
    _login(client, make_user)
    r = client.post(
        "/api/resources",
        json={
            "name": "SAG 9",
            "type": "sag",
            "seats_total": 3,
            "label": CALLSIGN,
            "driver_name": " Jane  D. ",
            "vehicle_desc": VEHICLE,
        },
    )
    assert r.status_code in (200, 201), r.text
    out = r.json()
    assert (out["name"], out["label"], out["driver_name"], out["vehicle_desc"]) == (
        "SAG 9",
        CALLSIGN,
        "Jane D.",
        VEHICLE,
    )
    r = client.patch(f"/api/resources/{out['id']}", json={"driver_name": "", "seats_total": 3})
    assert r.status_code == 200 and r.json()["driver_name"] is None
    assert r.json()["vehicle_desc"] == VEHICLE and r.json()["label"] == CALLSIGN


def test_operator_log_keeps_callsign_and_adds_driver(client, world, Session, make_user):
    uid = make_user("KE5ABC")
    name_the_sag(Session, world["sag"], driver="Jane D.")
    pi_submit(client, world["token"])
    [card] = cards(Session)
    with Session() as s, s.begin():
        card_svc.assign(s, card.id, world["sag"], uid)
    with Session() as s:
        texts = s.scalars(select(ActivityLog.text).where(ActivityLog.card_id == card.id)).all()
    assert any("assigned to SAG 3 (Jane D.) by KE5ABC" in t for t in texts), texts


def test_driver_feed_has_own_name(Session, world):
    name_the_sag(Session, world["sag"])
    with Session() as s:
        feed = driver_actions.feed_for_resource(s, s.get(Resource, world["sag"]))
    assert feed.resource.driver_name == DRIVER and feed.resource.vehicle_desc == VEHICLE
    assert feed.resource.label == CALLSIGN
    js = (ROOT / "rem_shared" / "static" / "driver" / "driver.js").read_text(encoding="utf-8")
    assert "r.driver_name" in js and "dv-driver" in js


def test_operator_ui_shows_both(client):
    resname = client.get("/static/js/resname.js").text
    assert "r.driver_name" in resname and "r.label" in resname
    panel = client.get("/static/js/cardpanel.js").text
    assert "operatorExtra(r)" in panel and "operatorName(res)" in panel
    assert "'Requested by'" in panel
    assert "['Driver', r.driver_name" in client.get("/static/js/map.js").text
    admin = client.get("/static/js/admin_resources.js").text
    assert "driver_name:" in admin and "vehicle_desc:" in admin and "'Label / callsign'" in admin


def test_print_driver_card_shows_both(client, world, Session, make_user):
    name_the_sag(Session, world["sag"], driver="Jane D.")
    _login(client, make_user)
    assert client.post(f"/api/resources/{world['sag']}/driver-link").status_code == 200
    page = client.get(f"/print/driver/{world['sag']}").text
    assert "SAG 3" in page and f"Jane D. ({CALLSIGN})" in page and VEHICLE in page


def test_simulator_names_demo_sags(Session, world):
    with Session() as s, s.begin():
        setup_demo(s, world["event"])
    with Session() as s:
        by_name = {
            r.name: r
            for r in s.scalars(select(Resource).where(Resource.event_id == world["event"]))
        }
    for name, (driver, vehicle) in DEMO_DRIVERS.items():
        assert (by_name[name].driver_name, by_name[name].vehicle_desc) == (driver, vehicle)
    assert by_name["Sweep"].driver_name is None


# --- map-state privacy ------------------------------------------------------------------------


def test_map_state_never_has_driver_details(client, world, Session):
    name_the_sag(Session, world["sag"])
    pi_submit(client, world["token"])
    with Session() as s, s.begin():
        card_svc.assign(s, cards(Session)[0].id, world["sag"], None)
    text = client.get("/api/public/map-state").text
    assert "SAG 3" in text  # resource names still shown
    for secret in (DRIVER, VEHICLE, "driver_name", "vehicle_desc"):
        assert secret not in text, secret


# --- plain language for riders ---------------------------------------------------------------


def test_public_text_says_us_not_net_control(client, world, Session):
    page = closed_page("E", "555-0100")
    assert "call us at" in page and "net control" not in page.lower()
    assert "net control" not in closed_page(None, None).lower()
    for name in ("request.html", "status.html", "js/request.js", "js/status.js", "js/common.js"):
        assert "net control" not in (PORTAL / name).read_text(encoding="utf-8").lower(), name
    with Session() as s, s.begin():
        from rem.services import events as ev_svc

        ev_svc.get_event(s, world["event"]).status = "draft"
    r = client.post(f"/api/portal/{world['token']}/requests", json=req())
    assert r.status_code == 403 and "call us at 555-0100" in r.json()["detail"]
    assert "net control" not in client.get(f"/e/{world['token']}").text.lower()


def test_status_privacy_shape_still_matches(client, world):
    from rem_shared.portal import PortalStatusOut

    token = pi_submit(client, world["token"], requester_name="Pat Q.")["status_token"]
    r = client.get(f"/api/portal/status/{token}")
    assert set(r.json()) == set(PortalStatusOut.model_fields)
    assert "Pat Q." not in r.text and "123-4567" not in r.text
