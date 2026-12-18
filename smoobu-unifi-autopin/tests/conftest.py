"""Testumgebung: run.py liest beim Import /data/options.json - hier wird ein
temporaeres Datenverzeichnis mit einer Test-Konfiguration untergeschoben. Es werden
KEINE echten APIs angesprochen: alle UniFi-/Nuki-/Smoobu-/HA-Aufrufe sind gemockt."""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

_DATA = Path(tempfile.mkdtemp(prefix="autopin-test-"))
(_DATA / "options.json").write_text(json.dumps({
    "smoobu_api_key": "k", "smoobu_api_secret": "s", "unifi_host": "127.0.0.1", "unifi_token": "t",
    "webhook_secret": "test-secret-0123456789abcdefghij", "nuki_api_token": "n",
    "notify_on_failure": True, "homes_count": 2,
    "home1_name": "Wohnung A", "home1_policy_id": "pol1", "home1_door_group_id": "dg1",
    "home1_nuki_smartlock_id": "123",
    "home2_name": "Wohnung B", "home2_policy_id": "pol2", "home2_door_group_id": "dg2",
    "home2_nuki_smartlock_id": "",
}))
os.environ["AUTOPIN_DATA_DIR"] = str(_DATA)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run  # noqa: E402

SECRET = "test-secret-0123456789abcdefghij"


class FakeBackends:
    """Simuliert UniFi Access, Nuki und Smoobu im Speicher."""

    def __init__(self):
        self.unifi = {}          # visitor_id -> dict
        self.nuki = {}           # auth_id -> dict
        self.smoobu_pins = {}    # booking_id -> pin
        self.notifications = []
        self.fail = set()        # z.B. {"unifi_create", "nuki_create", "unifi_delete"}
        self.nuki_confirm = True
        self._n = 0

    def _id(self, prefix):
        self._n += 1
        return f"{prefix}{self._n}"


@pytest.fixture
def fake(monkeypatch):
    fb = FakeBackends()
    err = run.aiohttp.ClientError

    async def create_unifi_visitor(session, home, first, last, start_ts, end_ts, remarks, company, pin):
        if "unifi_create" in fb.fail:
            raise err("unifi down")
        vid = fb._id("v")
        fb.unifi[vid] = dict(home=home["name"], first=first, last=last, start=start_ts, end=end_ts, pin=pin)
        return vid

    async def update_unifi_visitor(session, home, vid, first, last, start_ts, end_ts, remarks, company):
        if "unifi_update" in fb.fail:
            raise err("unifi down")
        fb.unifi[vid].update(start=start_ts, end=end_ts)

    async def delete_unifi_visitor(session, vid):
        if "unifi_delete" in fb.fail:
            raise err("unifi down")
        fb.unifi.pop(vid, None)

    async def create_nuki_code(session, lock, pin, name, start_ts, end_ts):
        if "nuki_create" in fb.fail:
            raise err("nuki down")
        aid = fb._id("a")
        fb.nuki[aid] = dict(code=int(pin), name=name, start=start_ts, end=end_ts,
                            allowedFromDate=run._iso_millis_utc(start_ts))
        return (True, aid) if fb.nuki_confirm else (False, None)

    async def update_nuki_code(session, lock, aid, name, start_ts, end_ts):
        fb.nuki[aid].update(start=start_ts, end=end_ts, allowedFromDate=run._iso_millis_utc(start_ts))
        return True

    async def delete_nuki_code(session, lock, aid):
        if "nuki_delete" in fb.fail:
            raise err("nuki down")
        fb.nuki.pop(aid, None)

    async def list_nuki_auths(session, lock_id):
        return [dict(id=k, **v) for k, v in fb.nuki.items()]

    async def push_pin_to_smoobu(session, booking_id, pin):
        fb.smoobu_pins[booking_id] = pin

    async def notify_ha_failure(session, guest, home, reason):
        fb.notifications.append((guest, home, reason))

    async def no_reconfirm(*a, **k):
        return None

    for name, fn in dict(
        create_unifi_visitor=create_unifi_visitor, update_unifi_visitor=update_unifi_visitor,
        delete_unifi_visitor=delete_unifi_visitor, create_nuki_code=create_nuki_code,
        update_nuki_code=update_nuki_code, delete_nuki_code=delete_nuki_code,
        list_nuki_auths=list_nuki_auths, push_pin_to_smoobu=push_pin_to_smoobu,
        notify_ha_failure=notify_ha_failure, _reconfirm_nuki_later=no_reconfirm,
        _reconfirm_nuki_update_later=no_reconfirm,
    ).items():
        monkeypatch.setattr(run, name, fn)

    if run.HISTORY_PATH.exists():
        run.HISTORY_PATH.unlink()
    run._BOOKING_LOCKS.clear()
    return fb


@pytest.fixture
async def client(aiohttp_client, fake):
    return await aiohttp_client(run.build_main_app(None))


@pytest.fixture
async def dashboard(aiohttp_client, fake, monkeypatch):
    async def no_bookings(session):
        return []

    async def no_visitors(session):
        return []
    monkeypatch.setattr(run, "fetch_smoobu_bookings", no_bookings)
    monkeypatch.setattr(run, "fetch_unifi_visitors", no_visitors)
    return await aiohttp_client(run.build_dashboard_app(None))
