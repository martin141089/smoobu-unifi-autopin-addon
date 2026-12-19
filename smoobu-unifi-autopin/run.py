import asyncio
import base64
import csv
import datetime
import hashlib
import hmac
import io
import html
import json
import logging
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractAccessLogger

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("autopin")

# DATA_DIR ist im Add-on immer /data; per Umgebungsvariable ueberschreibbar, damit die
# Tests ohne Home-Assistant-Umgebung laufen koennen.
DATA_DIR = Path(os.environ.get("AUTOPIN_DATA_DIR", "/data"))
OPTIONS_PATH = DATA_DIR / "options.json"

try:
    with OPTIONS_PATH.open("r", encoding="utf-8") as f:
        opts = json.load(f)
except (OSError, json.JSONDecodeError) as e:
    log.error("Konnte %s nicht laden: %s", OPTIONS_PATH, e)
    raise SystemExit(1)

SMOOBU_API_KEY = opts["smoobu_api_key"]
SMOOBU_API_SECRET = opts["smoobu_api_secret"]
UNIFI_IP = opts["unifi_host"]
UNIFI_TOKEN = opts["unifi_token"]
WEBHOOK_SECRET = (opts.get("webhook_secret") or "").strip()
NUKI_API_TOKEN = opts.get("nuki_api_token", "").strip()
ADMIN_EMAIL = (opts.get("admin_email") or "").strip()
# Seit 3.17 ist admin_email im Schema "str?" statt "email?": ein leeres Feld in der
# Konfiguration blockiert so nicht mehr das Speichern/Starten. Die Pruefung passiert hier.
if ADMIN_EMAIL and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", ADMIN_EMAIL):
    log.warning("admin_email ist keine gueltige E-Mail-Adresse und wird ignoriert.")
    ADMIN_EMAIL = ""
HOMES_COUNT = opts["homes_count"]
NOTIFY_ON_FAILURE = bool(opts.get("notify_on_failure", True))

HISTORY_PATH = DATA_DIR / "visitor_history.json"
HISTORY_LOCK = asyncio.Lock()

# Fuer Benachrichtigungen bei fehlgeschlagenen/nicht bestaetigten PINs wird die
# Home-Assistant-Core-API ueber den Supervisor-Proxy angesprochen (erfordert
# "homeassistant_api: true" in config.yaml, dann steht SUPERVISOR_TOKEN automatisch
# als Env-Var zur Verfuegung - kein eigener HA-Long-Lived-Token noetig).
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_API_BASE = "http://supervisor/core/api"
HA_NOTIFICATION_ID = "smoobu_autopin_failure"


async def notify_ha_failure(session, guest, home_name, reason):
    """Meldet einen fehlgeschlagenen oder dauerhaft unbestaetigten PIN an Home
    Assistant - als persistent_notification (sofort sichtbar in der HA-Glocke, ohne
    Zusatzkonfiguration) und als Event "smoobu_autopin_failed" (fuer eigene
    Automatisierungen, z.B. Push-Benachrichtigung aufs Handy). Best-effort: ein
    Fehler hier wird nur geloggt, blockiert aber nie den eigentlichen Ablauf."""
    if not NOTIFY_ON_FAILURE or not SUPERVISOR_TOKEN:
        return

    headers = {
        "Authorization": f"Bearer {SUPERVISOR_TOKEN}",
        "Content-Type": "application/json",
    }
    title = "AutoPIN: Zutritt nicht angelegt"
    message = f"{guest} ({home_name}): {reason}"

    try:
        async with session.post(
            f"{HA_API_BASE}/services/persistent_notification/create",
            headers=headers,
            json={"title": title, "message": message, "notification_id": HA_NOTIFICATION_ID},
        ) as r:
            r.raise_for_status()
    except aiohttp.ClientError as e:
        log.warning("HA-Benachrichtigung (persistent_notification) fehlgeschlagen: %s", e)

    try:
        async with session.post(
            f"{HA_API_BASE}/events/smoobu_autopin_failed",
            headers=headers,
            json={"guest": guest, "home": home_name, "reason": reason},
        ) as r:
            r.raise_for_status()
    except aiohttp.ClientError as e:
        log.warning("HA-Event 'smoobu_autopin_failed' konnte nicht gefeuert werden: %s", e)


def _normalize_time(value, fallback):
    """Validiert ein HH:MM-Zeitfeld aus der Konfiguration, faellt bei ungueltigem
    Wert auf den fallback zurueck (und loggt eine Warnung), statt spaeter beim
    Anlegen eines Besuchers abzustuerzen."""
    value = (value or "").strip()
    try:
        return datetime.datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError:
        if value:
            log.warning("Ungültige Zeitangabe '%s' in der Konfiguration - verwende %s", value, fallback)
        return fallback


DEFAULT_CHECKIN_TIME = _normalize_time(opts.get("default_checkin_time"), "15:00")
DEFAULT_CHECKOUT_TIME = _normalize_time(opts.get("default_checkout_time"), "11:00")

# Multi-Standort Konfiguration. Eine Wohnung kann UniFi Access (Door Group + Policy),
# Nuki (Smart Lock mit Keypad) oder beides gleichzeitig nutzen (z.B. zwei Tueren mit
# unterschiedlichen Systemen an derselben Wohnung) - je nachdem, welche Felder gesetzt sind.
homes = []
seen_names = set()

for i in range(1, HOMES_COUNT + 1):
    name = opts.get(f"home{i}_name", "").strip()
    if not name:
        continue
    key = name.lower()
    if key in seen_names:
        log.warning("Wohnung '%s' ist mehrfach konfiguriert - nur der erste Eintrag wird verwendet", name)
        continue
    seen_names.add(key)
    homes.append({
        "name": name,
        "policy": opts.get(f"home{i}_policy_id", "").strip(),
        "door_group": opts.get(f"home{i}_door_group_id", "").strip(),
        "nuki_smartlock_id": opts.get(f"home{i}_nuki_smartlock_id", "").strip(),
    })

if not homes:
    log.warning("Keine Wohnungen konfiguriert - Webhooks können nicht zugeordnet werden")

UNIFI_BASE = f"https://{UNIFI_IP}:12445/api/v1/developer"
UNIFI_HEADERS = {
    "Authorization": f"Bearer {UNIFI_TOKEN}",
    "Content-Type": "application/json; charset=utf-8",
}

# Smoobu HMAC-authentifizierte Public API (loest den Legacy "Api-Key" Header ab,
# der von Smoobu am 25.09.2026 abgeschaltet wird). https://docs.smoobu.com/#hmac-authentication
SMOOBU_API_HOST = "https://login.smoobu.com"

# Nuki Web API (https://api.nuki.io). Statischer API-Token (Nuki Web -> Menue -> API),
# Authentifizierung per "Authorization: Bearer <token>".
NUKI_API_HOST = "https://api.nuki.io"
NUKI_HEADERS = {
    "Authorization": f"Bearer {NUKI_API_TOKEN}",
    "Content-Type": "application/json",
}

UMLAUT_MAP = {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"}

# Smoobu schickt an dieselbe Webhook-URL ALLE Ereignistypen (Buchung neu/geaendert/
# storniert, Preis-/Verfuegbarkeits-Updates, neue Nachrichten, ...), unterschieden
# nur ueber "action". Es gibt in Smoobu keine Checkbox, um einzelne Event-Typen
# ab-/anzuwaehlen - das muss hier gefiltert werden. https://docs.smoobu.com/#webhooks
UPSERT_ACTIONS = ("newReservation", "updateReservation")
CANCEL_ACTIONS = ("cancelReservation", "deleteReservation")

# Ein Webhook-Secret unter dieser Laenge gilt als zu schwach (wird beim Start gewarnt).
MIN_WEBHOOK_SECRET_LENGTH = 24


def to_unix(date_str):
    dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    return int(time.mktime(dt.timetuple()))


def to_unix_datetime(date_str, time_str):
    dt = datetime.datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    return int(time.mktime(dt.timetuple()))


def format_ts(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def ts_to_date_time(ts):
    """Kehrt to_unix_datetime() um - liefert (Datum, Uhrzeit) als getrennte Strings
    fuer die Vorbefuellung von <input type="date"> / <input type="time">."""
    dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")


def parse_smoobu_time(value, default):
    """Smoobu liefert check-in/check-out als Uhrzeit, aber oft NULL (nur gefuellt,
    wenn der Gast das Online-Check-in-Formular ausgefuellt hat) - dann wird die
    konfigurierte Standardzeit verwendet."""
    value = str(value).strip() if value else ""
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.datetime.strptime(value, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return default


def split_name(name):
    p = name.split(" ")
    if len(p) == 1:
        return p[0], ""
    return p[0], " ".join(p[1:])


def normalize(name):
    for k, v in UMLAUT_MAP.items():
        name = name.replace(k, v)
    return name


def find_home(property_name):
    for h in homes:
        if h["name"].lower() == property_name.lower():
            return h
    return None


def find_home_by_door_group(door_group_id):
    for h in homes:
        if h["door_group"] and h["door_group"] == door_group_id:
            return h
    return None


def generate_pin():
    # Nuki-Keypads haben keine "0"-Taste, PINs bestehen daher grundsaetzlich nur aus
    # den Ziffern 1-9 - so funktioniert derselbe PIN auf UniFi- UND Nuki-Tueren.
    return "".join(secrets.choice("123456789") for _ in range(6))


def _iso_millis_utc(ts):
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_nuki_smartlock_id(value):
    """Nuki zeigt die Smart-Lock-ID je nach Quelle unterschiedlich an: die Web API
    (auch unser /nuki-locks) liefert eine Dezimalzahl, die Nuki-App/das Geraet selbst
    zeigt oft die Hex-Form (z.B. "442f2ae4") - wir akzeptieren beides."""
    try:
        return int(value, 10)
    except ValueError:
        return int(value, 16)


class NoProviderConfigured(Exception):
    """Weder UniFi Access noch Nuki ist fuer diese Wohnung konfiguriert."""


class UnifiApiError(aiohttp.ClientError):
    """UniFi Access meldet einen Fehler im Antworttext. Die Developer-API antwortet
    dabei teils mit HTTP 200 und schreibt den Fehler nur in das Feld "code"
    (z.B. CODE_PARAMS_INVALID); raise_for_status() allein erkennt das nicht."""


def _unifi_check(payload, action):
    """Prueft das "code"-Feld einer UniFi-Access-Antwort und wirft bei allem
    ausser SUCCESS einen UnifiApiError mit Code und Meldung von UniFi."""
    if not isinstance(payload, dict):
        return payload
    code = payload.get("code")
    if code is not None and str(code).upper() != "SUCCESS":
        msg = payload.get("msg") or payload.get("message") or ""
        raise UnifiApiError(f"UniFi Access {action} abgelehnt: {code} {msg}".strip())
    return payload


async def create_unifi_visitor(session, home, first, last, start_ts, end_ts, remarks, visitor_company, pin):
    """Legt einen befristeten Visitor in UniFi Access an und gibt dessen Visitor-ID
    zurueck (aus "data.id" der Antwort) - wird lokal gespeichert, um den Visitor
    spaeter (z.B. bei einer Zeitraum-Aenderung) per PUT /visitors/:id aktualisieren
    zu koennen, statt ihn neu anlegen zu muessen.

    Das optionale "email"-Feld der UniFi-Access-API ist offiziell fuer die E-Mail des
    Besuchers gedacht; wir nutzen es hier bewusst als Admin-Kontaktadresse (admin_email),
    da Smoobu-Buchungen keine verlaessliche Gaeste-E-Mail liefern und der Betreiber so als
    Ansprechpartner am Visitor-Eintrag sichtbar ist.
    """
    visitor_payload = {
        "first_name": first,
        "last_name": last,
        "remarks": remarks,
        "visitor_company": visitor_company,
        "start_time": start_ts,
        "end_time": end_ts,
        "visit_reason": "Business",
        "resources": [
            {
                "id": home["door_group"],
                "type": "door_group",
            }
        ],
        "pin_code": pin,
        "access_policy_ids": [home["policy"]],
    }
    if ADMIN_EMAIL:
        visitor_payload["email"] = ADMIN_EMAIL
    async with session.post(
        f"{UNIFI_BASE}/visitors",
        headers=UNIFI_HEADERS,
        json=visitor_payload,
        ssl=False,
    ) as r:
        r.raise_for_status()
        payload = await r.json(content_type=None)
    _unifi_check(payload, "Besucher anlegen")
    visitor_id = (payload.get("data") or {}).get("id")
    if not visitor_id:
        raise UnifiApiError("UniFi Access hat keinen Besucher angelegt (keine ID in der Antwort)")
    return visitor_id


async def update_unifi_visitor(session, home, visitor_id, first, last, start_ts, end_ts, remarks, visitor_company):
    """Aktualisiert Zeitraum (und Stammdaten) eines bestehenden UniFi-Access-Visitors
    per PUT /visitors/:id, ohne ihn neu anzulegen. Der PIN wird bewusst NICHT
    mitgeschickt: Der Update-Endpunkt kennt laut UniFi-Doku kein "pin_code"-Feld
    (dafuer gibt es die separaten Assign/Unassign-PIN-Endpunkte) - der bestehende PIN
    bleibt dadurch unangetastet erhalten.
    """
    visitor_payload = {
        "first_name": first,
        "last_name": last,
        "remarks": remarks,
        "visitor_company": visitor_company,
        "start_time": start_ts,
        "end_time": end_ts,
        "visit_reason": "Business",
        "resources": [
            {
                "id": home["door_group"],
                "type": "door_group",
            }
        ],
        "access_policy_ids": [home["policy"]],
    }
    if ADMIN_EMAIL:
        visitor_payload["email"] = ADMIN_EMAIL
    async with session.put(
        f"{UNIFI_BASE}/visitors/{visitor_id}",
        headers=UNIFI_HEADERS,
        json=visitor_payload,
        ssl=False,
    ) as r:
        r.raise_for_status()
        _unifi_check(await r.json(content_type=None), "Besucher ändern")


async def delete_unifi_visitor(session, visitor_id):
    """Loescht einen Visitor in UniFi Access (DELETE /visitors/:id) - damit ist auch
    sein PIN ungueltig. 404 (schon geloescht) gilt als Erfolg."""
    # is_force=true: laut UniFi-Access-API-Referenz noetig, um auch einen aktuell
    # gueltigen (aktiven) Visitor zu loeschen.
    async with session.delete(
        f"{UNIFI_BASE}/visitors/{visitor_id}",
        headers=UNIFI_HEADERS,
        params={"is_force": "true"},
        ssl=False,
    ) as r:
        if r.status == 404:
            return
        r.raise_for_status()
        try:
            payload = await r.json(content_type=None)
        except ValueError:
            return
        if isinstance(payload, dict) and str(payload.get("code", "")).upper() in ("CODE_NOT_EXISTS", "CODE_NOT_FOUND"):
            return
        _unifi_check(payload, "Besucher löschen")


# Wartezeiten (Sekunden) vor jedem Bestaetigungs-Lesezugriff. Wichtig: der Code wird
# nur EINMAL angelegt (ein PUT) - hier wird nur nachgelesen, ob er schon in Nukis
# Autorisierungsliste steht. Nukis Web API ist asynchron, ein Lesen direkt nach dem
# PUT findet den Code praktisch nie (das war bis 3.15 der "1. Versuch", daher die
# Log-Meldung "erst nach 2. Versuch bestaetigt" bei fast jeder Buchung). Seit 3.16
# wird deshalb erst nach 2 Sekunden das erste Mal gelesen.
NUKI_CONFIRM_RETRY_DELAYS = (2, 3, 5)


async def list_nuki_auths(session, lock_id):
    """Liefert alle Autorisierungen eines Smart Locks (GET /smartlock/{id}/auth).
    Wirft aiohttp.ClientError bei Fehlern."""
    async with session.get(f"{NUKI_API_HOST}/smartlock/{lock_id}/auth", headers=NUKI_HEADERS) as r:
        r.raise_for_status()
        auths = await r.json()
    return auths if isinstance(auths, list) else []


def _code_matches(auth, pin):
    try:
        return auth.get("code") == int(pin)
    except (TypeError, ValueError):
        return False


async def _find_nuki_auth(session, lock_id, pin, start_ts=None):
    """Sucht die Autorisierung mit dem angegebenen Code in Nukis Autorisierungsliste.
    Ist start_ts angegeben, wird eine Autorisierung mit passendem allowedFromDate
    bevorzugt (schuetzt davor, einen alten, noch nicht geloeschten Code mit
    zufaellig gleicher Ziffernfolge fuer den neuen zu halten). Gibt das Auth-Objekt
    (inkl. "id") zurueck, wenn gefunden und ohne Fehler, sonst None."""
    try:
        auths = await list_nuki_auths(session, lock_id)
    except aiohttp.ClientError as e:
        log.warning("Nuki-Bestätigung konnte nicht abgerufen werden (Smartlock %s): %s", lock_id, e)
        return None

    candidates = [a for a in auths if _code_matches(a, pin)]
    if start_ts is not None:
        expected_from = _iso_millis_utc(start_ts)
        exact = [a for a in candidates if a.get("allowedFromDate") == expected_from]
        if exact:
            candidates = exact
    match = candidates[0] if candidates else None
    if match is None:
        return None
    if match.get("error"):
        log.warning("Nuki meldet Fehler für Code auf Smartlock %s: %s", lock_id, match.get("error"))
        return None
    return match


async def delete_nuki_code(session, smartlock_id, auth_id):
    """Loescht eine Keypad-Autorisierung (DELETE /smartlock/{id}/auth/{authId}).
    Wirft aiohttp.ClientError bei Fehlern; 404 (schon weg) gilt als Erfolg."""
    lock_id = _parse_nuki_smartlock_id(smartlock_id)
    async with session.delete(
        f"{NUKI_API_HOST}/smartlock/{lock_id}/auth/{auth_id}", headers=NUKI_HEADERS,
    ) as r:
        if r.status == 404:
            return
        r.raise_for_status()


async def generate_unique_pin(session, home):
    """Erzeugt einen PIN, der weder in der lokalen Historie noch (falls Nuki
    konfiguriert) auf dem Smart Lock schon vergeben ist. Doppelte Codes auf einem
    Keypad lehnt Nuki ab bzw. sie wuerden die Bestaetigung verwechseln."""
    taken = {str(e.get("pin")) for e in _load_history() if e.get("home") == home["name"]}
    if home.get("nuki_smartlock_id"):
        try:
            lock_id = _parse_nuki_smartlock_id(home["nuki_smartlock_id"])
            for a in await list_nuki_auths(session, lock_id):
                if a.get("code") is not None:
                    taken.add(str(a.get("code")))
        except (aiohttp.ClientError, ValueError) as e:
            log.warning("Vergebene Nuki-Codes konnten nicht geprüft werden (Wohnung %s): %s", home["name"], e)
    for _ in range(50):
        pin = generate_pin()
        if pin not in taken:
            return pin
    return generate_pin()


async def create_nuki_code(session, smartlock_id, pin, name, start_ts, end_ts):
    """Legt einen befristeten Keypad-Code auf einem Nuki Smart Lock an und prueft
    anschliessend mit mehreren Versuchen, ob er tatsaechlich in Nukis
    Autorisierungsliste ankommt.

    Erfordert ein physisches Nuki Keypad am Smart Lock - ohne Keypad kann kein Code
    eingegeben werden. type 13 = Keypad-Code. "smartlockIds" ist ein Array (nicht
    "smartlockId" als Einzelwert) und "name" ist auf ca. 20 Zeichen begrenzt - beides
    gemaess einem geloesten Nuki-Forum-Thread mit funktionierendem Beispiel-Body
    (https://developer.nuki.io/t/422-error-when-creating-type-13-authorization-via-web-api-keypad-2/35593).

    Nukis Web API ist laut Nuki-Entwicklerteam asynchron: ein 2xx auf den PUT-Request
    bestaetigt nur die Annahme, nicht dass der Code tatsaechlich am Schloss ankommt
    (https://developer.nuki.io/t/oauth2-api-integration-seems-accepted-but-no-keypad-
    codes-created-redirect-uri-cant-be-saved-500-error/35811). Ein offizieller
    Push-Status dazu existiert nur ueber Nukis "Advanced API" (separater
    Freigabeprozess + OAuth2 + eigener Webhook-Empfaenger) und ist fuer den simplen
    statischen API-Token, den dieses Add-on nutzt, nicht verfuegbar. Deshalb wird
    stattdessen per GET wiederholt geprueft (Zeitplan: NUKI_CONFIRM_RETRY_DELAYS),
    ob der Code in der Autorisierungsliste des Smart Locks erscheint. Gibt True
    zurueck, sobald bestaetigt (zusammen mit der Auth-ID - wird lokal gespeichert, um
    die Autorisierung spaeter per POST /smartlock/{id}/auth/{authId} aktualisieren zu
    koennen, statt sie neu anzulegen), sonst (False, None) nach dem letzten Versuch
    (kein Fehler - dann ist unklar, ob es eine laengere Sync-Verzoegerung ist oder der
    Code wirklich fehlt).
    """
    lock_id = _parse_nuki_smartlock_id(smartlock_id)
    body = {
        "smartlockIds": [lock_id],
        "name": name[:20],
        "code": int(pin),
        "type": 13,
        "allowedFromDate": _iso_millis_utc(start_ts),
        "allowedUntilDate": _iso_millis_utc(end_ts),
        # Laut offizieller Nuki-API-Referenz ist allowedWeekDays "mandatory for
        # setting time-limited access" - ohne dieses Feld wird die Datumsgrenze
        # (allowedFromDate/allowedUntilDate) von Nuki NICHT durchgesetzt und der Code
        # bleibt dauerhaft aktiv. 127 = alle Wochentage erlaubt (keine zusaetzliche
        # Wochentags-Einschraenkung, nur die Datumsgrenze zaehlt).
        "allowedWeekDays": 127,
    }
    async with session.put(
        f"{NUKI_API_HOST}/smartlock/auth",
        headers=NUKI_HEADERS,
        json=body,
    ) as r:
        r.raise_for_status()

    waited = 0
    for delay in NUKI_CONFIRM_RETRY_DELAYS:
        await asyncio.sleep(delay)
        waited += delay
        match = await _find_nuki_auth(session, lock_id, pin, start_ts)
        if match:
            log.info("Nuki-Code auf Smartlock %s nach ca. %d s bestätigt", lock_id, waited)
            return True, match.get("id")

    return False, None


async def update_nuki_code(session, smartlock_id, auth_id, name, start_ts, end_ts):
    """Aktualisiert Zeitraum (und Namen) einer bestehenden Nuki-Keypad-Autorisierung
    per POST /smartlock/{smartlockId}/auth/{authId}, ohne einen neuen Code anzulegen -
    der PIN selbst bleibt dadurch unveraendert. Wie beim Anlegen ist auch dieser
    Endpunkt laut Nukis eigener API-Beschreibung asynchron, daher dieselbe
    Retry-Bestaetigung wie bei create_nuki_code().

    Gibt True zurueck, sobald der neue Zeitraum bestaetigt wurde, sonst False.
    """
    lock_id = _parse_nuki_smartlock_id(smartlock_id)
    body = {
        "name": name[:20],
        "allowedFromDate": _iso_millis_utc(start_ts),
        "allowedUntilDate": _iso_millis_utc(end_ts),
        # Siehe Kommentar in create_nuki_code() - ohne allowedWeekDays wird die
        # Datumsgrenze von Nuki nicht durchgesetzt.
        "allowedWeekDays": 127,
    }
    async with session.post(
        f"{NUKI_API_HOST}/smartlock/{lock_id}/auth/{auth_id}",
        headers=NUKI_HEADERS,
        json=body,
    ) as r:
        r.raise_for_status()

    expected_from = body["allowedFromDate"]
    expected_until = body["allowedUntilDate"]
    waited = 0
    for delay in NUKI_CONFIRM_RETRY_DELAYS:
        await asyncio.sleep(delay)
        waited += delay
        try:
            async with session.get(
                f"{NUKI_API_HOST}/smartlock/{lock_id}/auth/{auth_id}", headers=NUKI_HEADERS,
            ) as r:
                r.raise_for_status()
                current = await r.json()
        except aiohttp.ClientError as e:
            log.warning("Nuki-Update-Bestaetigung konnte nicht abgerufen werden (Auth %s): %s", auth_id, e)
            continue
        if current.get("error"):
            log.warning("Nuki meldet Fehler für Auth %s: %s", auth_id, current.get("error"))
            return False
        if current.get("allowedFromDate") == expected_from and current.get("allowedUntilDate") == expected_until:
            log.info("Nuki-Zeitraum-Update für Auth %s nach ca. %d s bestätigt", auth_id, waited)
            return True

    return False


# Die kurze synchrone Pruefung (NUKI_CONFIRM_RETRY_DELAYS, max. 8s) reicht oft nicht:
# Nukis Bridge synct nicht sofort, sondern erst beim naechsten Poll-Intervall mit der
# Cloud (laut Nuki-Forum typischerweise alle paar zehn Sekunden bis wenige Minuten) -
# der Code kommt also meistens trotzdem an, nur zeitversetzt. Statt den Nutzer dafuer
# im Browser warten zu lassen, wird im Hintergrund bis zu NUKI_BACKGROUND_RETRY_MINUTES
# lang weitergeprueft; bestaetigt sich der Code doch noch, korrigiert sich der
# Historie-Eintrag automatisch, ohne dass der Nutzer etwas tun muss.
NUKI_BACKGROUND_RETRY_INTERVAL = 20
NUKI_BACKGROUND_RETRY_MINUTES = 5


async def _apply_nuki_confirmation(auth_id, entry_id=None, home_name=None, pin=None, start_ts=None, end_ts=None):
    """Traegt eine nachtraeglich (im Hintergrund) bestaetigte Nuki-Auth-ID in den
    passenden Historie-Eintrag ein und entfernt den "(unbestätigt)"-Zusatz aus der
    Systemliste. Der Eintrag wird per entry_id gefunden (Zeitraum-Update-Fall) oder,
    falls die noch nicht existiert (frische Anlage - record_visit() laeuft erst nach
    create_access_for_home()), ueber Wohnung+PIN+Zeitraum als Ersatzschluessel."""
    async with HISTORY_LOCK:
        entries = _load_history()
        for e in entries:
            if entry_id:
                if e.get("entry_id") != entry_id:
                    continue
            elif not (
                e.get("home") == home_name and e.get("pin") == pin
                and e.get("start_ts") == start_ts and e.get("end_ts") == end_ts
            ):
                continue
            e["nuki_auth_id"] = auth_id
            e["systems"] = ["Nuki" if s.startswith("Nuki") else s for s in e.get("systems", [])]
            break
        _save_history(entries)


async def _reconfirm_nuki_later(session, lock_id, pin, first, last, home_name, start_ts, end_ts):
    """Hintergrund-Pruefung fuer eine frisch angelegte, zunaechst unbestaetigte
    Nuki-Autorisierung (siehe Kommentar bei NUKI_BACKGROUND_RETRY_INTERVAL)."""
    deadline = time.time() + NUKI_BACKGROUND_RETRY_MINUTES * 60
    while time.time() < deadline:
        await asyncio.sleep(NUKI_BACKGROUND_RETRY_INTERVAL)
        auth = await _find_nuki_auth(session, lock_id, pin, start_ts)
        if auth and auth.get("id"):
            log.info(
                "Nuki-Code für %s %s (Wohnung %s) im Hintergrund nachträglich bestätigt", first, last, home_name,
            )
            await _apply_nuki_confirmation(
                auth["id"], home_name=home_name, pin=pin, start_ts=start_ts, end_ts=end_ts,
            )
            return
    log.warning(
        "Nuki-Code für %s %s (Wohnung %s) auch nach %d Minuten Hintergrund-Prüfung nicht bestätigt - "
        "bitte manuell im Nuki-Account prüfen",
        first, last, home_name, NUKI_BACKGROUND_RETRY_MINUTES,
    )
    await notify_ha_failure(
        session, f"{first} {last}".strip(), home_name,
        f"Nuki-Code wurde angenommen, aber auch nach {NUKI_BACKGROUND_RETRY_MINUTES} Minuten Prüfung nicht "
        "bestätigt - bitte manuell im Nuki-Account prüfen.",
    )


async def _reconfirm_nuki_update_later(session, lock_id, auth_id, expected_from, expected_until, first, last, home_name, entry_id):
    """Hintergrund-Pruefung fuer ein zunaechst unbestaetigtes Nuki-Zeitraum-Update
    (siehe Kommentar bei NUKI_BACKGROUND_RETRY_INTERVAL) - geprueft wird hier der
    Soll-Zeitraum der bekannten Auth-ID, nicht nur reine Code-Praesenz."""
    deadline = time.time() + NUKI_BACKGROUND_RETRY_MINUTES * 60
    while time.time() < deadline:
        await asyncio.sleep(NUKI_BACKGROUND_RETRY_INTERVAL)
        try:
            async with session.get(
                f"{NUKI_API_HOST}/smartlock/{lock_id}/auth/{auth_id}", headers=NUKI_HEADERS,
            ) as r:
                r.raise_for_status()
                current = await r.json()
        except aiohttp.ClientError as e:
            log.warning("Nuki-Hintergrund-Bestätigung (Update) fehlgeschlagen (Auth %s): %s", auth_id, e)
            continue
        if current.get("error"):
            continue
        if current.get("allowedFromDate") == expected_from and current.get("allowedUntilDate") == expected_until:
            log.info(
                "Nuki-Zeitraum-Update für %s %s (Wohnung %s) im Hintergrund nachträglich bestätigt",
                first, last, home_name,
            )
            await _apply_nuki_confirmation(auth_id, entry_id=entry_id)
            return
    log.warning(
        "Nuki-Zeitraum-Update für %s %s (Wohnung %s) auch nach %d Minuten Hintergrund-Prüfung nicht bestätigt - "
        "bitte manuell im Nuki-Account prüfen",
        first, last, home_name, NUKI_BACKGROUND_RETRY_MINUTES,
    )
    await notify_ha_failure(
        session, f"{first} {last}".strip(), home_name,
        f"Nuki-Zeitraum-Update wurde angenommen, aber auch nach {NUKI_BACKGROUND_RETRY_MINUTES} Minuten Prüfung "
        "nicht bestätigt - bitte manuell im Nuki-Account prüfen.",
    )


UNIFI = "UniFi Access"
NUKI = "Nuki"


def configured_systems(home):
    """Systeme, die fuer eine Wohnung konfiguriert sind."""
    systems = []
    if home["door_group"] and home["policy"]:
        systems.append(UNIFI)
    if home["nuki_smartlock_id"]:
        systems.append(NUKI)
    return systems


def missing_systems(home, entry):
    """Konfigurierte Systeme, fuer die ein Historie-Eintrag noch keinen (auch keinen
    unbestaetigten) Zutritt hat - z.B. weil die Anlage dort beim ersten Webhook
    fehlgeschlagen ist."""
    have = entry.get("systems", [])
    missing = []
    for system in configured_systems(home):
        if not any(s == system or s.startswith(f"{system} ") for s in have):
            missing.append(system)
    return missing


async def create_access_for_home(
    session, home, first, last, start_ts, end_ts, remarks, visitor_company, pin=None, only=None,
):
    """Legt Zutritt fuer eine Wohnung an - bei UniFi Access und/oder Nuki, je nachdem
    was fuer sie konfiguriert ist (eine Wohnung kann z.B. eine UniFi-Tuer und eine
    Nuki-Tuer gleichzeitig haben). Beide Systeme bekommen denselben PIN.

    Gibt (pin, erfolgreich, unbestaetigt, fehlgeschlagen, unifi_visitor_id,
    nuki_auth_id) zurueck. "erfolgreich"/"unbestaetigt"/"fehlgeschlagen" sind Listen
    der betroffenen Systemnamen. "unbestaetigt" betrifft nur Nuki (asynchrone API -
    der Code wurde angenommen, ist aber nicht sicher bestaetigt) und zaehlt NICHT als
    Fehlschlag, blockiert also z.B. nicht die PIN-Rueckschreibung an Smoobu. Die
    beiden IDs werden lokal gespeichert, um Zeitraum-Aenderungen spaeter per Update
    statt Neuanlage durchfuehren zu koennen (None, wenn das jeweilige System nicht
    konfiguriert ist oder die ID nicht ermittelt werden konnte). Wird nichts
    konfiguriert gefunden, wird NoProviderConfigured geworfen.

    pin: vorgegebener PIN (z.B. wenn ein fehlendes System fuer einen bestehenden
    Zutritt nachgeholt wird), sonst wird ein freier PIN erzeugt.
    only: optional Liste der Systeme, die angelegt werden sollen (Standard: alle
    konfigurierten).
    """
    if pin is None:
        pin = await generate_unique_pin(session, home)
    wanted = set(only) if only is not None else set(configured_systems(home))
    succeeded = []
    unconfirmed = []
    failed = []
    unifi_visitor_id = None
    nuki_auth_id = None

    if UNIFI in wanted and home["door_group"] and home["policy"]:
        try:
            unifi_visitor_id = await create_unifi_visitor(
                session, home, first, last, start_ts, end_ts, remarks, visitor_company, pin,
            )
            succeeded.append("UniFi Access")
        except aiohttp.ClientError as e:
            log.error("UniFi Visitor-Erstellung fehlgeschlagen (Wohnung %s): %s", home["name"], e)
            failed.append(f"UniFi Access ({e})")
            await notify_ha_failure(
                session, f"{first} {last}".strip(), home["name"], f"UniFi Access fehlgeschlagen: {e}",
            )

    if NUKI in wanted and home["nuki_smartlock_id"]:
        try:
            nuki_name = f"{first} {last}".strip() or remarks
            confirmed, nuki_auth_id = await create_nuki_code(
                session, home["nuki_smartlock_id"], pin, nuki_name, start_ts, end_ts,
            )
            if confirmed:
                succeeded.append("Nuki")
            else:
                log.warning(
                    "Nuki-Code wurde angenommen, aber nicht sofort bestätigt (Wohnung %s) - Bridge synct "
                    "ggf. verzögert, Prüfung läuft im Hintergrund bis zu %d Minuten weiter",
                    home["name"], NUKI_BACKGROUND_RETRY_MINUTES,
                )
                unconfirmed.append("Nuki")
                asyncio.create_task(_reconfirm_nuki_later(
                    session, _parse_nuki_smartlock_id(home["nuki_smartlock_id"]), pin, first, last,
                    home["name"], start_ts, end_ts,
                ))
        except (aiohttp.ClientError, ValueError) as e:
            log.error("Nuki-Code-Erstellung fehlgeschlagen (Wohnung %s): %s", home["name"], e)
            failed.append(f"Nuki ({e})")
            await notify_ha_failure(session, f"{first} {last}".strip(), home["name"], f"Nuki fehlgeschlagen: {e}")

    if not succeeded and not unconfirmed and not failed:
        raise NoProviderConfigured(f"Für Wohnung '{home['name']}' ist weder UniFi Access noch Nuki konfiguriert")

    return pin, succeeded, unconfirmed, failed, unifi_visitor_id, nuki_auth_id


async def update_access_for_home(session, home, entry, first, last, start_ts, end_ts, remarks, visitor_company):
    """Aktualisiert den Zeitraum eines bereits bestehenden Zutritts (UniFi Access
    und/oder Nuki) anhand der in der lokalen Historie gespeicherten IDs, ohne den PIN
    zu aendern. Systeme, fuer die keine gespeicherte ID vorliegt (z.B. Alteintraege
    von vor dieser Funktion), werden uebersprungen und tauchen weder in "erfolgreich"
    noch in "fehlgeschlagen" auf.

    Gibt (erfolgreich, unbestaetigt, fehlgeschlagen) zurueck, analog zu
    create_access_for_home().
    """
    succeeded = []
    unconfirmed = []
    failed = []

    unifi_visitor_id = entry.get("unifi_visitor_id")
    if unifi_visitor_id and home["door_group"] and home["policy"]:
        try:
            await update_unifi_visitor(
                session, home, unifi_visitor_id, first, last, start_ts, end_ts, remarks, visitor_company,
            )
            succeeded.append("UniFi Access")
        except aiohttp.ClientError as e:
            log.error("UniFi Visitor-Update fehlgeschlagen (Wohnung %s): %s", home["name"], e)
            failed.append(f"UniFi Access ({e})")
            await notify_ha_failure(
                session, f"{first} {last}".strip(), home["name"], f"UniFi Access Update fehlgeschlagen: {e}",
            )

    nuki_auth_id = entry.get("nuki_auth_id")
    if (
        not nuki_auth_id and home["nuki_smartlock_id"] and entry.get("pin")
        and any(s.startswith(NUKI) for s in entry.get("systems", []))
    ):
        # Code war beim Anlegen noch unbestaetigt und die Auth-ID ist deshalb nicht
        # gespeichert - ueber den PIN suchen, sonst bliebe der alte Zeitraum aktiv.
        try:
            auth = await _find_nuki_auth(
                session, _parse_nuki_smartlock_id(home["nuki_smartlock_id"]), entry["pin"], entry.get("start_ts"),
            )
        except ValueError:
            auth = None
        if auth and auth.get("id"):
            nuki_auth_id = auth["id"]
            if entry.get("entry_id"):
                await patch_history_entry(entry["entry_id"], nuki_auth_id=nuki_auth_id)
        else:
            failed.append(f"{NUKI} (Code nicht gefunden - Zeitraum nicht geändert)")
    if nuki_auth_id and home["nuki_smartlock_id"]:
        try:
            nuki_name = f"{first} {last}".strip() or remarks
            confirmed = await update_nuki_code(
                session, home["nuki_smartlock_id"], nuki_auth_id, nuki_name, start_ts, end_ts,
            )
            if confirmed:
                succeeded.append("Nuki")
            else:
                log.warning(
                    "Nuki-Zeitraum-Update wurde angenommen, aber nicht sofort bestätigt (Wohnung %s) - Bridge "
                    "synct ggf. verzögert, Prüfung läuft im Hintergrund bis zu %d Minuten weiter",
                    home["name"], NUKI_BACKGROUND_RETRY_MINUTES,
                )
                unconfirmed.append("Nuki")
                asyncio.create_task(_reconfirm_nuki_update_later(
                    session, _parse_nuki_smartlock_id(home["nuki_smartlock_id"]), nuki_auth_id,
                    _iso_millis_utc(start_ts), _iso_millis_utc(end_ts), first, last, home["name"],
                    entry.get("entry_id"),
                ))
        except (aiohttp.ClientError, ValueError) as e:
            log.error("Nuki-Zeitraum-Update fehlgeschlagen (Wohnung %s): %s", home["name"], e)
            failed.append(f"Nuki ({e})")
            await notify_ha_failure(
                session, f"{first} {last}".strip(), home["name"], f"Nuki-Zeitraum-Update fehlgeschlagen: {e}",
            )

    return succeeded, unconfirmed, failed


async def revoke_access_for_home(session, home, entry):
    """Entzieht einen bestehenden Zutritt (Stornierung oder manuelles Loeschen im
    Dashboard): UniFi-Visitor loeschen und Nuki-Code loeschen. Ist die Nuki-Auth-ID
    nicht bekannt (Code war beim Anlegen noch unbestaetigt), wird sie ueber den PIN
    gesucht.

    Gibt (entfernt, fehlgeschlagen) als Listen von Systemnamen zurueck."""
    removed = []
    failed = []
    guest = f"{entry.get('first_name', '')} {entry.get('last_name', '')}".strip()

    visitor_id = entry.get("unifi_visitor_id")
    if visitor_id:
        try:
            await delete_unifi_visitor(session, visitor_id)
            removed.append(UNIFI)
        except aiohttp.ClientError as e:
            log.error("UniFi-Visitor konnte nicht gelöscht werden (Wohnung %s): %s", home["name"], e)
            failed.append(f"{UNIFI} ({e})")
    elif any(s.startswith(UNIFI) for s in entry.get("systems", [])):
        failed.append(f"{UNIFI} (Visitor-ID unbekannt - bitte in UniFi Access manuell löschen)")

    has_nuki = any(s.startswith(NUKI) for s in entry.get("systems", [])) or entry.get("nuki_auth_id")
    if has_nuki and home["nuki_smartlock_id"]:
        try:
            auth_id = entry.get("nuki_auth_id")
            if not auth_id and entry.get("pin"):
                auth = await _find_nuki_auth(
                    session, _parse_nuki_smartlock_id(home["nuki_smartlock_id"]), entry["pin"], entry.get("start_ts"),
                )
                auth_id = auth.get("id") if auth else None
            if auth_id:
                await delete_nuki_code(session, home["nuki_smartlock_id"], auth_id)
                removed.append(NUKI)
            else:
                # Nicht in Nukis Liste = am Schloss nichts zu loeschen. Kein Fehler (sonst
                # wuerde Smoobu ewig wiederholen), aber zur Sicherheit melden.
                log.warning("Nuki-Code zum Löschen nicht gefunden (Wohnung %s) - bitte im Nuki-Account prüfen",
                            home["name"])
                await notify_ha_failure(
                    session, guest, home["name"],
                    "Zutritt entzogen, Nuki-Code war aber nicht auffindbar - bitte im Nuki-Account prüfen.",
                )
                removed.append(NUKI)
        except (aiohttp.ClientError, ValueError) as e:
            log.error("Nuki-Code konnte nicht gelöscht werden (Wohnung %s): %s", home["name"], e)
            failed.append(f"{NUKI} ({e})")

    if failed:
        await notify_ha_failure(
            session, guest, home["name"], f"Zutritt konnte nicht vollständig entzogen werden: {'; '.join(failed)}",
        )
    return removed, failed


def _load_history():
    if not HISTORY_PATH.exists():
        return []
    try:
        with HISTORY_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning("Besucher-Historie konnte nicht geladen werden: %s", e)
        return []


def _save_history(entries):
    try:
        tmp_path = HISTORY_PATH.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, HISTORY_PATH)
    except OSError as e:
        log.warning("Besucher-Historie konnte nicht gespeichert werden: %s", e)


async def record_visit(
    home_name, first, last, pin, start_ts, end_ts, systems, source, booking_id=None,
    unifi_visitor_id=None, nuki_auth_id=None,
):
    """Speichert einen angelegten Besucher lokal (persistent unter /data), damit das
    Dashboard eine Uebersicht zeigen kann - UniFi gibt den PIN nach dem Anlegen nicht
    mehr im Klartext zurueck, daher ist das die einzige Quelle dafuer. Es werden nur
    aktuelle/kommende Eintraege behalten (Abreise in der Zukunft); abgelaufene werden
    bei jedem Aufruf automatisch entfernt.

    unifi_visitor_id/nuki_auth_id werden mitgespeichert, damit der Zeitraum dieses
    Besuchers spaeter im Dashboard geaendert werden kann (per Update statt Neuanlage).
    Gibt die neu vergebene entry_id zurueck, ueber die der Eintrag spaeter im
    Dashboard wiedergefunden werden kann.
    """
    entry_id = uuid.uuid4().hex
    async with HISTORY_LOCK:
        entries = _load_history()
        now = time.time()
        entries = [e for e in entries if e.get("end_ts", 0) >= now]
        entries.append({
            "entry_id": entry_id,
            "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "home": home_name,
            "first_name": first,
            "last_name": last,
            "pin": pin,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "systems": systems,
            "source": source,
            "booking_id": booking_id,
            "unifi_visitor_id": unifi_visitor_id,
            "nuki_auth_id": nuki_auth_id,
        })
        entries.sort(key=lambda e: e["start_ts"])
        _save_history(entries)
    return entry_id


async def update_history_entry(entry_id, start_ts, end_ts, systems):
    """Aktualisiert Zeitraum und System-Status eines bestehenden Historie-Eintrags
    nach einer erfolgreichen Zeitraum-Aenderung. Unbekannte entry_id ist ein
    stiller No-Op (Eintrag kann inzwischen abgelaufen und automatisch entfernt
    worden sein)."""
    async with HISTORY_LOCK:
        entries = _load_history()
        for e in entries:
            if e.get("entry_id") == entry_id:
                e["start_ts"] = start_ts
                e["end_ts"] = end_ts
                e["systems"] = systems
                break
        now = time.time()
        entries = [e for e in entries if e.get("end_ts", 0) >= now]
        entries.sort(key=lambda e: e["start_ts"])
        _save_history(entries)


async def find_history_by_booking(booking_id):
    """Neuester Historie-Eintrag zu einer Smoobu-Buchungs-ID (oder None)."""
    if booking_id in (None, ""):
        return None
    matches = [e for e in await get_current_history() if str(e.get("booking_id")) == str(booking_id)]
    return matches[-1] if matches else None


async def patch_history_entry(entry_id, **fields):
    """Setzt einzelne Felder eines Historie-Eintrags."""
    async with HISTORY_LOCK:
        entries = _load_history()
        for e in entries:
            if e.get("entry_id") == entry_id:
                e.update(fields)
                break
        _save_history(entries)


async def remove_history_entry(entry_id):
    async with HISTORY_LOCK:
        entries = [e for e in _load_history() if e.get("entry_id") != entry_id]
        _save_history(entries)


# Ein Lock pro Smoobu-Buchung: Smoobu schickt bei laengerer Verarbeitung (Nuki-
# Bestaetigung dauert mehrere Sekunden) oder bei Fehlern dieselbe Nachricht erneut.
# Ohne Lock koennten zwei parallele Zustellungen denselben Gast doppelt anlegen.
_BOOKING_LOCKS = {}


def booking_lock(booking_id):
    key = str(booking_id)
    lock = _BOOKING_LOCKS.get(key)
    if lock is None:
        lock = _BOOKING_LOCKS[key] = asyncio.Lock()
    return lock


async def get_current_history():
    async with HISTORY_LOCK:
        entries = _load_history()
        now = time.time()
        current = [e for e in entries if e.get("end_ts", 0) >= now]
        if len(current) != len(entries):
            _save_history(current)
        current.sort(key=lambda e: e["start_ts"])
        return current


def _csv_cell(value):
    """Zellwert fuer den CSV-Export. Werte, die mit = + - @ beginnen, bekommen ein
    fuehrendes Apostroph, damit Excel einen Gastnamen nie als Formel ausfuehrt."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    return text


CSV_COLUMNS = (
    "Gast", "Wohnung", "PIN", "Anreise", "Abreise", "System(e)", "Quelle",
    "Smoobu-Buchung", "UniFi-Visitor-ID", "Nuki-Auth-ID",
)


def history_to_csv(entries):
    """Besucherliste als CSV (Semikolon, UTF-8 mit BOM - oeffnet so direkt in Excel)."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for e in entries:
        name = f"{e.get('first_name', '')} {e.get('last_name', '')}".strip()
        start, end = e.get("start_ts"), e.get("end_ts")
        writer.writerow([_csv_cell(v) for v in (
            name, e.get("home"), e.get("pin"),
            format_ts(start) if start else "", format_ts(end) if end else "",
            ", ".join(e.get("systems") or []), e.get("source"),
            e.get("booking_id"), e.get("unifi_visitor_id"), e.get("nuki_auth_id"),
        )])
    return "\ufeff" + buf.getvalue()


async def export_csv(request):
    """GET /export.csv: aktuelle & kommende Besucher (inkl. PIN) zum Sichern vor einem
    Update. Nur ueber Ingress erreichbar, wie das ganze Dashboard."""
    session = request.app["http"]
    entries = await build_display_history(session)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
    return web.Response(
        text=history_to_csv(entries),
        content_type="text/csv", charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="autopin-besucher-{stamp}.csv"',
            "Cache-Control": "no-store",
        },
    )


async def find_history_entry(entry_id):
    """Sucht einen einzelnen Historie-Eintrag anhand seiner entry_id (fuer die
    Bearbeiten-Ansicht im Dashboard)."""
    for e in await get_current_history():
        if e.get("entry_id") == entry_id:
            return e
    return None


async def fetch_unifi_visitors(session):
    """Holt alle Visitors direkt aus UniFi Access (paginiert), inklusive solcher, die
    nicht ueber dieses Add-on angelegt wurden (z.B. manuell in der UniFi-App, oder von
    vor Einfuehrung der lokalen Besucher-Historie)."""
    visitors = []
    page_num = 1
    while True:
        async with session.get(
            f"{UNIFI_BASE}/visitors",
            headers=UNIFI_HEADERS,
            params={"page_num": page_num, "page_size": 100},
            ssl=False,
        ) as r:
            r.raise_for_status()
            payload = await r.json()
        page = payload.get("data", [])
        visitors.extend(page)
        if len(page) < 100 or page_num >= 20:
            break
        page_num += 1
    return visitors


async def build_display_history(session):
    """Besucher-Uebersicht fuers Dashboard: lokale Historie (mit echtem PIN, von
    diesem Add-on angelegt) ergaenzt um Visitors, die zwar aktuell/kommend in UniFi
    Access existieren, aber nicht in der lokalen Historie stehen (z.B. manuell in der
    UniFi-App angelegt oder von vor Einfuehrung dieser Funktion). Fuer diese ist der
    PIN nicht auslesbar, da UniFi Access seit einiger Zeit nur noch ein Token statt
    des Klartext-PINs zurueckgibt - er wird daher als "unbekannt" markiert. Schlaegt
    der UniFi-Abruf fehl, wird einfach nur die lokale Historie gezeigt (best-effort)."""
    history = await get_current_history()

    if not any(h["door_group"] and h["policy"] for h in homes):
        return history

    try:
        raw_visitors = await fetch_unifi_visitors(session)
    except aiohttp.ClientError as e:
        log.warning("UniFi-Visitors konnten nicht fürs Dashboard geladen werden: %s", e)
        return history

    now = time.time()
    known_keys = {
        (e.get("first_name", "").strip().lower(), e.get("last_name", "").strip().lower(),
         e.get("start_ts"), e.get("end_ts"))
        for e in history
    }

    extras = []
    for v in raw_visitors:
        start_time = v.get("start_time")
        end_time = v.get("end_time")
        if not start_time or not end_time or end_time < now:
            continue
        first = (v.get("first_name") or "").strip()
        last = (v.get("last_name") or "").strip()
        key = (first.lower(), last.lower(), start_time, end_time)
        if key in known_keys:
            continue

        home_name = "-"
        for res in (v.get("resources") or []):
            home = find_home_by_door_group(res.get("id"))
            if home:
                home_name = home["name"]
                break

        extras.append({
            "home": home_name,
            "first_name": first,
            "last_name": last,
            "pin": "unbekannt",
            "start_ts": start_time,
            "end_ts": end_time,
            "systems": ["UniFi Access"],
            "source": "Nur in UniFi (nicht über Add-on angelegt)",
        })

    merged = history + extras
    merged.sort(key=lambda e: e.get("start_ts") or 0)
    return merged


async def backfill_history_ids(session):
    """Verknuepft bestehende Historie-Eintraege (angelegt vor Einfuehrung der
    Bearbeiten-Funktion in 3.12.0 - denen also entry_id/unifi_visitor_id/nuki_auth_id
    fehlen) nachtraeglich mit ihrer echten Provider-ID, indem sie in UniFi Access
    anhand von Name+Zeitraum und in Nuki anhand des PIN-Codes wiedergefunden werden.
    Danach lassen sie sich wie neu angelegte Besucher im Dashboard bearbeiten.

    Betrifft ausschliesslich echte, vom Add-on selbst angelegte Historie-Eintraege -
    die rein zur Anzeige zusammengemischten "Nur in UniFi"-Eintraege (PIN "unbekannt")
    aus build_display_history() stehen nicht in der lokalen Datei und werden hier gar
    nicht erst gesehen.

    Gibt (verknuepft, unvollstaendig) zurueck - Anzahl der Eintraege, die durch diesen
    Lauf vollstaendig bearbeitbar wurden, bzw. bei denen weiterhin mindestens eine
    Provider-ID fehlt (z.B. weil der Visitor/Code in der Zwischenzeit geloescht wurde).
    """
    entries = await get_current_history()

    needs_unifi = any(
        "UniFi Access" in e.get("systems", []) and not e.get("unifi_visitor_id")
        for e in entries
    )
    raw_unifi_visitors = []
    if needs_unifi:
        try:
            raw_unifi_visitors = await fetch_unifi_visitors(session)
        except aiohttp.ClientError as e:
            log.warning("UniFi-Visitors konnten für Verknüpfung nicht geladen werden: %s", e)

    updates = {}
    fully_linked = 0
    still_incomplete = 0

    for e in entries:
        was_editable = bool(e.get("entry_id")) and bool(e.get("unifi_visitor_id") or e.get("nuki_auth_id"))
        if was_editable:
            continue

        key = (
            e.get("first_name", "").strip().lower(), e.get("last_name", "").strip().lower(),
            e.get("start_ts"), e.get("end_ts"),
        )
        fields = {}

        if "UniFi Access" in e.get("systems", []) and not e.get("unifi_visitor_id"):
            match = next((
                v for v in raw_unifi_visitors
                if (v.get("first_name") or "").strip().lower() == key[0]
                and (v.get("last_name") or "").strip().lower() == key[1]
                and v.get("start_time") == key[2]
                and v.get("end_time") == key[3]
            ), None)
            if match and match.get("id"):
                fields["unifi_visitor_id"] = match["id"]

        nuki_system = next((s for s in e.get("systems", []) if s.startswith("Nuki")), None)
        if nuki_system is not None and not e.get("nuki_auth_id"):
            home = find_home(e.get("home", ""))
            if home and home["nuki_smartlock_id"]:
                lock_id = _parse_nuki_smartlock_id(home["nuki_smartlock_id"])
                auth = await _find_nuki_auth(session, lock_id, e["pin"])
                if auth and auth.get("id"):
                    fields["nuki_auth_id"] = auth["id"]

        if not e.get("entry_id"):
            fields["entry_id"] = uuid.uuid4().hex

        if fields:
            updates[key] = fields

        now_editable = bool(fields.get("entry_id") or e.get("entry_id")) and bool(
            fields.get("unifi_visitor_id") or e.get("unifi_visitor_id")
            or fields.get("nuki_auth_id") or e.get("nuki_auth_id")
        )
        if now_editable:
            fully_linked += 1
        else:
            still_incomplete += 1

    if updates:
        async with HISTORY_LOCK:
            current = _load_history()
            for c in current:
                key = (
                    c.get("first_name", "").strip().lower(), c.get("last_name", "").strip().lower(),
                    c.get("start_ts"), c.get("end_ts"),
                )
                if key in updates:
                    c.update(updates[key])
            _save_history(current)

    return fully_linked, still_incomplete


def _smoobu_signature(method, path, query, timestamp, nonce, body_hash):
    canonical = f"{method}\n{path}\n{query}\n{timestamp}\n{nonce}\n{body_hash}\n{SMOOBU_API_KEY}"
    sig = hmac.new(
        SMOOBU_API_SECRET.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(sig).decode("utf-8")


def smoobu_headers(method, path, query="", body: bytes = b""):
    """Baut die vier von Smoobu geforderten HMAC-Header für einen API-Call."""
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nonce = str(uuid.uuid4())
    body_hash = hashlib.sha256(body).hexdigest()
    signature = _smoobu_signature(method.upper(), path, query, timestamp, nonce, body_hash)
    return {
        "X-API-Key": SMOOBU_API_KEY,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
        "Content-Type": "application/json",
    }


async def push_pin_to_smoobu(session, booking_id, pin):
    """Schreibt den Tür-PIN als Custom Placeholder 'doorPin' an die Buchung.

    Endpoint & Payload gemaess offizieller Doku (https://docs.smoobu.com/#create-custom-placeholder-beta):
    POST https://login.smoobu.com/api/custom-placeholders
    { "key": "doorPin", "defaultValue": <pin>, "type": 1, "foreignId": <bookingId> }
    (type 1 = an eine einzelne Buchung gebunden)

    Fehler hier sind best-effort und duerfen die bereits erfolgreiche Visitor-
    Erstellung in UniFi Access nicht rueckwirkend als Fehlschlag melden - werden
    aber geloggt, damit ein defektes HMAC-Signing nicht unbemerkt bleibt.
    """
    path = "/api/custom-placeholders"
    body_obj = {
        "key": "doorPin",
        "defaultValue": pin,
        "type": 1,
        "foreignId": booking_id,
    }
    body_bytes = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")
    headers = smoobu_headers("POST", path, "", body_bytes)

    try:
        async with session.post(
            f"{SMOOBU_API_HOST}{path}",
            headers=headers,
            data=body_bytes,
        ) as r:
            # 400 kommt u.a., wenn fuer diese Buchung schon ein "doorPin"-Placeholder
            # existiert (z.B. bei "Buchung geaendert"-Events). Das ist unkritisch -
            # der PIN wurde beim ersten Mal schon gesetzt.
            if r.status not in (200, 201, 400):
                r.raise_for_status()
    except aiohttp.ClientError as e:
        log.warning("PIN konnte nicht an Smoobu übertragen werden (Booking %s): %s", booking_id, e)


async def fetch_smoobu_bookings(session):
    """Holt aktuelle/kommende Buchungen (Abreise in der Zukunft) aus Smoobu.

    Endpoint gemaess https://docs.smoobu.com/#get-reservations - Query-Parameter
    werden fuer die HMAC-Signatur alphabetisch sortiert und OHNE fuehrendes '?'
    signiert (siehe https://docs.smoobu.com/#hmac-authentication).
    """
    path = "/api/reservations"
    params = {
        "departureFrom": datetime.date.today().isoformat(),
        "excludeBlocked": "true",
        "showCancellation": "false",
        "pageSize": "50",
        "page": "1",
    }
    query = urlencode(sorted(params.items()))
    headers = smoobu_headers("GET", path, query, b"")

    async with session.get(f"{SMOOBU_API_HOST}{path}?{query}", headers=headers) as r:
        r.raise_for_status()
        data = await r.json()

    bookings = data.get("bookings", [])
    bookings.sort(key=lambda b: b.get("arrival") or "")
    return bookings


def diag_page(title, text, status=200, active=""):
    """Diagnoseseiten als HTML mit Kopfzeile und Zurueck-Link zum Dashboard (bis 3.17.0
    reiner Text, dann gab es im Ingress-Fenster keinen Weg zurueck)."""
    body = f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutoPIN – {html.escape(title)}</title>
<style>{DASHBOARD_STYLE}</style></head><body>
{page_topbar(active)}
<main>
<a class="back" href="./">← zurück zum Dashboard</a>
<h1>{html.escape(title)}</h1>
<section class="card"><pre class="diag">{html.escape(text)}</pre></section>
<a class="back" href="./">← zurück zum Dashboard</a>
</main>
</body></html>"""
    return web.Response(text=body, content_type="text/html", status=status)


async def status(request):
    lines = ["UniFi AutoPIN Add-on läuft ✅", "", "Konfigurierte Wohnungen:", ""]
    if homes:
        for h in homes:
            systems = []
            if h["door_group"] and h["policy"]:
                systems.append(f"UniFi (DoorGroup: {h['door_group']}, Policy: {h['policy']})")
            if h["nuki_smartlock_id"]:
                systems.append(f"Nuki (Smartlock: {h['nuki_smartlock_id']})")
            lines.append(f"- {h['name']} → {' + '.join(systems) if systems else '(kein System konfiguriert)'}")
    else:
        lines.append("(keine)")
    lines.append("")
    lines.append("Weitere Diagnoseseiten: siehe Links unten.")
    return diag_page("Status", "\n".join(lines), active="./status")


def _diag_error_text(system, e):
    """Lesbare Fehlermeldung fuer die Diagnoseseiten.

    Die Seiten antworten bewusst mit HTTP 200: ein 502 wird von einem
    vorgeschalteten Proxy (z. B. Cloudflare) durch dessen eigene
    Fehlerseite ersetzt, und der eigentliche Grund ist nicht mehr sichtbar.
    """
    status = getattr(e, "status", None)
    lines = [f"Fehler beim Abruf von {system}: {e}", ""]
    if status in (401, 403):
        lines.append(
            f"{system} lehnt den API-Token ab (HTTP {status}). Bitte den Token in der "
            "Add-on-Konfiguration prüfen: richtig kopiert, nicht abgelaufen und mit "
            "ausreichenden Berechtigungen erstellt."
        )
        if system == "UniFi Access":
            lines.append(
                "UniFi Access: Einstellungen → Allgemein → Erweitert → API-Token. "
                "Der Token braucht mindestens Lese-/Schreibrechte für Besucher, "
                "Türen/Türgruppen und Access Policies."
            )
    elif status is None:
        lines.append(
            f"{system} ist nicht erreichbar. Adresse und Netzwerk prüfen."
        )
    return "\n".join(lines)


async def scan(request):
    """Listet alle UniFi Access Türgruppen + Türen auf."""
    session = request.app["http"]
    try:
        async with session.get(
            f"{UNIFI_BASE}/door_groups/topology",
            headers=UNIFI_HEADERS,
            ssl=False,
        ) as r:
            r.raise_for_status()
            data = _unifi_check(await r.json(content_type=None), "Türgruppen lesen")
    except aiohttp.ClientError as e:
        log.error("Scan fehlgeschlagen: %s", e)
        return diag_page("Türgruppen-Scan", _diag_error_text("UniFi Access", e), active="./scan")

    configured = {h["door_group"] for h in homes if h.get("door_group")}
    group_ids = set()
    door_ids = set()
    output = [
        "Gefundene Türgruppen & Türen:",
        "In der Konfiguration (homeN_door_group_id) gehört die ID der TÜRGRUPPE,",
        "nicht die ID einer einzelnen Tür.\n",
    ]
    for group in data.get("data", []):
        group_ids.add(group.get("id"))
        output.append("\n=== TÜRGRUPPE ===")
        output.append(f"NAME: {group.get('name')}")
        output.append(f"ID:   {group.get('id')}   ← homeN_door_group_id")
        for topo in group.get("resource_topologies", []):
            for door in topo.get("resources", []):
                door_ids.add(door.get("id"))
                output.append(f"   - TÜR: {door.get('name')} (Tür-ID {door.get('id')}, nicht eintragen)")
    wrong = sorted(i for i in configured if i in door_ids and i not in group_ids)
    unknown = sorted(i for i in configured if i not in door_ids and i not in group_ids)
    if wrong or unknown:
        output.append("\n=== PRÜFUNG DER KONFIGURATION ===")
        for i in wrong:
            output.append(f"FEHLER: {i} ist eine Tür-ID, keine Türgruppen-ID. Bitte die ID der Türgruppe eintragen.")
        for i in unknown:
            output.append(f"FEHLER: {i} wurde in UniFi Access nicht gefunden.")

    return diag_page("Türgruppen-Scan", "\n".join(output), active="./scan")


async def policies(request):
    """Listet Access Policies auf (Endpunkt-Name ist in der UniFi-Access-Doku
    nicht eindeutig belegt - probiert mehrere gaengige Kandidaten durch)."""
    session = request.app["http"]
    candidates = ["/access_policies", "/policies"]
    results = []

    for path in candidates:
        try:
            async with session.get(
                f"{UNIFI_BASE}{path}",
                headers=UNIFI_HEADERS,
                ssl=False,
            ) as r:
                results.append(f"--- {path} -> HTTP {r.status} ---")
                if r.status == 200:
                    data = await r.json()
                    for item in data.get("data", []):
                        results.append(f"NAME: {item.get('name')}   ID: {item.get('id')}")
                else:
                    results.append((await r.text())[:300])
                    if r.status in (401, 403):
                        results.append(
                            "Hinweis: UniFi Access lehnt den API-Token ab. Token in der "
                            "Add-on-Konfiguration prüfen (richtig kopiert, gültig, Rechte "
                            "für Besucher, Türen/Türgruppen und Access Policies)."
                        )
        except aiohttp.ClientError as e:
            results.append(f"--- {path} -> Fehler: {e} ---")

    return diag_page("Access Policies", "\n".join(results), active="./policies")


async def nuki_locks(request):
    """Listet alle Nuki Smart Locks des Accounts auf (zur Ermittlung der smartlockId)."""
    if not NUKI_API_TOKEN:
        return diag_page("Nuki-Schlösser", "nuki_api_token ist nicht konfiguriert.", status=503, active="./nuki-locks")

    session = request.app["http"]
    try:
        async with session.get(f"{NUKI_API_HOST}/smartlock", headers=NUKI_HEADERS) as r:
            r.raise_for_status()
            data = await r.json()
    except aiohttp.ClientError as e:
        log.error("Nuki-Smartlock-Abfrage fehlgeschlagen: %s", e)
        return diag_page("Nuki-Schlösser", _diag_error_text("Nuki", e), active="./nuki-locks")

    output = ["Gefundene Nuki Smart Locks:\n"]
    for lock in data:
        lock_id = lock.get("smartlockId", lock.get("id"))
        output.append(f"NAME: {lock.get('name')}   ID: {lock_id}")
    if len(output) == 1:
        output.append("(keine gefunden)")

    return diag_page("Nuki-Schlösser", "\n".join(output), active="./nuki-locks")


def _webhook_secret_from_request(request):
    """Das Secret darf auf drei Wegen kommen (in dieser Reihenfolge geprueft):
    Header "X-Webhook-Secret", Pfad "/hook/<secret>" oder - wie bis 3.15 - als
    Query "?secret=". Smoobu selbst kann nur eine URL hinterlegen, keine eigenen
    Header; der Header-Weg ist fuer vorgeschaltete Proxys (z.B. Cloudflare-Regel,
    die das Secret als Header ergaenzt)."""
    return (
        request.headers.get("X-Webhook-Secret")
        or request.match_info.get("secret")
        or request.query.get("secret")
        or ""
    )


def _secret_ok(secret):
    if not WEBHOOK_SECRET:
        return False
    return hmac.compare_digest(secret.encode("utf-8"), WEBHOOK_SECRET.encode("utf-8"))


def _guest_name(data):
    raw = (data.get("guest-name") or "").strip()
    if not raw:
        raw = f"{(data.get('firstname') or '').strip()} {(data.get('lastname') or '').strip()}".strip()
    return raw


def _is_blocked_booking(data):
    """Gesperrte Zeitraeume (Smoobu "Blocked channel" bzw. "Blocked channel auto",
    z.B. automatische Pufferblocks) kommen als normale Reservierung - ohne Gast."""
    if data.get("is-blocked-booking") is True:
        return True
    channel = (data.get("channel") or {}).get("name") or ""
    return channel.lower().startswith("blocked channel")


def _ok(text):
    return web.Response(text=text, status=200)


async def handle(request):
    if not _secret_ok(_webhook_secret_from_request(request)):
        log.warning("Webhook mit ungültigem Secret abgelehnt (%s)", request.remote)
        return web.Response(text="Unauthorized", status=401)

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return web.Response(text="ERROR: Invalid JSON body", status=400)

    if not isinstance(payload, dict):
        return web.Response(text="ERROR: Invalid JSON body", status=400)

    action = payload.get("action")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    booking_id = data.get("id")

    if action not in UPSERT_ACTIONS and action not in CANCEL_ACTIONS:
        log.info("Webhook ignoriert (action=%s)", action)
        return _ok(f"Ignoriert (action={action})")

    if _is_blocked_booking(data):
        log.info("Webhook ignoriert: gesperrter Zeitraum (action=%s, Booking %s)", action, booking_id)
        return _ok("Ignoriert (gesperrter Zeitraum)")

    if not booking_id:
        log.warning("Webhook ohne Buchungs-ID ignoriert (action=%s)", action)
        return _ok("Ignoriert (keine Buchungs-ID)")

    async with booking_lock(booking_id):
        if action in CANCEL_ACTIONS:
            return await _handle_cancel(request, booking_id, action)
        return await _handle_upsert(request, data, booking_id, action)


async def _handle_cancel(request, booking_id, action):
    entry = await find_history_by_booking(booking_id)
    if not entry:
        log.info("Stornierung für Booking %s: kein Zutritt angelegt - nichts zu tun", booking_id)
        return _ok("Kein Zutritt zu dieser Buchung vorhanden")

    home = find_home(entry.get("home", ""))
    if not home:
        log.warning("Stornierung für Booking %s: Wohnung '%s' nicht mehr konfiguriert", booking_id, entry.get("home"))
        await notify_ha_failure(
            request.app["http"], f"{entry.get('first_name', '')} {entry.get('last_name', '')}".strip(),
            entry.get("home", "-"), "Buchung storniert, Wohnung aber nicht mehr konfiguriert - Zutritt manuell löschen.",
        )
        return _ok("Wohnung nicht konfiguriert")

    removed, failed = await revoke_access_for_home(request.app["http"], home, entry)
    if failed:
        # Eintrag behalten (ohne die bereits entfernten Systeme), damit ein erneuter
        # Webhook von Smoobu den Rest nachholen kann.
        remaining = [s for s in entry.get("systems", []) if not any(s.startswith(r) for r in removed)]
        fields = {"systems": remaining}
        if UNIFI in removed:
            fields["unifi_visitor_id"] = None
        if NUKI in removed:
            fields["nuki_auth_id"] = None
        await patch_history_entry(entry["entry_id"], **fields)
        log.error("Stornierung Booking %s: Zutritt nicht vollständig entzogen: %s", booking_id, "; ".join(failed))
        return web.Response(text="ERROR: Zutritt nicht vollständig entzogen", status=502)

    await remove_history_entry(entry["entry_id"])
    log.info(
        "Zutritt entzogen (%s): Booking %s, Wohnung %s, Systeme: %s",
        action, booking_id, home["name"], ", ".join(removed) or "-",
    )
    return _ok("Zutritt entzogen")


async def _handle_upsert(request, data, booking_id, action):
    session = request.app["http"]
    apartment = data.get("apartment") or {}
    property_name = (apartment.get("name") or "").strip()
    arrival = data.get("arrival")
    departure = data.get("departure")
    raw_guest = _guest_name(data)

    missing = [k for k, v in (("Gastname", raw_guest), ("Wohnung", property_name),
                               ("Anreise", arrival), ("Abreise", departure)) if not v]
    if missing:
        # Mit 200 quittieren: eine Wiederholung durch Smoobu bringt dieselben Daten.
        log.warning("Webhook Booking %s unvollständig (fehlt: %s) - ignoriert", booking_id, ", ".join(missing))
        await notify_ha_failure(
            session, f"Buchung {booking_id}", property_name or "-",
            f"Buchung unvollständig (fehlt: {', '.join(missing)}) - bitte im Dashboard manuell anlegen.",
        )
        return _ok("Ignoriert (unvollständige Buchung)")

    home = find_home(property_name)
    if not home:
        log.warning("Keine Wohnung für '%s' gefunden (Booking %s)", property_name, booking_id)
        return _ok(f"Ignoriert (Wohnung '{property_name}' nicht konfiguriert)")

    if not configured_systems(home):
        log.warning("Für Wohnung '%s' ist weder UniFi Access noch Nuki konfiguriert", home["name"])
        return _ok("Ignoriert (kein Zutrittssystem konfiguriert)")

    guest = normalize(raw_guest)
    first, last = split_name(guest)

    checkin_time = parse_smoobu_time(data.get("check-in"), DEFAULT_CHECKIN_TIME)
    checkout_time = parse_smoobu_time(data.get("check-out"), DEFAULT_CHECKOUT_TIME)

    try:
        start_ts = to_unix_datetime(arrival, checkin_time)
        end_ts = to_unix_datetime(departure, checkout_time)
    except (TypeError, ValueError) as e:
        log.warning("Ungültiges Datumsformat (Booking %s): %s", booking_id, e)
        return _ok("Ignoriert (ungültiges Datum)")

    remarks = f"Smoobu Booking {booking_id}"
    entry = await find_history_by_booking(booking_id)

    if entry and entry.get("home") != home["name"]:
        # Buchung in eine andere Wohnung verschoben: alten Zutritt entziehen, neu anlegen.
        old_home = find_home(entry.get("home", ""))
        if old_home:
            removed, failed = await revoke_access_for_home(session, old_home, entry)
            if failed:
                log.error("Umbuchung Booking %s: alter Zutritt nicht vollständig entzogen", booking_id)
                return web.Response(text="ERROR: alter Zutritt nicht entziehbar", status=502)
        await remove_history_entry(entry["entry_id"])
        log.info("Booking %s von %s nach %s umgebucht", booking_id, entry.get("home"), home["name"])
        entry = None

    if entry:
        return await _update_existing(session, home, entry, first, last, start_ts, end_ts, remarks, booking_id)

    pin, succeeded, unconfirmed, failed, unifi_visitor_id, nuki_auth_id = await create_access_for_home(
        session, home, first, last, start_ts, end_ts, remarks, property_name,
    )
    systems = succeeded + [f"{u} (unbestätigt)" for u in unconfirmed]

    if not systems:
        log.error("Zutritt komplett fehlgeschlagen (Booking %s, Wohnung %s): %s", booking_id, home["name"], failed)
        return web.Response(text="ERROR: Zutritt konnte nicht angelegt werden", status=502)

    await record_visit(
        home["name"], first, last, pin, start_ts, end_ts, systems, "Webhook", booking_id,
        unifi_visitor_id, nuki_auth_id,
    )
    await push_pin_to_smoobu(session, booking_id, pin)

    log.info(
        "Visitor angelegt: %s %s, Wohnung %s, Booking %s, Systeme: %s%s",
        first, last, home["name"], booking_id, ", ".join(succeeded) or "-",
        f" (unbestätigt: {', '.join(unconfirmed)})" if unconfirmed else "",
    )

    if failed:
        # Angelegtes ist gespeichert; Smoobu wiederholt bei 502 und der naechste
        # Versuch holt nur die fehlenden Systeme nach (gleicher PIN).
        log.error("Booking %s: teilweise fehlgeschlagen: %s", booking_id, "; ".join(failed))
        return web.Response(text="ERROR: Zutritt nur teilweise angelegt", status=502)

    return _ok(f"OK - Zutritt angelegt, Wohnung {home['name']}, Systeme: {', '.join(systems)}")


def _merge_system_status(systems, succeeded, unconfirmed):
    """Aktualisiert die Statusliste eines Eintrags nach einem Update: bestaetigte
    Systeme ohne Zusatz, unbestaetigte mit "(unbestätigt)", alle anderen bleiben."""
    result = []
    for s in systems:
        base = UNIFI if s.startswith(UNIFI) else NUKI if s.startswith(NUKI) else s
        if base in succeeded:
            result.append(base)
        elif base in unconfirmed:
            result.append(f"{base} (unbestätigt)")
        else:
            result.append(s)
    return result


async def _update_existing(session, home, entry, first, last, start_ts, end_ts, remarks, booking_id):
    """Buchung ist schon bekannt: Zeitraum anpassen (PIN bleibt) und ggf. beim ersten
    Mal fehlgeschlagene Systeme mit demselben PIN nachholen."""
    systems = list(entry.get("systems", []))
    failed = []

    if entry.get("start_ts") != start_ts or entry.get("end_ts") != end_ts:
        succeeded, unconfirmed, upd_failed = await update_access_for_home(
            session, home, entry, first, last, start_ts, end_ts, remarks, home["name"],
        )
        failed.extend(upd_failed)
        if not upd_failed:
            await update_history_entry(
                entry["entry_id"], start_ts, end_ts, _merge_system_status(systems, succeeded, unconfirmed),
            )
            log.info(
                "Zeitraum geändert (Webhook): Booking %s, Wohnung %s, Systeme: %s",
                booking_id, home["name"], ", ".join(succeeded + unconfirmed) or "-",
            )
        entry = await find_history_by_booking(booking_id) or entry

    todo = missing_systems(home, entry)
    if todo:
        _, succeeded, unconfirmed, add_failed, unifi_visitor_id, nuki_auth_id = await create_access_for_home(
            session, home, first, last, start_ts, end_ts, remarks, home["name"], pin=entry.get("pin"), only=todo,
        )
        failed.extend(add_failed)
        fields = {"systems": list(entry.get("systems", [])) + succeeded + [f"{u} (unbestätigt)" for u in unconfirmed]}
        if unifi_visitor_id:
            fields["unifi_visitor_id"] = unifi_visitor_id
        if nuki_auth_id:
            fields["nuki_auth_id"] = nuki_auth_id
        await patch_history_entry(entry["entry_id"], **fields)
        if succeeded or unconfirmed:
            log.info(
                "Fehlende Systeme nachgeholt: Booking %s, Wohnung %s, Systeme: %s",
                booking_id, home["name"], ", ".join(succeeded + unconfirmed),
            )

    if failed:
        log.error("Booking %s: Aktualisierung teilweise fehlgeschlagen: %s", booking_id, "; ".join(failed))
        return web.Response(text="ERROR: Aktualisierung teilweise fehlgeschlagen", status=502)

    if not todo and entry.get("start_ts") == start_ts and entry.get("end_ts") == end_ts:
        log.info("Booking %s unverändert - Zutritt besteht bereits", booking_id)
    return _ok("OK - Zutritt aktuell")


DASHBOARD_STYLE = """
    :root {
        --bg: #f4f6f9; --card: #ffffff; --text: #1c2430; --muted: #66707d; --line: #e3e7ed;
        --accent: #0b7bd6; --accent-soft: #e7f1fb; --ok: #1e7e34; --ok-soft: #e6f4ea;
        --err: #b3261e; --err-soft: #fdecea; --radius: 12px;
        --shadow: 0 1px 2px rgba(16,24,40,.06), 0 1px 3px rgba(16,24,40,.08);
    }
    @media (prefers-color-scheme: dark) {
        :root {
            --bg: #111418; --card: #1b2027; --text: #e7eaee; --muted: #9aa4b1; --line: #2c333d;
            --accent: #4aa8ff; --accent-soft: #16283b; --ok: #6fd08c; --ok-soft: #15301e;
            --err: #ff8a80; --err-soft: #3a1a18; --shadow: none;
        }
    }
    * { box-sizing: border-box; }
    body {
        font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0;
        background: var(--bg); color: var(--text); line-height: 1.45;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .topbar {
        position: sticky; top: 0; z-index: 10; background: var(--card); border-bottom: 1px solid var(--line);
        box-shadow: var(--shadow);
    }
    .topbar-inner {
        max-width: 1000px; margin: 0 auto; padding: 0.7rem 1rem;
        display: flex; align-items: center; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
    }
    .brand { font-weight: 700; font-size: 1.05rem; color: var(--text); }
    .brand span { color: var(--muted); font-weight: 500; }
    .nav { display: flex; gap: 0.3rem; flex-wrap: wrap; }
    .nav a { padding: 0.35rem 0.75rem; border-radius: 999px; color: var(--muted); font-size: 0.92rem; }
    .nav a:hover { background: var(--accent-soft); color: var(--accent); text-decoration: none; }
    .nav a.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
    main { max-width: 1000px; margin: 0 auto; padding: 1.2rem 1rem 3rem; }
    .card {
        background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
        box-shadow: var(--shadow); padding: 1.1rem 1.3rem; margin-bottom: 1.1rem;
    }
    h1 { font-size: 1.5rem; margin: 0.4rem 0 1rem; }
    h2 { font-size: 1.15rem; margin: 0 0 0.6rem; }
    .back { display: inline-block; margin-bottom: 0.6rem; font-size: 0.92rem; }
    table { border-collapse: collapse; width: 100%; margin-top: 0.5rem; font-size: 0.94rem; }
    th, td { text-align: left; padding: 0.55rem 0.6rem; border-bottom: 1px solid var(--line); vertical-align: middle; }
    th { color: var(--muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; letter-spacing: .03em; }
    tbody tr:hover { background: var(--accent-soft); }
    form { margin-top: 0.5rem; display: grid; gap: 0.75rem; max-width: 460px; }
    .field-row { display: flex; gap: 0.6rem; }
    .field-row > div { flex: 1; }
    label { font-weight: 600; font-size: 0.88rem; }
    input, select {
        padding: 0.55rem 0.7rem; font-size: 1rem; width: 100%; border: 1px solid var(--line);
        border-radius: 8px; background: var(--card); color: var(--text);
    }
    input:focus, select:focus { outline: 2px solid var(--accent); outline-offset: 0; border-color: var(--accent); }
    button {
        padding: 0.6rem 1.1rem; font-size: 0.98rem; cursor: pointer; border: 0; border-radius: 8px;
        background: var(--accent); color: #fff; font-weight: 600;
    }
    button:hover { filter: brightness(1.08); }
    button.danger { background: var(--err); }
    .card-head { display: flex; align-items: center; justify-content: space-between; gap: 0.8rem; flex-wrap: wrap; margin-bottom: 0.3rem; }
    .card-head h2 { margin: 0; }
    .btn-secondary {
        display: inline-block; padding: 0.4rem 0.8rem; border-radius: 8px; font-size: 0.88rem; font-weight: 600;
        border: 1px solid var(--accent); color: var(--accent); background: transparent;
    }
    .btn-secondary:hover { background: var(--accent-soft); text-decoration: none; }
    td button, .banner-form button { padding: 0.4rem 0.8rem; font-size: 0.88rem; }
    .msg-error, .msg-success { padding: 0.7rem 1rem; border-radius: 8px; overflow-wrap: anywhere; margin: 0 0 1rem; }
    .msg-error { background: var(--err-soft); border: 1px solid var(--err); color: var(--err); }
    .msg-success { background: var(--ok-soft); border: 1px solid var(--ok); color: var(--ok); }
    .pin { font-size: 1.3rem; font-weight: 700; letter-spacing: 0.12rem; font-variant-numeric: tabular-nums; }
    .pin-unknown { font-size: 0.92rem; font-weight: normal; font-style: italic; letter-spacing: normal; color: var(--muted); }
    .hint { font-size: 0.85rem; color: var(--muted); margin-top: 0.3rem; }
    .banner-form {
        display: flex; align-items: center; justify-content: space-between; gap: 1rem;
        background: var(--accent-soft); border: 1px solid var(--line); border-radius: 8px;
        padding: 0.6rem 1rem; margin-top: 0.5rem; flex-wrap: wrap; max-width: none;
    }
    .banner-form p { margin: 0; font-size: 0.9rem; }
    .banner-form button { flex-shrink: 0; }
    .badge {
        display: inline-block; padding: 0.15rem 0.6rem; border-radius: 999px;
        font-size: 0.76rem; font-weight: 600; white-space: nowrap;
    }
    .badge-active { background: var(--ok-soft); color: var(--ok); }
    .badge-upcoming { background: var(--accent-soft); color: var(--accent); }
    .badge-done { background: var(--line); color: var(--muted); }
    .tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 0.7rem; }
    .tile {
        display: block; border: 1px solid var(--line); border-radius: 10px; padding: 0.75rem 0.9rem;
        color: var(--text); background: var(--card);
    }
    .tile:hover { border-color: var(--accent); text-decoration: none; }
    .tile strong { display: block; color: var(--accent); }
    .tile span { font-size: 0.85rem; color: var(--muted); }
    pre.diag {
        white-space: pre-wrap; background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
        padding: 0.9rem; font-size: 0.88rem; margin: 0;
    }

    @media (max-width: 640px) {
        main { padding: 0.8rem 0.6rem 2rem; }
        .card { padding: 0.9rem; }
        h1 { font-size: 1.3rem; }
        form { max-width: none; }
        button { width: 100%; }

        table.stack, table.stack thead, table.stack tbody, table.stack th, table.stack td, table.stack tr {
            display: block;
        }
        table.stack thead { position: absolute; left: -9999px; top: -9999px; }
        table.stack tr {
            border: 1px solid var(--line); border-radius: 10px; margin-bottom: 0.6rem; padding: 0.2rem 0;
        }
        table.stack td {
            display: flex; justify-content: space-between; align-items: center; gap: 0.75rem;
            padding: 0.45rem 0.7rem; border-bottom: 1px dashed var(--line); text-align: right;
        }
        table.stack td:last-child { border-bottom: none; }
        table.stack td::before {
            content: attr(data-label); font-weight: 600; color: var(--muted); text-align: left;
        }
        table.stack td.empty-row {
            display: block; text-align: center; color: var(--muted); padding: 0.8rem 0.7rem;
        }
        table.stack td.empty-row::before { content: none; }
        table.stack td.td-action { justify-content: center; }
        table.stack td.td-action::before { content: none; }
        table.stack td.pin-unknown::before { font-style: normal; font-weight: 600; color: var(--muted); }
    }
"""


NAV_ITEMS = (("./", "Dashboard"), ("./setup", "Einrichtung"), ("./status", "Status"),
             ("./scan", "Türen"), ("./policies", "Policies"), ("./nuki-locks", "Nuki"))


def page_topbar(active="./"):
    """Kopfzeile mit Navigation fuer alle Ingress-Seiten - von jeder Seite kommt man so
    mit einem Klick zurueck zum Dashboard."""
    links = "".join(
        '<a href="{}"{}>{}</a>'.format(href, ' class="active"' if href == active else "", label)
        for href, label in NAV_ITEMS
    )
    return (
        '<header class="topbar"><div class="topbar-inner">'
        '<a class="brand" href="./">AutoPIN <span>· Smoobu × UniFi × Nuki</span></a>'
        f'<nav class="nav">{links}</nav></div></header>'
    )


def render_dashboard(
    bookings, homes_list, history=None, form=None, error=None, success=None, bookings_error=None,
    edit_entry=None, edit_form=None,
):
    form = form or {}
    history = history or []

    def esc(v):
        return html.escape(str(v)) if v is not None else ""

    now = time.time()
    known_booking_ids = {str(h.get("booking_id")) for h in history if h.get("booking_id")}

    rows = []
    for b in bookings:
        apartment_name = (b.get("apartment") or {}).get("name", "")
        booking_id = b.get("id")
        if booking_id is not None and str(booking_id) in known_booking_ids:
            action_cell = '<span class="badge badge-done">✓ bereits angelegt</span>'
        else:
            action_cell = f'<a href="./?booking_id={esc(booking_id)}#anlegen">Besucher anlegen</a>'
        rows.append(f"""
            <tr>
                <td data-label="Gast">{esc(b.get('guest-name'))}</td>
                <td data-label="Wohnung">{esc(apartment_name)}</td>
                <td data-label="Anreise">{esc(b.get('arrival'))}</td>
                <td data-label="Abreise">{esc(b.get('departure'))}</td>
                <td class="td-action">{action_cell}</td>
            </tr>
        """)
    bookings_html = "".join(rows) if rows else '<tr><td colspan="5" class="empty-row">Keine aktuellen Buchungen gefunden.</td></tr>'

    history_rows = []
    backfill_candidates = 0
    for h in history:
        name = f"{h.get('first_name', '')} {h.get('last_name', '')}".strip()
        pin_class = "pin" if h.get("pin") != "unbekannt" else "pin pin-unknown"
        is_active = h.get("start_ts", 0) <= now <= h.get("end_ts", 0)
        status_label = "Gerade vor Ort" if is_active else "Kommend"
        status_class = "badge badge-active" if is_active else "badge badge-upcoming"
        editable = bool(h.get("entry_id")) and bool(h.get("unifi_visitor_id") or h.get("nuki_auth_id"))
        if not editable and h.get("pin") != "unbekannt":
            backfill_candidates += 1
        if editable:
            edit_cell = f'<a href="./?edit={esc(h["entry_id"])}#zeitraum-aendern">Bearbeiten</a>'
        else:
            edit_cell = '<span class="hint">–</span>'
        history_rows.append(f"""
            <tr>
                <td data-label="Gast">{esc(name)}</td>
                <td data-label="Status"><span class="{status_class}">{status_label}</span></td>
                <td data-label="Wohnung">{esc(h.get('home'))}</td>
                <td data-label="PIN" class="{pin_class}">{esc(h.get('pin'))}</td>
                <td data-label="Zeitraum">{esc(format_ts(h['start_ts']))} – {esc(format_ts(h['end_ts']))}</td>
                <td data-label="System(e)">{esc(', '.join(h.get('systems', [])))}</td>
                <td data-label="Quelle">{esc(h.get('source'))}</td>
                <td data-label="Aktion" class="td-action">{edit_cell}</td>
            </tr>
        """)
    history_html = "".join(history_rows) if history_rows else '<tr><td colspan="8" class="empty-row">Noch keine aktuellen/kommenden Besucher angelegt.</td></tr>'
    unknown_pin_note = ""
    if any(h.get("pin") == "unbekannt" for h in history):
        unknown_pin_note = (
            '<p class="hint">PIN „unbekannt“: Dieser Besucher existiert in UniFi Access, wurde aber nicht '
            'über dieses Dashboard/den Webhook angelegt (z.&nbsp;B. manuell in der UniFi-App oder von vor '
            'dieser Funktion) - UniFi gibt den PIN im Nachhinein nicht mehr im Klartext zurück.</p>'
        )

    backfill_banner = ""
    if backfill_candidates:
        plural = "e" if backfill_candidates != 1 else ""
        backfill_banner = f"""
<form method="post" action="./link-existing" class="banner-form">
    <p>{backfill_candidates} bereits angelegte{plural} Besucher {'sind' if backfill_candidates != 1 else 'ist'}
    noch nicht bearbeitbar (angelegt vor Einführung dieser Funktion). Einmalig mit UniFi/Nuki abgleichen,
    um „Bearbeiten“ dafür freizuschalten.</p>
    <button type="submit">Jetzt verknüpfen</button>
</form>
"""

    edit_section_html = ""
    if edit_entry:
        edit_form = edit_form or {}
        edit_name = f"{edit_entry.get('first_name', '')} {edit_entry.get('last_name', '')}".strip()
        edit_section_html = f"""
<section class="card">
<a class="back" href="./">← Abbrechen, zurück zum Dashboard</a>
<h2 id="zeitraum-aendern">Zeitraum ändern: {esc(edit_name)}</h2>
<p>Wohnung <strong>{esc(edit_entry.get('home'))}</strong> · PIN <span class="pin">{esc(edit_entry.get('pin'))}</span>
bleibt unverändert - es wird nur der Zeitraum in UniFi Access und/oder Nuki aktualisiert.</p>
<form method="post" action="./edit">
    <input type="hidden" name="entry_id" value="{esc(edit_entry.get('entry_id'))}">
    <div class="field-row">
        <div>
            <label for="edit_arrival">Anreise</label><br>
            <input type="date" name="arrival" id="edit_arrival" value="{esc(edit_form.get('arrival'))}" required>
        </div>
        <div>
            <label for="edit_checkin_time">Uhrzeit</label><br>
            <input type="time" name="checkin_time" id="edit_checkin_time" value="{esc(edit_form.get('checkin_time'))}" required>
        </div>
    </div>
    <div class="field-row">
        <div>
            <label for="edit_departure">Abreise</label><br>
            <input type="date" name="departure" id="edit_departure" value="{esc(edit_form.get('departure'))}" required>
        </div>
        <div>
            <label for="edit_checkout_time">Uhrzeit</label><br>
            <input type="time" name="checkout_time" id="edit_checkout_time" value="{esc(edit_form.get('checkout_time'))}" required>
        </div>
    </div>
    <button type="submit">Zeitraum speichern</button>
</form>
<form method="post" action="./delete" class="banner-form"
      onsubmit="return confirm('Zutritt für {esc(edit_name)} wirklich löschen? Der PIN funktioniert danach an keiner Tür mehr.');">
    <input type="hidden" name="entry_id" value="{esc(edit_entry.get('entry_id'))}">
    <p>Zutritt komplett entziehen (UniFi-Visitor und Nuki-Code werden gelöscht).</p>
    <button type="submit" class="danger">Zutritt löschen</button>
</form>
</section>
"""

    home_options = ['<option value="">-- Wohnung wählen --</option>']
    for h in homes_list:
        selected = " selected" if form.get("home") == h["name"] else ""
        home_options.append(f'<option value="{esc(h["name"])}"{selected}>{esc(h["name"])}</option>')

    banner = ""
    if bookings_error:
        banner += f'<p class="msg-error">Buchungen konnten nicht von Smoobu geladen werden: {esc(bookings_error)}</p>'
    if error:
        banner += f'<p class="msg-error">{esc(error)}</p>'
    if success:
        banner += f'<p class="msg-success">{success}</p>'

    return f"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Smoobu UniFi Access – Dashboard</title>
<style>{DASHBOARD_STYLE}</style>
</head>
<body>
{page_topbar("./")}
<main>
<h1>Dashboard</h1>

{banner}

<section class="card">
<div class="card-head"><h2>Aktuelle & kommende Besucher</h2>
<a class="btn-secondary" href="./export.csv" download>⬇ Liste als CSV sichern</a></div>
{backfill_banner}
<table class="stack">
    <thead><tr><th>Gast</th><th>Status</th><th>Wohnung</th><th>PIN</th><th>Zeitraum</th><th>System(e)</th><th>Quelle</th><th>Aktion</th></tr></thead>
    <tbody>{history_html}</tbody>
</table>
{unknown_pin_note}
</section>
{edit_section_html}

<section class="card">
<h2>Aktuelle & kommende Buchungen</h2>
<table class="stack">
    <thead><tr><th>Gast</th><th>Wohnung</th><th>Anreise</th><th>Abreise</th><th></th></tr></thead>
    <tbody>{bookings_html}</tbody>
</table>
</section>

<section class="card">
<h2 id="anlegen">Besucher manuell anlegen</h2>
<p>Unabhängig von Smoobu nutzbar (z.&nbsp;B. für Handwerker oder Reinigung) oder über
„Besucher anlegen“ bei einer Buchung oben mit Name/Zeitraum vorausgefüllt.</p>
<form method="post" action="visitor">
    <div>
        <label for="home">Wohnung</label><br>
        <select name="home" id="home" required>{''.join(home_options)}</select>
    </div>
    <div>
        <label for="guest_name">Name des Besuchers</label><br>
        <input type="text" name="guest_name" id="guest_name" value="{esc(form.get('guest_name'))}" required>
    </div>
    <div class="field-row">
        <div>
            <label for="arrival">Anreise</label><br>
            <input type="date" name="arrival" id="arrival" value="{esc(form.get('arrival'))}" required>
        </div>
        <div>
            <label for="checkin_time">Uhrzeit</label><br>
            <input type="time" name="checkin_time" id="checkin_time" value="{esc(form.get('checkin_time', DEFAULT_CHECKIN_TIME))}" required>
        </div>
    </div>
    <div class="field-row">
        <div>
            <label for="departure">Abreise</label><br>
            <input type="date" name="departure" id="departure" value="{esc(form.get('departure'))}" required>
        </div>
        <div>
            <label for="checkout_time">Uhrzeit</label><br>
            <input type="time" name="checkout_time" id="checkout_time" value="{esc(form.get('checkout_time', DEFAULT_CHECKOUT_TIME))}" required>
        </div>
    </div>
    <input type="hidden" name="booking_id" value="{esc(form.get('booking_id'))}">
    <button type="submit">Besucher anlegen &amp; PIN erzeugen</button>
</form>
</section>

<section class="card">
<h2>Einrichtung &amp; Diagnose</h2>
<div class="tiles">
<a class="tile" href="./setup"><strong>Einrichtungs-Assistent</strong><span>Wohnungen, Türgruppen, Policies und Nuki zuordnen</span></a>
<a class="tile" href="./status"><strong>Status</strong><span>Konfigurierte Wohnungen und Systeme</span></a>
<a class="tile" href="./scan"><strong>Türgruppen-Scan</strong><span>IDs aus UniFi Access</span></a>
<a class="tile" href="./policies"><strong>Access Policies</strong><span>Policies aus UniFi Access</span></a>
<a class="tile" href="./nuki-locks"><strong>Nuki Smart Locks</strong><span>Schlösser aus Nuki Web</span></a>
</div>
</section>
</main>
</body>
</html>"""


async def dashboard_page(request):
    session = request.app["http"]

    bookings = []
    bookings_error = None
    try:
        bookings = await fetch_smoobu_bookings(session)
    except aiohttp.ClientError as e:
        log.warning("Buchungsliste konnte nicht geladen werden: %s", e)
        bookings_error = str(e)

    form = {}
    booking_id = request.query.get("booking_id")
    if booking_id:
        match = next((b for b in bookings if str(b.get("id")) == booking_id), None)
        if match:
            apartment_name = (match.get("apartment") or {}).get("name", "")
            form = {
                "home": apartment_name if find_home(apartment_name) else "",
                "guest_name": match.get("guest-name", ""),
                "arrival": match.get("arrival", ""),
                "departure": match.get("departure", ""),
                "checkin_time": parse_smoobu_time(match.get("check-in"), DEFAULT_CHECKIN_TIME),
                "checkout_time": parse_smoobu_time(match.get("check-out"), DEFAULT_CHECKOUT_TIME),
                "booking_id": booking_id,
            }

    history = await build_display_history(session)

    edit_entry = None
    edit_form = None
    edit_id = request.query.get("edit")
    if edit_id:
        edit_entry = await find_history_entry(edit_id)
        if edit_entry and (edit_entry.get("unifi_visitor_id") or edit_entry.get("nuki_auth_id")):
            arrival, checkin_time = ts_to_date_time(edit_entry["start_ts"])
            departure, checkout_time = ts_to_date_time(edit_entry["end_ts"])
            edit_form = {
                "arrival": arrival, "checkin_time": checkin_time,
                "departure": departure, "checkout_time": checkout_time,
            }
        else:
            edit_entry = None

    return web.Response(
        text=render_dashboard(
            bookings, homes, history=history, form=form, bookings_error=bookings_error,
            edit_entry=edit_entry, edit_form=edit_form,
        ),
        content_type="text/html",
    )


async def dashboard_create_visitor(request):
    session = request.app["http"]
    data = await request.post()

    form = {
        "home": (data.get("home") or "").strip(),
        "guest_name": (data.get("guest_name") or "").strip(),
        "arrival": (data.get("arrival") or "").strip(),
        "departure": (data.get("departure") or "").strip(),
        "checkin_time": (data.get("checkin_time") or "").strip() or DEFAULT_CHECKIN_TIME,
        "checkout_time": (data.get("checkout_time") or "").strip() or DEFAULT_CHECKOUT_TIME,
        "booking_id": (data.get("booking_id") or "").strip(),
    }

    bookings, bookings_error = [], None
    try:
        bookings = await fetch_smoobu_bookings(session)
    except aiohttp.ClientError as e:
        bookings_error = str(e)

    history = await build_display_history(session)

    def error_page(message, status=400):
        return web.Response(
            text=render_dashboard(bookings, homes, history=history, form=form, error=message, bookings_error=bookings_error),
            content_type="text/html",
            status=status,
        )

    home = find_home(form["home"])
    if not home:
        return error_page(f"Unbekannte Wohnung '{form['home']}'.")

    if not (form["guest_name"] and form["arrival"] and form["departure"]):
        return error_page("Name, Anreise und Abreise sind Pflichtfelder.")

    try:
        start_ts = to_unix_datetime(form["arrival"], form["checkin_time"])
        end_ts = to_unix_datetime(form["departure"], form["checkout_time"])
    except ValueError as e:
        return error_page(f"Ungültiges Datums-/Zeitformat: {e}")
    if end_ts <= start_ts:
        return error_page("Die Abreise muss nach der Anreise liegen.")

    if form["booking_id"] and await find_history_by_booking(form["booking_id"]):
        return error_page("Für diese Buchung ist bereits ein Zutritt angelegt (siehe Besucherübersicht).", status=409)

    guest = normalize(form["guest_name"])
    first, last = split_name(guest)
    remarks = "Manuell im Dashboard angelegt"
    if form["booking_id"]:
        remarks += f" (Buchung {form['booking_id']})"

    try:
        pin, succeeded, unconfirmed, failed, unifi_visitor_id, nuki_auth_id = await create_access_for_home(
            session, home, first, last, start_ts, end_ts, remarks, home["name"],
        )
    except NoProviderConfigured as e:
        return error_page(str(e), status=422)

    if failed and not succeeded and not unconfirmed:
        log.error("Manuelle Zutritts-Erstellung fehlgeschlagen (Wohnung %s): %s", home["name"], failed)
        return error_page(f"Fehler beim Anlegen des Besuchers: {'; '.join(failed)}", status=502)

    log.info(
        "Manueller Visitor angelegt: %s %s, Wohnung %s, Systeme: %s%s",
        first, last, home["name"], ", ".join(succeeded),
        f" (unbestätigt: {', '.join(unconfirmed)})" if unconfirmed else "",
    )

    await record_visit(
        home["name"], first, last, pin, start_ts, end_ts,
        succeeded + [f"{u} (unbestätigt)" for u in unconfirmed], "Manuell", form["booking_id"] or None,
        unifi_visitor_id, nuki_auth_id,
    )

    if form["booking_id"]:
        try:
            smoobu_booking_id = int(form["booking_id"])
        except ValueError:
            smoobu_booking_id = form["booking_id"]
        await push_pin_to_smoobu(session, smoobu_booking_id, pin)

    history = await build_display_history(session)

    systeme = ", ".join(succeeded) or "-"
    success = (
        f"Besucher <strong>{html.escape(first)} {html.escape(last)}</strong> angelegt "
        f"({html.escape(systeme)}). PIN: <span class=\"pin\">{pin}</span>"
    )
    if form["booking_id"]:
        success += " – PIN wurde außerdem an die verknüpfte Smoobu-Buchung übertragen."
    if unconfirmed:
        success += (
            f'</p><p class="msg-error">Hinweis: {html.escape(", ".join(unconfirmed))} wurde angenommen, '
            f"aber nicht sofort bestätigt (Nukis API ist asynchron). Die Prüfung läuft im Hintergrund "
            f"automatisch bis zu {NUKI_BACKGROUND_RETRY_MINUTES} Minuten weiter - der Status korrigiert "
            f"sich in der Besucherübersicht von selbst, sobald Nuki bestätigt."
        )
    if failed:
        success += f'</p><p class="msg-error">Achtung, fehlgeschlagen: {html.escape("; ".join(failed))}'

    return web.Response(
        text=render_dashboard(bookings, homes, history=history, success=success, bookings_error=bookings_error),
        content_type="text/html",
    )


async def dashboard_update_visitor(request):
    """Aendert Anreise/Abreise (Datum & Uhrzeit) eines bereits angelegten Besuchers -
    PIN bleibt gleich, es wird nur der Zeitraum in UniFi Access und/oder Nuki per
    Update aktualisiert (kein Neuanlegen, keine erneute PIN-Rueckschreibung an
    Smoobu noetig, da sich der PIN nicht aendert)."""
    session = request.app["http"]
    data = await request.post()

    entry_id = (data.get("entry_id") or "").strip()
    form = {
        "arrival": (data.get("arrival") or "").strip(),
        "departure": (data.get("departure") or "").strip(),
        "checkin_time": (data.get("checkin_time") or "").strip() or DEFAULT_CHECKIN_TIME,
        "checkout_time": (data.get("checkout_time") or "").strip() or DEFAULT_CHECKOUT_TIME,
    }

    bookings, bookings_error = [], None
    try:
        bookings = await fetch_smoobu_bookings(session)
    except aiohttp.ClientError as e:
        bookings_error = str(e)

    history = await build_display_history(session)
    entry = await find_history_entry(entry_id)

    def error_page(message, status=400):
        return web.Response(
            text=render_dashboard(
                bookings, homes, history=history, error=message, bookings_error=bookings_error,
                edit_entry=entry, edit_form=form,
            ),
            content_type="text/html",
            status=status,
        )

    if not entry or not (entry.get("unifi_visitor_id") or entry.get("nuki_auth_id")):
        return error_page(
            "Dieser Besucher kann nicht bearbeitet werden (kein bearbeitbarer Eintrag gefunden - "
            "ggf. bereits abgelaufen oder von vor Einführung dieser Funktion angelegt).",
            status=404,
        )

    home = find_home(entry["home"])
    if not home:
        return error_page(f"Wohnung '{entry['home']}' ist nicht mehr konfiguriert.")

    try:
        start_ts = to_unix_datetime(form["arrival"], form["checkin_time"])
        end_ts = to_unix_datetime(form["departure"], form["checkout_time"])
    except ValueError as e:
        return error_page(f"Ungültiges Datums-/Zeitformat: {e}")
    if end_ts <= start_ts:
        return error_page("Die Abreise muss nach der Anreise liegen.")

    first = entry.get("first_name", "")
    last = entry.get("last_name", "")
    remarks = "Zeitraum geändert im Dashboard"
    if entry.get("booking_id"):
        remarks += f" (Buchung {entry['booking_id']})"

    succeeded, unconfirmed, failed = await update_access_for_home(
        session, home, entry, first, last, start_ts, end_ts, remarks, home["name"],
    )

    if not succeeded and not unconfirmed and not failed:
        return error_page("Für diesen Besucher sind keine aktualisierbaren Systeme hinterlegt.", status=422)

    if failed and not succeeded and not unconfirmed:
        log.error("Zeitraum-Update fehlgeschlagen (Wohnung %s): %s", home["name"], failed)
        return error_page(f"Fehler beim Ändern des Zeitraums: {'; '.join(failed)}", status=502)

    log.info(
        "Zeitraum geändert: %s %s, Wohnung %s, Systeme: %s%s",
        first, last, home["name"], ", ".join(succeeded),
        f" (unbestätigt: {', '.join(unconfirmed)})" if unconfirmed else "",
    )

    await update_history_entry(
        entry_id, start_ts, end_ts, succeeded + [f"{u} (unbestätigt)" for u in unconfirmed],
    )

    history = await build_display_history(session)

    systeme = ", ".join(succeeded) or "-"
    success = (
        f"Zeitraum für <strong>{html.escape(first)} {html.escape(last)}</strong> aktualisiert "
        f"({html.escape(systeme)})."
    )
    if unconfirmed:
        success += (
            f'</p><p class="msg-error">Hinweis: {html.escape(", ".join(unconfirmed))} wurde angenommen, '
            f"aber nicht sofort bestätigt (Nukis API ist asynchron). Die Prüfung läuft im Hintergrund "
            f"automatisch bis zu {NUKI_BACKGROUND_RETRY_MINUTES} Minuten weiter - der Status korrigiert "
            f"sich in der Besucherübersicht von selbst, sobald Nuki bestätigt."
        )
    if failed:
        success += f'</p><p class="msg-error">Achtung, fehlgeschlagen: {html.escape("; ".join(failed))}'

    return web.Response(
        text=render_dashboard(bookings, homes, history=history, success=success, bookings_error=bookings_error),
        content_type="text/html",
    )


async def dashboard_delete_visitor(request):
    """Entzieht einen angelegten Zutritt manuell (z.B. Stornierung, die nicht ueber
    Smoobu kam, oder ein Testcode)."""
    session = request.app["http"]
    data = await request.post()
    entry_id = (data.get("entry_id") or "").strip()
    entry = await find_history_entry(entry_id)

    bookings, bookings_error = [], None
    try:
        bookings = await fetch_smoobu_bookings(session)
    except aiohttp.ClientError as e:
        bookings_error = str(e)

    def page(error=None, success=None, status=200):
        return web.Response(
            text=render_dashboard(bookings, homes, history=history, error=error, success=success,
                                  bookings_error=bookings_error),
            content_type="text/html",
            status=status,
        )

    if not entry:
        history = await build_display_history(session)
        return page(error="Eintrag nicht gefunden (ggf. bereits abgelaufen oder gelöscht).", status=404)

    home = find_home(entry.get("home", ""))
    if not home:
        history = await build_display_history(session)
        return page(error=f"Wohnung '{entry.get('home')}' ist nicht mehr konfiguriert.", status=422)

    removed, failed = await revoke_access_for_home(session, home, entry)
    name = f"{entry.get('first_name', '')} {entry.get('last_name', '')}".strip()
    if failed:
        remaining = [s for s in entry.get("systems", []) if not any(s.startswith(r) for r in removed)]
        fields = {"systems": remaining}
        if UNIFI in removed:
            fields["unifi_visitor_id"] = None
        if NUKI in removed:
            fields["nuki_auth_id"] = None
        await patch_history_entry(entry_id, **fields)
        history = await build_display_history(session)
        return page(error=f"Zutritt für {name} nicht vollständig gelöscht: {'; '.join(failed)}", status=502)

    await remove_history_entry(entry_id)
    log.info("Zutritt manuell gelöscht: %s, Wohnung %s, Systeme: %s", name, home["name"], ", ".join(removed) or "-")
    history = await build_display_history(session)
    return page(success=f"Zutritt für <strong>{html.escape(name)}</strong> gelöscht "
                        f"({html.escape(', '.join(removed) or '-')}).")


async def dashboard_link_existing(request):
    """Verknuepft einmalig alle bestehenden Historie-Eintraege, denen noch die
    UniFi-Visitor-ID bzw. Nuki-Auth-ID fehlt (angelegt vor Einfuehrung der
    Bearbeiten-Funktion in 3.12.0), mit ihrem echten Provider-Datensatz - siehe
    backfill_history_ids()."""
    session = request.app["http"]

    fully_linked, still_incomplete = await backfill_history_ids(session)

    bookings, bookings_error = [], None
    try:
        bookings = await fetch_smoobu_bookings(session)
    except aiohttp.ClientError as e:
        bookings_error = str(e)

    history = await build_display_history(session)

    parts = []
    if fully_linked:
        parts.append(f"{fully_linked} Besucher erfolgreich verknüpft und jetzt bearbeitbar")
    if still_incomplete:
        parts.append(
            f"{still_incomplete} konnten nicht eindeutig zugeordnet werden "
            "(z. B. in UniFi/Nuki inzwischen gelöscht oder verändert)"
        )
    success = (" – ".join(parts) + ".") if parts else "Es gab keine Besucher, die noch verknüpft werden mussten."

    return web.Response(
        text=render_dashboard(bookings, homes, history=history, success=success, bookings_error=bookings_error),
        content_type="text/html",
    )


class SafeAccessLogger(AbstractAccessLogger):
    """Access-Log ohne Query-String und mit maskiertem Webhook-Pfad - bis 3.15 stand
    das Webhook-Secret ("?secret=...") bei jeder Smoobu-Anfrage im Klartext im
    Add-on-Protokoll."""

    def log(self, request, response, time):
        path = request.path
        if path.startswith("/hook/"):
            path = "/hook/***"
        query = "?***" if request.query_string else ""
        self.logger.info(
            '%s "%s %s%s" %s %.3fs "%s"',
            request.remote, request.method, path, query, response.status, time,
            request.headers.get("User-Agent", "-"),
        )


async def not_found(request):
    return web.Response(text="Not Found", status=404)


def build_main_app(http_session):
    """Port 8099 - wird fuer Smoobu ins Internet freigegeben (z.B. Cloudflare-Tunnel).
    Hier laeuft NUR noch der Webhook. Status, Tuer-Scan, Policies und Nuki-Locks
    sind seit 3.16 nur noch im Dashboard (Ingress, HA-Login) erreichbar, weil sie
    ohne jede Anmeldung Wohnungs-, Tuergruppen- und Schloss-IDs preisgaben."""
    app = web.Application()
    app["http"] = http_session
    app.router.add_post("/", handle)
    app.router.add_post("/hook/{secret}", handle)
    app.router.add_get("/", not_found)
    return app


# --- Einrichtungs-Assistent (seit 3.17) -------------------------------------------
# Wohnung, Tuergruppe, Policy und Nuki-Schloss werden aus Auswahllisten gewaehlt, die
# direkt aus Smoobu, UniFi Access und Nuki kommen. Gespeichert wird ueber die
# Supervisor-API (POST /addons/self/options, braucht keine Zusatzrechte), danach
# startet sich das Add-on selbst neu. Zugangsdaten (Tokens) bleiben in der normalen
# Add-on-Konfiguration und werden hier weder angezeigt noch geaendert.

SUPERVISOR_API_BASE = "http://supervisor"
MAX_HOMES = 4
SETUP_RESTART_DELAY = 2.0
OPTIONAL_EMPTY_DROP = ("admin_email", "webhook_secret", "nuki_api_token")


async def fetch_smoobu_apartment_names(session):
    """Namen aller Wohnungen aus Smoobu (GET /api/apartments). Faellt bei einem
    Fehler auf die Wohnungsnamen der aktuellen Buchungen zurueck."""
    names = []
    path = "/api/apartments"
    try:
        async with session.get(f"{SMOOBU_API_HOST}{path}", headers=smoobu_headers("GET", path, "", b"")) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
        items = data.get("apartments", []) if isinstance(data, dict) else data
        for item in items or []:
            if isinstance(item, dict) and item.get("name"):
                names.append(str(item["name"]).strip())
    except (aiohttp.ClientError, ValueError) as e:
        log.warning("Smoobu-Wohnungsliste nicht abrufbar (%s) - nutze Namen aus den Buchungen", e)
    if not names:
        try:
            for b in await fetch_smoobu_bookings(session):
                name = ((b.get("apartment") or {}).get("name") or "").strip()
                if name:
                    names.append(name)
        except aiohttp.ClientError as e:
            log.warning("Smoobu-Buchungen nicht abrufbar: %s", e)
    return sorted(set(names), key=str.lower)


async def fetch_unifi_door_groups(session):
    async with session.get(f"{UNIFI_BASE}/door_groups/topology", headers=UNIFI_HEADERS, ssl=False) as r:
        r.raise_for_status()
        data = _unifi_check(await r.json(content_type=None), "Türgruppen lesen")
    return [(g.get("id"), g.get("name") or g.get("id")) for g in data.get("data", []) if g.get("id")]


async def fetch_unifi_policies(session):
    async with session.get(f"{UNIFI_BASE}/access_policies", headers=UNIFI_HEADERS, ssl=False) as r:
        r.raise_for_status()
        data = _unifi_check(await r.json(content_type=None), "Access Policies lesen")
    return [(p.get("id"), p.get("name") or p.get("id")) for p in data.get("data", []) if p.get("id")]


async def fetch_nuki_lock_list(session):
    if not NUKI_API_TOKEN:
        return []
    async with session.get(f"{NUKI_API_HOST}/smartlock", headers=NUKI_HEADERS) as r:
        r.raise_for_status()
        data = await r.json(content_type=None)
    return [(str(lock.get("smartlockId", lock.get("id"))), lock.get("name") or "") for lock in data or []]


async def collect_setup_choices(session):
    """Alle Auswahllisten fuer den Assistenten; ein Fehler bei einer Quelle wird als
    Hinweis angezeigt, statt den ganzen Assistenten zu blockieren."""
    choices = {"apartments": [], "door_groups": [], "policies": [], "nuki_locks": []}
    errors = []
    sources = [
        ("apartments", "Smoobu", fetch_smoobu_apartment_names),
        ("door_groups", "UniFi Access (Türgruppen)", fetch_unifi_door_groups),
        ("policies", "UniFi Access (Policies)", fetch_unifi_policies),
        ("nuki_locks", "Nuki", fetch_nuki_lock_list),
    ]
    for key, label, fetch in sources:
        try:
            choices[key] = await fetch(session)
        except aiohttp.ClientError as e:
            errors.append(f"{label}: {e}")
    return choices, errors


def read_current_options():
    with OPTIONS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def validate_setup_form(data, choices):
    """Prueft das Formular und liefert (neue Optionswerte, Fehlerliste)."""
    errors = []
    try:
        count = int(data.get("homes_count") or 1)
    except ValueError:
        count = 0
    if not 1 <= count <= MAX_HOMES:
        errors.append(f"Anzahl Wohnungen muss zwischen 1 und {MAX_HOMES} liegen.")
        count = max(1, min(count, MAX_HOMES))

    group_ids = {g for g, _ in choices["door_groups"]}
    policy_ids = {p for p, _ in choices["policies"]}
    lock_ids = {lid for lid, _ in choices["nuki_locks"]}
    new = {"homes_count": count}
    seen = set()
    for i in range(1, MAX_HOMES + 1):
        name = (data.get(f"home{i}_name") or "").strip()
        group = (data.get(f"home{i}_door_group_id") or "").strip()
        policy = (data.get(f"home{i}_policy_id") or "").strip()
        lock = (data.get(f"home{i}_nuki_smartlock_id") or "").strip()
        if i > count:
            name = group = policy = lock = ""
        new.update({
            f"home{i}_name": name, f"home{i}_door_group_id": group,
            f"home{i}_policy_id": policy, f"home{i}_nuki_smartlock_id": lock,
        })
        if i > count:
            continue
        label = f"Wohnung {i}"
        if not name:
            errors.append(f"{label}: Bitte eine Smoobu-Wohnung wählen.")
        elif name.lower() in seen:
            errors.append(f"{label}: „{name}“ ist schon einer anderen Wohnung zugeordnet.")
        seen.add(name.lower())
        if bool(group) != bool(policy):
            errors.append(f"{label}: Für UniFi Access werden Türgruppe UND Policy gebraucht.")
        if not (group and policy) and not lock:
            errors.append(f"{label}: Bitte UniFi Access (Türgruppe + Policy) und/oder ein Nuki-Schloss wählen.")
        if group and group_ids and group not in group_ids:
            errors.append(f"{label}: Die Türgruppe ist in UniFi Access nicht vorhanden.")
        if policy and policy_ids and policy not in policy_ids:
            errors.append(f"{label}: Die Policy ist in UniFi Access nicht vorhanden.")
        if lock and lock_ids and lock not in lock_ids:
            errors.append(f"{label}: Das Nuki-Schloss ist im Nuki-Konto nicht vorhanden.")

    for key, fallback in (("default_checkin_time", "15:00"), ("default_checkout_time", "11:00")):
        value = (data.get(key) or "").strip() or fallback
        try:
            new[key] = datetime.datetime.strptime(value, "%H:%M").strftime("%H:%M")
        except ValueError:
            errors.append(f"Ungültige Uhrzeit: {value}")

    if data.get("new_secret") == "1" or len(WEBHOOK_SECRET) < MIN_WEBHOOK_SECRET_LENGTH:
        new["webhook_secret"] = secrets.token_urlsafe(32)
    return new, errors


async def save_options_via_supervisor(session, new_values):
    """Schreibt die Optionen ueber die Supervisor-API. Es wird der komplette, mit den
    neuen Werten zusammengefuehrte Optionssatz geschickt, damit nichts verloren geht."""
    if not SUPERVISOR_TOKEN:
        raise aiohttp.ClientError("Kein SUPERVISOR_TOKEN - Speichern nur im Home-Assistant-Add-on möglich")
    merged = read_current_options()
    merged.update(new_values)
    # Optionale Felder ohne Wert weglassen: der Supervisor prueft z.B. "email?" auch
    # bei leerem Text und wuerde die ganze Konfiguration ablehnen.
    for key in OPTIONAL_EMPTY_DROP:
        if key in merged and not str(merged[key] or "").strip():
            del merged[key]
    async with session.post(
        f"{SUPERVISOR_API_BASE}/addons/self/options",
        headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
        json={"options": merged},
    ) as r:
        if r.status >= 400:
            text = (await r.text())[:300]
            raise aiohttp.ClientError(f"Supervisor lehnt die Konfiguration ab (HTTP {r.status}): {text}")


async def restart_self(session):
    try:
        async with session.post(
            f"{SUPERVISOR_API_BASE}/addons/self/restart",
            headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
        ) as r:
            if r.status >= 400:
                log.error("Neustart über Supervisor fehlgeschlagen: HTTP %s", r.status)
    except aiohttp.ClientError as e:
        log.error("Neustart über Supervisor fehlgeschlagen: %s", e)


def _options_html(items, selected, empty_label):
    out = [f'<option value="">{html.escape(empty_label)}</option>']
    values = {str(v) for v, _ in items}
    if selected and selected not in values:
        out.append(f'<option value="{html.escape(selected)}" selected>{html.escape(selected)} (nicht gefunden)</option>')
    for value, label in items:
        value = str(value)
        sel = " selected" if value == selected else ""
        text = f"{label} ({value})" if label and label != value else value
        out.append(f'<option value="{html.escape(value)}"{sel}>{html.escape(text)}</option>')
    return "".join(out)


def render_setup_page(choices, current, source_errors=(), errors=(), success=None, webhook_path=None):
    esc = html.escape
    count = int(current.get("homes_count") or 1)
    apartments = [(n, n) for n in choices["apartments"]]
    blocks = []
    for i in range(1, MAX_HOMES + 1):
        hidden = "" if i <= count else ' style="display:none"'
        blocks.append(f"""
<fieldset class="home" data-home="{i}"{hidden}>
  <legend>Wohnung {i}</legend>
  <div><label>Smoobu-Wohnung</label><br>
    <select name="home{i}_name">{_options_html(apartments, current.get(f"home{i}_name", ""), "– wählen –")}</select></div>
  <div><label>UniFi-Türgruppe</label><br>
    <select name="home{i}_door_group_id">{_options_html(choices["door_groups"], current.get(f"home{i}_door_group_id", ""), "– kein UniFi –")}</select></div>
  <div><label>UniFi Access Policy</label><br>
    <select name="home{i}_policy_id">{_options_html(choices["policies"], current.get(f"home{i}_policy_id", ""), "– kein UniFi –")}</select></div>
  <div><label>Nuki-Schloss</label><br>
    <select name="home{i}_nuki_smartlock_id">{_options_html(choices["nuki_locks"], current.get(f"home{i}_nuki_smartlock_id", ""), "– kein Nuki –")}</select></div>
</fieldset>""")
    count_opts = "".join(
        f'<option value="{n}"{" selected" if n == count else ""}>{n}</option>' for n in range(1, MAX_HOMES + 1)
    )
    msgs = []
    if success:
        msgs.append(f'<div class="msg-success">{esc(success)}</div>')
    if webhook_path:
        msgs.append(
            '<div class="msg-success">Neue Webhook-Adresse für Smoobu (Einstellungen → API → Webhook), '
            'davor deine öffentliche Adresse des Add-ons:<br><code>'
            f'{esc(webhook_path)}</code><br>Die alte Adresse funktioniert nach dem Neustart nicht mehr.</div>'
        )
    for e in errors:
        msgs.append(f'<div class="msg-error">{esc(e)}</div>')
    for e in source_errors:
        msgs.append(f'<div class="msg-error">Liste nicht abrufbar – {esc(e)}</div>')
    secret_short = len(WEBHOOK_SECRET) < MIN_WEBHOOK_SECRET_LENGTH
    secret_hint = (
        "Das aktuelle Secret ist zu kurz; beim Speichern wird automatisch ein neues erzeugt."
        if secret_short else
        "Nur nötig, wenn das Secret bekannt geworden ist. Danach muss die URL in Smoobu angepasst werden."
    )
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutoPIN – Einrichtung</title>
<style>{DASHBOARD_STYLE}
fieldset.home {{ border: 1px solid var(--line); border-radius: 10px; margin: 4px 0; padding: 10px 14px; }}
fieldset.home legend {{ font-weight: 600; padding: 0 6px; }}
fieldset.home select {{ min-width: 280px; }}
input[type=checkbox] {{ width: auto; }}
</style></head><body>
{page_topbar("./setup")}
<main>
<a class="back" href="./">← zurück zum Dashboard</a>
<h1>Einrichtung</h1>
{''.join(msgs)}
<section class="card">
<p class="hint">Zugangsdaten (Smoobu, UniFi, Nuki) stehen weiter in der Add-on-Konfiguration und
werden hier nicht angezeigt. Beim Speichern startet das Add-on neu (wenige Sekunden).</p>
<form method="post" action="setup">
  <div><label for="homes_count">Anzahl Wohnungen</label><br>
    <select name="homes_count" id="homes_count">{count_opts}</select></div>
  {''.join(blocks)}
  <div class="field-row">
    <div><label>Standard-Check-in</label><br>
      <input type="time" name="default_checkin_time" value="{esc(current.get('default_checkin_time') or '15:00')}"></div>
    <div><label>Standard-Check-out</label><br>
      <input type="time" name="default_checkout_time" value="{esc(current.get('default_checkout_time') or '11:00')}"></div>
  </div>
  <div><label><input type="checkbox" name="new_secret" value="1"{" checked disabled" if secret_short else ""}>
    Neues Webhook-Secret erzeugen</label><br><span class="hint">{esc(secret_hint)}</span></div>
  <button type="submit">Speichern &amp; Add-on neu starten</button>
</form>
<script>
document.getElementById('homes_count').addEventListener('change', function () {{
  var n = parseInt(this.value, 10);
  document.querySelectorAll('fieldset.home').forEach(function (f) {{
    f.style.display = parseInt(f.dataset.home, 10) <= n ? '' : 'none';
  }});
}});
</script>
</section>
</main>
</body></html>"""


def _current_setup_values():
    try:
        current = read_current_options()
    except (OSError, json.JSONDecodeError):
        current = dict(opts)
    return current


async def setup_page(request):
    session = request.app["http"]
    choices, source_errors = await collect_setup_choices(session)
    return web.Response(
        text=render_setup_page(choices, _current_setup_values(), source_errors),
        content_type="text/html",
    )


async def setup_save(request):
    session = request.app["http"]
    data = await request.post()
    choices, source_errors = await collect_setup_choices(session)
    new, errors = validate_setup_form(data, choices)
    current = _current_setup_values()
    if errors:
        shown = dict(current)
        shown.update({k: v for k, v in new.items() if k != "webhook_secret"})
        return web.Response(
            text=render_setup_page(choices, shown, source_errors, errors),
            content_type="text/html", status=400,
        )
    try:
        await save_options_via_supervisor(session, new)
    except aiohttp.ClientError as e:
        log.error("Einrichtung konnte nicht gespeichert werden: %s", e)
        shown = dict(current)
        shown.update({k: v for k, v in new.items() if k != "webhook_secret"})
        return web.Response(
            text=render_setup_page(choices, shown, source_errors, [f"Speichern fehlgeschlagen: {e}"]),
            content_type="text/html", status=502,
        )
    log.info("Einrichtung gespeichert (%d Wohnung(en)) - Add-on startet neu", new["homes_count"])
    webhook_path = f"/hook/{new['webhook_secret']}" if "webhook_secret" in new else None
    shown = dict(current)
    shown.update({k: v for k, v in new.items() if k != "webhook_secret"})
    asyncio.get_running_loop().call_later(
        SETUP_RESTART_DELAY, lambda: asyncio.ensure_future(restart_self(session))
    )
    return web.Response(
        text=render_setup_page(
            choices, shown, success="Gespeichert. Das Add-on startet jetzt neu – Seite in ein paar Sekunden neu laden.",
            webhook_path=webhook_path,
        ),
        content_type="text/html",
    )


def build_dashboard_app(http_session):
    """Dashboard - NUR über Home Assistant Ingress erreichbar (Port 8100, nicht
    öffentlich gemappt). Home Assistant übernimmt die Authentifizierung; ein
    eigenes Passwort ist hier bewusst nicht mehr nötig."""
    app = web.Application()
    app["http"] = http_session
    app.router.add_get("/", dashboard_page)
    app.router.add_post("/visitor", dashboard_create_visitor)
    app.router.add_post("/edit", dashboard_update_visitor)
    app.router.add_post("/delete", dashboard_delete_visitor)
    app.router.add_post("/link-existing", dashboard_link_existing)
    app.router.add_get("/status", status)
    app.router.add_get("/export.csv", export_csv)
    app.router.add_get("/scan", scan)
    app.router.add_get("/policies", policies)
    app.router.add_get("/nuki-locks", nuki_locks)
    app.router.add_get("/setup", setup_page)
    app.router.add_post("/setup", setup_save)
    return app


def check_webhook_secret():
    if not WEBHOOK_SECRET:
        log.error("webhook_secret ist leer - alle Webhooks werden abgelehnt")
    elif len(WEBHOOK_SECRET) < MIN_WEBHOOK_SECRET_LENGTH:
        log.warning(
            "webhook_secret ist kürzer als %d Zeichen und damit leicht zu erraten - bitte durch einen "
            "zufälligen Wert ersetzen (z.B. %s) und die Smoobu-Webhook-URL anpassen",
            MIN_WEBHOOK_SECRET_LENGTH, "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'",
        )


async def main():
    check_webhook_secret()
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as http_session:
        main_runner = web.AppRunner(build_main_app(http_session), access_log_class=SafeAccessLogger)
        await main_runner.setup()
        await web.TCPSite(main_runner, "0.0.0.0", 8099).start()
        log.info("Webhook auf Port 8099 gestartet")

        dashboard_runner = web.AppRunner(build_dashboard_app(http_session), access_log_class=SafeAccessLogger)
        await dashboard_runner.setup()
        await web.TCPSite(dashboard_runner, "0.0.0.0", 8100).start()
        log.info("Dashboard (nur via Ingress) auf Port 8100 gestartet")

        try:
            await asyncio.Event().wait()
        finally:
            await main_runner.cleanup()
            await dashboard_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
