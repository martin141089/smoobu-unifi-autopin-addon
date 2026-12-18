import datetime
import logging

import pytest

import run
from conftest import SECRET


def booking(bid=1001, apt="Wohnung A", arrival=None, departure=None, guest="Max Müller", **extra):
    arrival = arrival or (datetime.date.today() + datetime.timedelta(days=10)).isoformat()
    departure = departure or (datetime.date.today() + datetime.timedelta(days=12)).isoformat()
    data = {
        "id": bid, "type": "reservation", "arrival": arrival, "departure": departure,
        "apartment": {"id": 1, "name": apt}, "channel": {"id": 1, "name": "Airbnb"},
        "guest-name": guest, "firstname": "", "lastname": "", "email": "max@example.com",
        "phone": "+49123", "check-in": "15:00", "check-out": "11:00", "is-blocked-booking": False,
    }
    data.update(extra)
    return data


async def post(client, action, data, path=None, **kw):
    url = path or f"/?secret={SECRET}"
    return await client.post(url, json={"action": action, "data": data}, **kw)


# --- Authentifizierung -------------------------------------------------------

async def test_wrong_secret_rejected(client, fake):
    r = await client.post("/?secret=falsch", json={"action": "newReservation", "data": booking()})
    assert r.status == 401
    assert not fake.unifi


@pytest.mark.parametrize("how", ["query", "path", "header"])
async def test_secret_variants(client, fake, how):
    payload = {"action": "newReservation", "data": booking()}
    if how == "query":
        r = await client.post(f"/?secret={SECRET}", json=payload)
    elif how == "path":
        r = await client.post(f"/hook/{SECRET}", json=payload)
    else:
        r = await client.post("/", json=payload, headers={"X-Webhook-Secret": SECRET})
    assert r.status == 200


async def test_diagnostics_not_public(client):
    for path in ("/", "/scan", "/policies", "/nuki-locks"):
        r = await client.get(path)
        assert r.status in (404, 405), path


# --- Neue Buchung -----------------------------------------------------------

async def test_new_booking_creates_both_systems_and_pushes_pin(client, fake):
    r = await post(client, "newReservation", booking())
    assert r.status == 200
    assert len(fake.unifi) == 1 and len(fake.nuki) == 1
    pin = fake.smoobu_pins[1001]
    assert list(fake.unifi.values())[0]["pin"] == pin
    assert list(fake.nuki.values())[0]["code"] == int(pin)
    assert "0" not in pin and len(pin) == 6
    text = await r.text()
    assert pin not in text  # PIN nicht in der Antwort an Smoobu


async def test_unifi_only_home(client, fake):
    r = await post(client, "newReservation", booking(apt="Wohnung B"))
    assert r.status == 200
    assert len(fake.unifi) == 1 and not fake.nuki


async def test_time_window_from_booking(client, fake):
    await post(client, "newReservation", booking(arrival="2030-05-05", departure="2030-05-07"))
    v = list(fake.unifi.values())[0]
    assert v["start"] == run.to_unix_datetime("2030-05-05", "15:00")
    assert v["end"] == run.to_unix_datetime("2030-05-07", "11:00")


async def test_duplicate_delivery_creates_nothing_new(client, fake):
    await post(client, "newReservation", booking())
    r = await post(client, "newReservation", booking())
    assert r.status == 200
    assert len(fake.unifi) == 1 and len(fake.nuki) == 1


async def test_pin_not_reused_when_taken_on_lock(client, fake, monkeypatch):
    fake.nuki["old"] = dict(code=111111, name="alt", start=0, end=0, allowedFromDate="x")
    pins = iter(["111111", "222222"])
    monkeypatch.setattr(run, "generate_pin", lambda: next(pins))
    await post(client, "newReservation", booking())
    assert fake.smoobu_pins[1001] == "222222"


# --- Gesperrte Zeitraeume / unvollstaendig -----------------------------------

@pytest.mark.parametrize("data", [
    booking(guest=None, **{"is-blocked-booking": True, "channel": {"name": "Blocked channel auto"}}),
    booking(guest=None, **{"is-blocked-booking": True, "channel": {"name": "Blocked channel"}}),
    booking(guest="", channel={"name": "Blocked channel"}),
])
async def test_blocked_booking_ignored_with_200(client, fake, data):
    r = await post(client, "newReservation", data)
    assert r.status == 200
    assert not fake.unifi and not fake.nuki


async def test_incomplete_booking_200_and_no_pii_in_log(client, fake, caplog):
    caplog.set_level(logging.INFO)
    r = await post(client, "newReservation", booking(guest=None))
    assert r.status == 200
    assert "max@example.com" not in caplog.text and "+49123" not in caplog.text
    assert "max@example.com" not in await r.text()
    assert fake.notifications


async def test_firstname_lastname_fallback(client, fake):
    r = await post(client, "newReservation", booking(guest=None, firstname="Erika", lastname="Muster"))
    assert r.status == 200
    v = list(fake.unifi.values())[0]
    assert (v["first"], v["last"]) == ("Erika", "Muster")


async def test_unknown_apartment_200(client, fake):
    r = await post(client, "newReservation", booking(apt="Gibtsnicht"))
    assert r.status == 200
    assert not fake.unifi


async def test_other_actions_ignored(client, fake):
    for action in ("newMessage", "updateRates"):
        r = await post(client, action, {})
        assert r.status == 200


# --- Aenderung --------------------------------------------------------------

async def test_update_changes_window_keeps_pin(client, fake):
    await post(client, "newReservation", booking(arrival="2030-05-05", departure="2030-05-07"))
    pin = fake.smoobu_pins[1001]
    r = await post(client, "updateReservation", booking(arrival="2030-05-06", departure="2030-05-09"))
    assert r.status == 200
    assert len(fake.unifi) == 1 and len(fake.nuki) == 1
    v = list(fake.unifi.values())[0]
    n = list(fake.nuki.values())[0]
    assert v["pin"] == pin and n["code"] == int(pin)
    assert v["end"] == run.to_unix_datetime("2030-05-09", "11:00")
    assert n["end"] == run.to_unix_datetime("2030-05-09", "11:00")
    entry = await run.find_history_by_booking(1001)
    assert entry["end_ts"] == run.to_unix_datetime("2030-05-09", "11:00")
    assert entry["systems"] == ["UniFi Access", "Nuki"]


async def test_update_finds_unconfirmed_nuki_code_by_pin(client, fake):
    fake.nuki_confirm = False
    await post(client, "newReservation", booking(arrival="2030-05-05", departure="2030-05-07"))
    entry = await run.find_history_by_booking(1001)
    assert entry["nuki_auth_id"] is None and "Nuki (unbestätigt)" in entry["systems"]
    await post(client, "updateReservation", booking(arrival="2030-05-05", departure="2030-05-10"))
    n = list(fake.nuki.values())[0]
    assert n["end"] == run.to_unix_datetime("2030-05-10", "11:00")


async def test_update_unknown_booking_creates(client, fake):
    r = await post(client, "updateReservation", booking())
    assert r.status == 200
    assert len(fake.unifi) == 1


async def test_moved_to_other_apartment(client, fake):
    await post(client, "newReservation", booking())
    await post(client, "updateReservation", booking(apt="Wohnung B"))
    assert len(fake.unifi) == 1 and list(fake.unifi.values())[0]["home"] == "Wohnung B"
    assert not fake.nuki


# --- Teilfehler / Wiederholung ------------------------------------------------

async def test_partial_failure_then_retry_fills_missing_system(client, fake):
    fake.fail.add("nuki_create")
    r = await post(client, "newReservation", booking())
    assert r.status == 502
    assert len(fake.unifi) == 1 and not fake.nuki
    pin = fake.smoobu_pins[1001]  # PIN trotzdem zurueckgeschrieben (UniFi laeuft)
    fake.fail.clear()
    r = await post(client, "newReservation", booking())
    assert r.status == 200
    assert len(fake.unifi) == 1 and len(fake.nuki) == 1
    assert list(fake.nuki.values())[0]["code"] == int(pin)


async def test_total_failure_502_nothing_recorded(client, fake):
    fake.fail.update({"nuki_create", "unifi_create"})
    r = await post(client, "newReservation", booking())
    assert r.status == 502
    assert await run.find_history_by_booking(1001) is None


# --- Stornierung --------------------------------------------------------------

async def test_cancel_revokes_everything(client, fake):
    await post(client, "newReservation", booking())
    r = await post(client, "cancelReservation", booking())
    assert r.status == 200
    assert not fake.unifi and not fake.nuki
    assert await run.find_history_by_booking(1001) is None


async def test_cancel_unconfirmed_nuki_found_by_pin(client, fake):
    fake.nuki_confirm = False
    await post(client, "newReservation", booking())
    await post(client, "cancelReservation", booking())
    assert not fake.nuki and not fake.unifi


async def test_cancel_partial_failure_then_retry(client, fake):
    await post(client, "newReservation", booking())
    fake.fail.add("nuki_delete")
    r = await post(client, "cancelReservation", booking())
    assert r.status == 502
    assert not fake.unifi and fake.nuki
    fake.fail.clear()
    r = await post(client, "cancelReservation", booking())
    assert r.status == 200
    assert not fake.nuki


async def test_cancel_unknown_booking_ok(client, fake):
    r = await post(client, "cancelReservation", booking(bid=999))
    assert r.status == 200


async def test_cancel_blocked_ignored(client, fake):
    await post(client, "newReservation", booking())
    r = await post(client, "cancelReservation", booking(**{"is-blocked-booking": True}))
    assert r.status == 200
    assert fake.unifi  # echter Gast bleibt unberuehrt


# --- Logging ------------------------------------------------------------------

def test_access_log_masks_secret(caplog):
    class Req:
        remote = "1.2.3.4"
        method = "POST"
        path = f"/hook/{SECRET}"
        query_string = ""
        headers = {"User-Agent": "Smoobu-Webhooks/1.0"}

    class Resp:
        status = 200

    logger = logging.getLogger("test.access")
    caplog.set_level(logging.INFO, logger="test.access")
    run.SafeAccessLogger(logger, "").log(Req, Resp, 0.1)
    Req.path, Req.query_string = "/", f"secret={SECRET}"
    run.SafeAccessLogger(logger, "").log(Req, Resp, 0.1)
    assert SECRET not in caplog.text
    assert "/hook/***" in caplog.text and "?***" in caplog.text


# --- Dashboard -----------------------------------------------------------------

async def test_dashboard_create_and_delete(dashboard, fake):
    r = await dashboard.post("/visitor", data={
        "home": "Wohnung A", "guest_name": "Test Tuer", "arrival": "2030-01-01",
        "departure": "2030-01-02", "checkin_time": "15:00", "checkout_time": "11:00", "booking_id": "555",
    })
    assert r.status == 200
    assert len(fake.unifi) == 1 and len(fake.nuki) == 1
    assert "555" in {str(k) for k in fake.smoobu_pins}
    entry = await run.find_history_by_booking("555")

    r = await dashboard.post("/visitor", data={
        "home": "Wohnung A", "guest_name": "Test Tuer", "arrival": "2030-01-01",
        "departure": "2030-01-02", "booking_id": "555",
    })
    assert r.status == 409
    assert len(fake.unifi) == 1

    r = await dashboard.post("/delete", data={"entry_id": entry["entry_id"]})
    assert r.status == 200
    assert not fake.unifi and not fake.nuki


async def test_dashboard_has_diagnostics(dashboard, monkeypatch):
    r = await dashboard.get("/status")
    assert r.status == 200


async def test_dashboard_rejects_departure_before_arrival(dashboard, fake):
    r = await dashboard.post("/visitor", data={
        "home": "Wohnung A", "guest_name": "Test Tuer", "arrival": "2030-01-02",
        "departure": "2030-01-02", "checkin_time": "15:00", "checkout_time": "11:00",
    })
    assert r.status == 400
    assert "Abreise muss nach der Anreise" in await r.text()
    assert not fake.unifi and not fake.nuki
