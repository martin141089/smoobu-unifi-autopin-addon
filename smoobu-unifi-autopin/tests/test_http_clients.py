"""Prueft die echten HTTP-Aufrufe an Nuki/UniFi gegen einen lokalen Fake-Server
(Methode, Pfad, Body) - ohne echte Schloesser."""
import aiohttp
from aiohttp import web

import run


async def test_nuki_create_confirm_and_delete(aiohttp_server, monkeypatch):
    calls = []
    auths = []

    async def put_auth(request):
        body = await request.json()
        calls.append(("PUT", request.path, body))
        auths.append({"id": "auth1", "code": body["code"], "allowedFromDate": body["allowedFromDate"]})
        return web.json_response({})

    async def list_auth(request):
        calls.append(("GET", request.path, None))
        return web.json_response(auths)

    async def delete_auth(request):
        calls.append(("DELETE", request.path, None))
        auths.clear()
        return web.Response(status=204)

    app = web.Application()
    app.router.add_put("/smartlock/auth", put_auth)
    app.router.add_get("/smartlock/123/auth", list_auth)
    app.router.add_delete("/smartlock/123/auth/auth1", delete_auth)
    server = await aiohttp_server(app)
    monkeypatch.setattr(run, "NUKI_API_HOST", str(server.make_url("")).rstrip("/"))
    monkeypatch.setattr(run, "NUKI_CONFIRM_RETRY_DELAYS", (0, 0))

    async with aiohttp.ClientSession() as s:
        ok, auth_id = await run.create_nuki_code(s, "123", "234567", "Max Mustermann Langname", 1900000000, 1900100000)
        assert ok and auth_id == "auth1"
        put = calls[0]
        assert put[2]["smartlockIds"] == [123] and put[2]["type"] == 13
        assert put[2]["allowedWeekDays"] == 127 and len(put[2]["name"]) <= 20
        assert sum(1 for c in calls if c[0] == "PUT") == 1  # nur EIN Anlage-Aufruf
        await run.delete_nuki_code(s, "123", "auth1")
    assert ("DELETE", "/smartlock/123/auth/auth1", None) in calls


async def test_unifi_delete_visitor(aiohttp_server, monkeypatch):
    seen = []

    async def delete(request):
        seen.append(request.path)
        return web.json_response({"code": "SUCCESS"})

    app = web.Application()
    app.router.add_delete("/api/v1/developer/visitors/v9", delete)
    server = await aiohttp_server(app)
    monkeypatch.setattr(run, "UNIFI_BASE", str(server.make_url("/api/v1/developer")))
    async with aiohttp.ClientSession() as s:
        await run.delete_unifi_visitor(s, "v9")
    assert seen == ["/api/v1/developer/visitors/v9"]


async def test_scan_shows_readable_error_on_unauthorized(aiohttp_client, aiohttp_server, monkeypatch):
    """UniFi lehnt den Token ab: die Diagnoseseite antwortet mit 200 und einem
    Hinweis statt mit 502 (das ein vorgeschalteter Proxy verschlucken wuerde)."""
    async def unauthorized(request):
        return web.json_response({"code": "UNAUTHORIZED"}, status=401)

    unifi = web.Application()
    unifi.router.add_get("/api/v1/developer/door_groups/topology", unauthorized)
    server = await aiohttp_server(unifi)
    monkeypatch.setattr(run, "UNIFI_BASE", str(server.make_url("/api/v1/developer")))

    async with aiohttp.ClientSession() as s:
        client = await aiohttp_client(run.build_dashboard_app(s))
        resp = await client.get("/scan")
        text = await resp.text()
    assert resp.status == 200
    assert "401" in text and "API-Token" in text


async def test_unifi_create_rejects_error_code_with_http_200(aiohttp_server, monkeypatch):
    """UniFi Access meldet Fehler teils mit HTTP 200 und einem Fehlercode im Text.
    Das darf nicht als erfolgreich angelegter Besucher gelten."""
    async def create(request):
        return web.json_response({"code": "CODE_PARAMS_INVALID", "msg": "invalid pin", "data": None})

    app = web.Application()
    app.router.add_post("/api/v1/developer/visitors", create)
    server = await aiohttp_server(app)
    monkeypatch.setattr(run, "UNIFI_BASE", str(server.make_url("/api/v1/developer")))
    home = {"name": "Wohnung A", "door_group": "dg1", "policy": "pol1"}
    async with aiohttp.ClientSession() as s:
        try:
            await run.create_unifi_visitor(s, home, "Max", "Muster", 1900000000, 1900100000, "", "", "234567")
        except aiohttp.ClientError as e:
            assert "CODE_PARAMS_INVALID" in str(e)
        else:
            raise AssertionError("Fehlercode wurde nicht erkannt")


async def test_unifi_create_returns_id_on_success(aiohttp_server, monkeypatch):
    async def create(request):
        return web.json_response({"code": "SUCCESS", "msg": "success", "data": {"id": "v1"}})

    app = web.Application()
    app.router.add_post("/api/v1/developer/visitors", create)
    server = await aiohttp_server(app)
    monkeypatch.setattr(run, "UNIFI_BASE", str(server.make_url("/api/v1/developer")))
    home = {"name": "Wohnung A", "door_group": "dg1", "policy": "pol1"}
    async with aiohttp.ClientSession() as s:
        vid = await run.create_unifi_visitor(s, home, "Max", "Muster", 1900000000, 1900100000, "", "", "234567")
    assert vid == "v1"


async def test_scan_flags_door_id_configured_as_group(aiohttp_client, aiohttp_server, monkeypatch):
    async def topology(request):
        return web.json_response({"code": "SUCCESS", "data": [{
            "id": "grp1", "name": "All Doors",
            "resource_topologies": [{"resources": [{"id": "door1", "name": "Haustür"}]}],
        }]})

    unifi = web.Application()
    unifi.router.add_get("/api/v1/developer/door_groups/topology", topology)
    server = await aiohttp_server(unifi)
    monkeypatch.setattr(run, "UNIFI_BASE", str(server.make_url("/api/v1/developer")))
    monkeypatch.setattr(run, "homes", [{"name": "Wohnung A", "door_group": "door1", "policy": "p"}])

    async with aiohttp.ClientSession() as s:
        client = await aiohttp_client(run.build_dashboard_app(s))
        text = await (await client.get("/scan")).text()
    assert "door1 ist eine Tür-ID" in text
