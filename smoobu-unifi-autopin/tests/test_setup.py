"""Einrichtungs-Assistent (3.17): Auswahllisten, Pruefung, Speichern ueber den
Supervisor (gemockt) und Neustart."""
import pytest

import run


CHOICES = {
    "apartments": ["Wohnung A", "Wohnung B"],
    "door_groups": [("grp1", "All Doors")],
    "policies": [("pol1", "Default Site Policy")],
    "nuki_locks": [("123", "Haustür")],
}


@pytest.fixture
async def setup_client(aiohttp_client, monkeypatch):
    saved = {}
    restarts = []

    async def choices(session):
        return CHOICES, []

    async def save(session, values):
        saved.update(values)

    async def restart(session):
        restarts.append(True)

    monkeypatch.setattr(run, "collect_setup_choices", choices)
    monkeypatch.setattr(run, "save_options_via_supervisor", save)
    monkeypatch.setattr(run, "restart_self", restart)
    monkeypatch.setattr(run, "SETUP_RESTART_DELAY", 0)
    client = await aiohttp_client(run.build_dashboard_app(None))
    return client, saved, restarts


async def test_setup_page_lists_choices_without_secrets(setup_client):
    client, _, _ = setup_client
    r = await client.get("/setup")
    text = await r.text()
    assert r.status == 200
    assert "All Doors (grp1)" in text and "Default Site Policy (pol1)" in text and "Haustür (123)" in text
    assert run.WEBHOOK_SECRET not in text


async def test_setup_save_valid(setup_client):
    client, saved, restarts = setup_client
    r = await client.post("/setup", data={
        "homes_count": "1", "home1_name": "Wohnung A", "home1_door_group_id": "grp1",
        "home1_policy_id": "pol1", "home1_nuki_smartlock_id": "",
        "default_checkin_time": "16:00", "default_checkout_time": "10:00",
    })
    assert r.status == 200
    assert saved["homes_count"] == 1 and saved["home1_door_group_id"] == "grp1"
    assert saved["home2_name"] == ""  # nicht genutzte Wohnungen werden geleert
    assert saved["default_checkin_time"] == "16:00"
    assert "webhook_secret" not in saved  # Test-Secret ist lang genug, Haken nicht gesetzt
    import asyncio
    await asyncio.sleep(0.05)
    assert restarts


async def test_setup_new_secret_is_generated_and_shown(setup_client):
    client, saved, _ = setup_client
    r = await client.post("/setup", data={
        "homes_count": "1", "home1_name": "Wohnung A", "home1_nuki_smartlock_id": "123", "new_secret": "1",
    })
    text = await r.text()
    assert r.status == 200
    assert len(saved["webhook_secret"]) >= 32
    assert f"/hook/{saved['webhook_secret']}" in text


async def test_setup_rejects_door_id_and_incomplete_unifi(setup_client):
    client, saved, restarts = setup_client
    r = await client.post("/setup", data={
        "homes_count": "2",
        "home1_name": "Wohnung A", "home1_door_group_id": "door1", "home1_policy_id": "pol1",
        "home2_name": "Wohnung A", "home2_door_group_id": "grp1",
    })
    text = await r.text()
    assert r.status == 400
    assert "Türgruppe ist in UniFi Access nicht vorhanden" in text
    assert "schon einer anderen Wohnung zugeordnet" in text
    assert "Türgruppe UND Policy" in text
    assert not saved and not restarts


async def test_save_options_merges_full_option_set(monkeypatch, aiohttp_server):
    from aiohttp import web
    import aiohttp
    received = {}

    async def options(request):
        received.update(await request.json())
        return web.json_response({"result": "ok"})

    app = web.Application()
    app.router.add_post("/addons/self/options", options)
    server = await aiohttp_server(app)
    monkeypatch.setattr(run, "SUPERVISOR_API_BASE", str(server.make_url("")).rstrip("/"))
    monkeypatch.setattr(run, "SUPERVISOR_TOKEN", "x")
    async with aiohttp.ClientSession() as s:
        await run.save_options_via_supervisor(s, {"home1_door_group_id": "grp1"})
    opts = received["options"]
    assert opts["home1_door_group_id"] == "grp1"
    assert opts["smoobu_api_key"] == "k" and opts["unifi_token"] == "t"  # Rest bleibt erhalten


async def test_save_options_drops_empty_optional_fields(monkeypatch, aiohttp_server, tmp_path):
    """Leere optionale Felder (z.B. admin_email) wuerde der Supervisor als ungueltige
    E-Mail ablehnen - sie werden deshalb nicht mitgeschickt."""
    import json
    from aiohttp import web
    import aiohttp
    received = {}

    async def options(request):
        received.update(await request.json())
        return web.json_response({"result": "ok"})

    app = web.Application()
    app.router.add_post("/addons/self/options", options)
    server = await aiohttp_server(app)
    opts_file = tmp_path / "options.json"
    opts_file.write_text(json.dumps({"smoobu_api_key": "k", "admin_email": "", "webhook_secret": ""}))
    monkeypatch.setattr(run, "OPTIONS_PATH", opts_file)
    monkeypatch.setattr(run, "SUPERVISOR_API_BASE", str(server.make_url("")).rstrip("/"))
    monkeypatch.setattr(run, "SUPERVISOR_TOKEN", "x")
    async with aiohttp.ClientSession() as s:
        await run.save_options_via_supervisor(s, {"webhook_secret": "neu-und-lang-genug-0123456789"})
    sent = received["options"]
    assert "admin_email" not in sent
    assert sent["webhook_secret"] == "neu-und-lang-genug-0123456789"


async def test_diag_pages_have_back_link_and_nav(aiohttp_client, monkeypatch):
    import aiohttp
    monkeypatch.setattr(run, "NUKI_API_TOKEN", "")
    async with aiohttp.ClientSession() as s:
        client = await aiohttp_client(run.build_dashboard_app(s))
        for path in ("/status", "/nuki-locks"):
            resp = await client.get(path)
            text = await resp.text()
            assert resp.content_type == "text/html"
            assert 'href="./"' in text and "zurück zum Dashboard" in text
            assert 'class="topbar"' in text


def test_history_csv_escapes_formulas_and_has_bom():
    entries = [{
        "first_name": "=HYPERLINK(1)", "last_name": "", "home": "Wohnung A", "pin": "123456",
        "start_ts": 1767225600, "end_ts": 1767398400, "systems": ["unifi"], "source": "manual",
    }]
    out = run.history_to_csv(entries)
    assert out.startswith("\ufeffGast;Wohnung;PIN")
    assert "'=HYPERLINK(1)" in out
    assert ";123456;" in out


async def test_export_csv_route(aiohttp_client, monkeypatch):
    import aiohttp

    async def fake_history(session):
        return [{"first_name": "Max", "last_name": "Muster", "home": "Wohnung A", "pin": "999999",
                 "start_ts": 1767225600, "end_ts": 1767398400, "systems": ["unifi"], "source": "smoobu"}]
    monkeypatch.setattr(run, "build_display_history", fake_history)
    async with aiohttp.ClientSession() as s:
        client = await aiohttp_client(run.build_dashboard_app(s))
        resp = await client.get("/export.csv")
        body = await resp.text()
    assert resp.status == 200
    assert resp.content_type == "text/csv"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "Max Muster;Wohnung A;999999" in body
