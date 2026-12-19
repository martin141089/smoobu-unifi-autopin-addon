# 📘 Smoobu UniFi Access AutoPIN

📖 **[Vollständige Dokumentation](https://martin141089.github.io/smoobu-unifi-autopin-addon/)**

**Multi‑Wohnungs PIN‑ & Visitor‑Automation für UniFi Access + Nuki + Smoobu**

Sobald eine Buchung in Smoobu eingeht, entsteht automatisch ein befristeter Türcode —
an der richtigen Wohnung, für den richtigen Zeitraum, auf beiden Zutrittssystemen
gleichzeitig. Dieses Home‑Assistant‑Add-on übernimmt die vollautomatische PIN‑ und
Visitor‑Erstellung für UniFi Access und/oder Nuki Smart Locks basierend auf
Smoobu‑Buchungen — Multi‑Standort‑fähig, pro Wohnung/Tür frei kombinierbar und
generisch für beliebige Umgebungen (UDM‑SE, UniFi Access Controller, Nuki Keypad etc.).

**2** Zutrittssysteme · **4** Wohnungen max. · **PIN‑Ziffern 1–9** · **Version 3.17.2**

Es ist **komplett sicher**, denn:

✅ Alle geheimen Daten werden nur lokal im Home Assistant eingegeben  
✅ Keine IDs, Tokens oder IPs liegen im GitHub‑Repo  
✅ Alle Zugänge werden ausschließlich lokal über HTTPS abgefragt  
✅ Auto‑Scan der Türgruppen erfolgt lokal und manuell  
✅ Smoobu‑Anbindung über HMAC‑signierte Requests (keine geheimen Keys im Klartext‑Header)  
✅ Dashboard nur für eingeloggte Home‑Assistant‑Benutzer über Ingress erreichbar

***

# 🚀 Schnellstart – für alle, die das Add-on nutzen möchten

Das Add-on ist frei verfügbar (Lizenz siehe [LICENSE](LICENSE)) und lässt sich in jedes
Home Assistant OS / Supervised mit wenigen Klicks installieren:

[![Repository zu Home Assistant hinzufügen](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fmartin141089%2Fsmoobu-unifi-autopin-addon)

1. Button oben klicken (oder Repository-URL manuell hinzufügen, siehe [Installation](#-installation))
2. **„Smoobu UniFi Access AutoPIN“** installieren
3. In der Konfiguration **nur die Zugangsdaten** eintragen (Smoobu-Key + Secret,
   UniFi-Host + Token, optional Nuki-Token) und starten
4. Dashboard **„FeWo-Tür-PIN“** in der Seitenleiste öffnen → **Einrichtung**:
   Wohnungen, Türgruppen, Policies und Nuki-Schlösser aus Listen wählen, speichern
5. Die angezeigte Webhook-Adresse in Smoobu eintragen (Einstellungen → API → Webhook)

Fertig – ab jetzt bekommt jede Buchung automatisch einen befristeten Tür-PIN.

***

# ✅ So funktioniert's

Eine neue oder geänderte Buchung löst per Webhook die Kette aus. Derselbe Weg lässt
sich auch manuell im Dashboard anstoßen — etwa für Handwerker oder Reinigung,
unabhängig von einer Buchung.

```mermaid
flowchart LR
    A["Smoobu-Buchung<br/>neue / geänderte Reservierung"] -->|"Webhook, HMAC-signiert"| C
    B["Gastgeber<br/>Dashboard in der HA-Seitenleiste"] -->|"manuelle Anlage"| C
    C["AutoPIN Add-on<br/>PIN-Generator · Zeitfenster · Historie"]
    C -->|"PIN + Zeitraum"| D["UniFi Access<br/>befristeter Visitor"]
    C -->|"PIN + Zeitraum"| E["Nuki Smart Lock<br/>Keypad-Code, verifiziert"]
    C -.->|"PIN zurückschreiben (doorPin)"| A
```

Beide Zutrittssysteme erhalten **denselben PIN**, damit sich Gäste nur einen Code
merken müssen — auch wenn eine Wohnung zwei Türen mit unterschiedlichen Systemen hat.

***

# ✅ Funktionen

*   Automatische Visitor‑Erstellung in UniFi Access **und/oder** Keypad-Code-Erstellung
    auf Nuki Smart Locks — pro Wohnung frei kombinierbar (z.&nbsp;B. eine Tür UniFi,
    eine Tür Nuki, mit demselben PIN für beide)
*   Automatische PIN‑Generierung für Gäste (kryptographisch sicher, nur Ziffern 1–9,
    damit derselbe Code auf UniFi- und Nuki-Keypads funktioniert)
*   Automatische Zuordnung einer Access Policy
*   Multi‑Wohnungs‑Support (1–4 Apartments)
*   Apartment‑Routing basierend auf Smoobu Property Name
*   Tür‑Scan (Door‑Groups + Doors) im Dashboard unter `/scan`
*   Access‑Policy‑Suche im Dashboard unter `/policies`
*   Nuki-Smart-Lock-Suche im Dashboard unter `/nuki-locks`
*   **Web‑Dashboard** in der Home‑Assistant‑Seitenleiste (über Ingress, mit HA‑Login
    abgesichert): Übersicht aktueller/kommender Smoobu‑Buchungen, Übersicht bereits
    angelegter Besucher inkl. PIN sowie manuelle Besucher‑Anlage (auch unabhängig von
    Smoobu, z.&nbsp;B. für Handwerker oder Reinigung)
*   Konfigurierbare Standard‑Check‑in‑/Check‑out‑Zeiten (`default_checkin_time`,
    `default_checkout_time`), pro Besuch zusätzlich individuell anpassbar
*   Zeitraum bereits angelegter Besucher im Dashboard nachträglich änderbar (PIN
    bleibt gleich, nur der Zeitraum wird in UniFi Access und/oder Nuki aktualisiert)
*   Stornierte Buchungen entziehen den Zutritt automatisch, geänderte Buchungen passen
    den Zeitraum an (PIN bleibt gleich)
*   Optionale **Home-Assistant-Benachrichtigung** bei fehlgeschlagenen oder dauerhaft
    unbestätigten PIN-Anlagen (`notify_on_failure`) — als persistent_notification und
    als Event für eigene Automatisierungen (z.&nbsp;B. Push aufs Handy)
*   Korrekte Filterung des Smoobu‑Webhooks nach Event‑Typ (nur neue/geänderte Buchungen lösen eine PIN aus)
*   Unterstützung für Umlaute & Namens‑Trennung
*   Nicht‑blockierende Verarbeitung (asynchrones HTTP für UniFi & Smoobu)
*   Strukturierte Logs im Add-on‑Protokoll für jeden Webhook, Fehler und abgelehnte Requests
*   Keine sensiblen Daten im Code

***

# ✅ Voraussetzungen

Bevor du startest, halte Folgendes bereit:

*   **UniFi Access:** IP/Hostname des Controllers sowie ein API‑Token
    (UniFi Access → Einstellungen → Sicherheit → **Erweiterte API-Einstellungen** → API‑Token erstellen)
*   **Nuki** (nur falls du Nuki Smart Locks nutzt): ein API‑Token aus dem Nuki‑Web-Account
    (Nuki Web → Menü → **API** → Token erstellen) sowie ein **physisches Nuki Keypad**
    am jeweiligen Smart Lock — ohne Keypad kann kein PIN eingegeben werden
*   **Smoobu:** `smoobu_api_key` **und** `smoobu_api_secret`
    (Smoobu → Einstellungen → **API**)
*   Ein **Webhook‑Secret** — seit 3.17 erzeugt der Einrichtungs-Assistent es automatisch
*   Deine **Wohnungen in Smoobu** — seit 3.17 wählst du sie im Assistenten aus einer Liste
    (manuell: der Name muss 1:1 in `homeN_name` stehen)
*   Ein Weg, über den Smoobu das Add-on aus dem Internet erreicht (z.&nbsp;B. ein
    Cloudflare-Tunnel auf Port 8099 des Add-ons oder eine Portfreigabe)
*   Optional: eine **Admin-E-Mail-Adresse** (`admin_email`) als Kontaktadresse für alle in
    UniFi Access angelegten Visitoren

***

# ✅ Installation

1.  In Home Assistant zu **Einstellungen → Add-ons → Add-on Store** wechseln
2.  Oben rechts auf die drei Punkte → **Repositories** klicken und folgende URL hinzufügen:

        https://github.com/martin141089/smoobu-unifi-autopin-addon

3.  Das Add-on **„Smoobu UniFi Access AutoPIN“** in der Liste suchen und **installieren**
4.  In der Konfiguration **nur die Zugangsdaten** eintragen (`smoobu_api_key`,
    `smoobu_api_secret`, `unifi_host`, `unifi_token`, optional `nuki_api_token`), speichern
5.  Add‑on **starten** und das Dashboard **„FeWo-Tür-PIN“** in der Seitenleiste öffnen
6.  Oben auf **„Einrichtung“**: Wohnungen, Türgruppen, Policies und Nuki-Schlösser aus
    Auswahllisten wählen. Der Assistent prüft die Auswahl, erzeugt das Webhook-Secret,
    speichert und startet das Add-on neu
7.  Die angezeigte Webhook-Adresse in Smoobu eintragen (siehe unten)

Wer lieber alles von Hand einträgt, kann die IDs weiterhin über die Seiten „Türen“,
„Policies“ und „Nuki“ ermitteln und direkt in der Konfiguration setzen.

### Updates

Neue Versionen erscheinen in Home Assistant unter **Einstellungen → Add-ons** als Update.
Vor einem Update empfohlen:

*   Im Dashboard **„⬇ Liste als CSV sichern“** klicken (alle aktuellen und kommenden
    Besucher mit PIN, öffnet direkt in Excel)
*   Ein Teil-Backup nur dieses Add-ons anlegen (Einstellungen → System → Backups)

Bestehende Codes in UniFi Access und Nuki bleiben bei einem Update unverändert gültig.

***

# ✅ Konfiguration (`config.yaml`)

Das Add-on bietet dynamische Wohnungsunterstützung:

*   Anzahl der Wohnungen (1–4)
*   Pro Wohnung, beliebig kombinierbar:
    *   Smoobu‑Wohnungsname
    *   UniFi Access: Access Policy ID + Door Group ID
    *   Nuki: Smart-Lock-ID (`home1_nuki_smartlock_id` usw.) — nur ausfüllen, wenn diese
        Wohnung (oder eine ihrer Türen) über Nuki läuft. Sowohl die Dezimalform (z.&nbsp;B.
        aus `/nuki-locks`) als auch die Hex-Form (z.&nbsp;B. `442f2ae4`, wie sie oft in der
        Nuki-App angezeigt wird) werden akzeptiert.

```yaml
options:
  smoobu_api_key: ""
  smoobu_api_secret: ""
  unifi_host: ""
  unifi_token: ""
  nuki_api_token: ""
  # optional:
  # webhook_secret: ""   (erzeugt der Einrichtungs-Assistent)
  # admin_email: ""
  default_checkin_time: "15:00"
  default_checkout_time: "11:00"
  notify_on_failure: true

  homes_count: 1

  home1_name: ""
  home1_policy_id: ""
  home1_door_group_id: ""
  home1_nuki_smartlock_id: ""

  home2_name: ""
  home2_policy_id: ""
  home2_door_group_id: ""
  home2_nuki_smartlock_id: ""

  home3_name: ""
  home3_policy_id: ""
  home3_door_group_id: ""
  home3_nuki_smartlock_id: ""

  home4_name: ""
  home4_policy_id: ""
  home4_door_group_id: ""
  home4_nuki_smartlock_id: ""
```

**Wichtig seit Version 3.15:** `notify_on_failure` (Standard `true`) meldet fehlgeschlagene
oder dauerhaft unbestätigte PIN-Anlagen/-Änderungen direkt an Home Assistant — als
**persistent_notification** (erscheint sofort in der HA-Glocke, ohne weitere Einrichtung)
sowie als **Event** `smoobu_autopin_failed` mit den Feldern `guest`, `home` und `reason`.
Über das Event lässt sich z.&nbsp;B. eine Push-Benachrichtigung aufs Handy bauen:

```yaml
automation:
  - alias: "AutoPIN Fehler → Push"
    trigger:
      - platform: event
        event_type: smoobu_autopin_failed
    action:
      - service: notify.mobile_app_dein_handy
        data:
          title: "AutoPIN: Zutritt nicht angelegt"
          message: >
            {{ trigger.event.data.guest }} ({{ trigger.event.data.home }}):
            {{ trigger.event.data.reason }}
```

Dafür ist `homeassistant_api: true` im Add-on aktiviert — dadurch steht automatisch ein
`SUPERVISOR_TOKEN` zur Verfügung, ein eigener HA-Token ist nicht nötig. Deaktivierbar über
`notify_on_failure: false`.

**Wichtig seit Version 3.9:** `default_checkin_time` (Standard `15:00`) und
`default_checkout_time` (Standard `11:00`) legen die Standard‑Uhrzeiten für Ein‑/Auszug
fest — bisher galt fix 00:00–23:59 Uhr. Liefert Smoobu für eine Buchung keine konkrete
Uhrzeit (das ist bei Smoobu häufig der Fall), greifen diese Standardwerte. Sowohl beim
automatischen Anlegen per Webhook als auch im Dashboard lässt sich die Uhrzeit pro Besuch
zusätzlich individuell ändern.

**Wichtig seit Version 3.8:** `admin_email` ist optional und wird bei UniFi‑Access‑Visitoren
(automatisch per Webhook wie auch manuell im Dashboard angelegt) im `email`‑Feld hinterlegt,
damit dort ein fester Ansprechpartner statt der (bei Smoobu-Buchungen nicht zuverlässig
vorhandenen) Gäste‑E‑Mail sichtbar ist. Bei Nuki gibt es für Keypad-Codes technisch kein
vergleichbares Feld, daher bleibt `admin_email` dort ohne Wirkung.

**Wichtig seit Version 3.7:** `nuki_api_token` sowie `homeN_nuki_smartlock_id` sind komplett
optional. Eine Wohnung kann nur UniFi, nur Nuki, oder beides gleichzeitig nutzen (z.&nbsp;B.
zwei Türen mit unterschiedlichen Systemen) — je nachdem, welche Felder für sie ausgefüllt
sind. Bei beiden gleichzeitig bekommen UniFi und Nuki **denselben PIN**, damit der Gast sich
nur einen Code merken muss.

**Wichtig seit Version 3.0:** Smoobu stellt seine Public API auf HMAC‑Authentifizierung um
(der alte `Api-Key`‑Header wird am 25.09.2026 abgeschaltet). Dafür wird zusätzlich zum
bestehenden `smoobu_api_key` ein `smoobu_api_secret` benötigt. Beide findest du in deinem
Smoobu‑Account unter **Einstellungen → API**.

***

# ✅ Door‑Scan, Policy‑ & Nuki-Lock-Suche verwenden

Das Add-on enthält lokale Hilfsseiten, um die für die Konfiguration nötigen IDs zu finden —
seit 3.16 nur noch im Dashboard (Home-Assistant-Seitenleiste „FeWo-Tür-PIN“, unten unter
„Einrichtung & Diagnose“), also nur mit HA-Login. Auf Port 8099 läuft nur noch der Webhook.

### Türgruppen & Türen:

    Dashboard → Einrichtung & Diagnose → scan

Ausgabe‑Beispiel:

    === TÜRGRUPPE ===
    NAME: EG Wohnung
    ID:   5c496423-...

       - TÜR: Eingang EG → 6ff875d2-...

    === TÜRGRUPPE ===
    NAME: DG Wohnung
    ID:   e311ca94-...
       - TÜR: Eingang DG → d5573467-...

### Access Policies:

    Dashboard → Einrichtung & Diagnose → policies

### Nuki Smart Locks (nur relevant, wenn du Nuki nutzt):

    Dashboard → Einrichtung & Diagnose → nuki-locks

Ausgabe‑Beispiel:

    Gefundene Nuki Smart Locks:

    NAME: Haustür Wohnung 1   ID: 12345678

### Diese IDs trägst du im Add-on ein:

*   `home1_door_group_id:` / `home1_policy_id:` (UniFi)
*   `home1_nuki_smartlock_id:` (Nuki, falls genutzt)
*   `home2_door_group_id:` / `home2_policy_id:` / `home2_nuki_smartlock_id:`
*   …

***

# ✅ Dashboard verwenden

Das Dashboard läuft über **Home Assistant Ingress** und erscheint nach dem Start des
Add-ons als eigener Menüpunkt **„FeWo-Tür-PIN“** in der Home‑Assistant‑Seitenleiste.
Ein Klick genügt — es ist automatisch mit deinem HA‑Login abgesichert, ein separates
Passwort ist nicht nötig und wird auch nicht mehr abgefragt.

Das Dashboard zeigt:

*   Eine Tabelle **„Aktuelle & kommende Besucher“** mit allen bereits angelegten
    Besuchern inkl. Gast, Wohnung, **PIN**, Zeitraum, verwendetem/n System(en)
    (UniFi/Nuki) und Quelle (Smoobu‑Webhook oder manuell angelegt). Da UniFi Access den
    Klartext‑PIN nach der Anlage nicht mehr zurückgibt, merkt sich das Add-on diese
    Zuordnung selbst lokal. Vergangene Aufenthalte werden automatisch ausgeblendet, es
    werden nur aktuelle und kommende Besuche angezeigt. Zusätzlich werden Visitors
    angezeigt, die direkt in UniFi Access existieren, aber nicht über dieses Add-on
    angelegt wurden (z.&nbsp;B. manuell in der UniFi-App) — hier ist der PIN als
    „unbekannt“ markiert, da UniFi ihn nachträglich nicht mehr im Klartext herausgibt.
*   Einen Link **„Bearbeiten“** pro Besucher, über den sich Anreise/Abreise (Datum
    **und** Uhrzeit) nachträglich ändern lassen — der PIN bleibt dabei unverändert, es
    wird nur der Zeitraum in UniFi Access und/oder Nuki aktualisiert. Verfügbar nur für
    Besucher, die über dieses Add-on angelegt wurden; bei älteren Einträgen sowie
    extern angelegten UniFi-Visitoren steht stattdessen „–“. Für Besucher, die vor der
    Einführung dieser Funktion (Version 3.12.0) angelegt wurden, erscheint stattdessen
    ein Hinweis-Banner mit Button **„Jetzt verknüpfen“**, der sie einmalig in UniFi
    Access/Nuki wiederfindet und nachträglich bearbeitbar macht.
*   Eine Tabelle aller aktuellen und kommenden Smoobu‑Buchungen (Gast, Wohnung, An‑/Abreise)
*   Einen Link „Besucher anlegen“ pro Buchung, der das Formular darunter mit Name, Wohnung
    und Zeitraum (inkl. Uhrzeit, sofern von Smoobu geliefert, sonst Standardzeiten) vorausfüllt
*   **Zutritt löschen** (seit 3.16) in der Bearbeiten-Ansicht: löscht UniFi-Visitor und
    Nuki-Code, z.&nbsp;B. für Testcodes oder Stornierungen, die nicht über Smoobu kamen
*   **Einrichtung & Diagnose** (seit 3.16, unten auf der Seite): Einrichtungs-Assistent
    (seit 3.17), Status, Türgruppen-Scan, Access Policies und Nuki Smart Locks
*   **Navigation** (seit 3.17.1): Kopfzeile mit Links auf allen Seiten, automatischer
    Dunkelmodus
*   **CSV-Export** (seit 3.17.2): „⬇ Liste als CSV sichern“ lädt alle aktuellen und
    kommenden Besucher mit PIN, Zeitraum und IDs herunter, z.&nbsp;B. vor einem Update
*   Ein Formular zur **manuellen** Besucher‑Anlage — auch komplett unabhängig von einer
    Smoobu‑Buchung (z.&nbsp;B. für Handwerker oder Reinigungspersonal) — mit frei wählbarem
    Datum **und** Uhrzeit für An‑ und Abreise

Beim Absenden wird wie beim automatischen Ablauf ein zufälliger PIN erzeugt und je nach
Konfiguration der gewählten Wohnung ein befristeter Visitor in UniFi Access und/oder ein
Keypad-Code auf dem zugehörigen Nuki Smart Lock angelegt; der PIN wird direkt im Dashboard
angezeigt und erscheint anschließend auch in der Besucherübersicht. Wurde der Besucher über
„Besucher anlegen“ **aus einer konkreten Smoobu‑Buchung heraus** angelegt, wird der PIN
zusätzlich als `doorPin`‑Platzhalter an genau diese Buchung übertragen — genau wie beim
automatischen Webhook‑Ablauf, damit er z.&nbsp;B. per `[doorPin]` in einer Smoobu‑Nachricht
an den Gast verschickt werden kann. Nur bei komplett unabhängiger, manueller Anlage (ohne
Buchungsbezug, z.&nbsp;B. für Handwerker oder Reinigungspersonal) entfällt die
Rückschreibung, da es keine Buchung gibt, an die geschrieben werden könnte.

**Sicherheitshinweis:** Der interne Dashboard‑Port (8100) wird bewusst **nicht** direkt im
Netzwerk exponiert — er ist ausschließlich über den Ingress‑Proxy von Home Assistant
erreichbar, also nur für bereits eingeloggte HA‑Benutzer. Auf Port 8099 läuft seit 3.16
ausschließlich der Webhook (`POST`); `/scan`, `/policies` und `/nuki-locks` sind dort nicht
mehr erreichbar, weil sie ohne Anmeldung Wohnungs-, Türgruppen- und Schloss-IDs preisgaben.

***

# ✅ Smoobu Webhook konfigurieren

Webhook URL:

    https://DEINE-DOMAIN/hook/DEIN_SECRET

(oder lokal `http://HOMEASSISTANT-IP:8099/hook/DEIN_SECRET`). Die bisherige Form
`/?secret=DEIN_SECRET` funktioniert weiterhin. Alternativ kann ein vorgeschalteter Proxy
das Secret als Header `X-Webhook-Secret` mitschicken. Smoobu selbst kann nur eine URL
hinterlegen, keine eigenen Header.

**Secret:** mindestens 24 zufällige Zeichen, z.&nbsp;B. erzeugt mit
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Kürzere Secrets werden
beim Start im Log angemahnt. Seit 3.16 steht das Secret nicht mehr im Add-on-Protokoll
(Query und `/hook/...`-Pfad werden im Zugriffslog maskiert).

Smoobu sendet an diese eine URL **alle** Ereignistypen (neue Buchung, geänderte Buchung,
Stornierung, Preis-/Verfügbarkeitsänderungen, neue Nachrichten, …) — eine Auswahl einzelner
Events ist in Smoobu selbst nicht möglich. Das Add-on filtert deshalb intern und reagiert nur
so (seit 3.16):

| Ereignis | Verhalten |
|---|---|
| `newReservation` | Zutritt anlegen (UniFi und/oder Nuki, gleicher PIN), PIN als `doorPin` an Smoobu. Ist die Buchung schon bekannt, wird nichts doppelt angelegt. |
| `updateReservation` | Zeitraum des bestehenden Zutritts anpassen, **PIN bleibt gleich**. Wechselt die Wohnung, wird der alte Zutritt entzogen und neu angelegt. |
| `cancelReservation` / `deleteReservation` | Zutritt entziehen: UniFi-Visitor und Nuki-Code werden gelöscht. |
| Gesperrter Zeitraum (`is-blocked-booking`, „Blocked channel“) | mit HTTP 200 ignoriert (bis 3.15 HTTP 400 → Smoobu wiederholte stundenlang). |
| alle anderen (`newMessage`, `updateRates`, …) | mit HTTP 200 ignoriert. |

Schlägt ein System beim Anlegen fehl, wird das Angelegte gespeichert und mit HTTP 502
geantwortet. Smoobu wiederholt dann, und der nächste Versuch holt nur das fehlende System
mit demselben PIN nach. Buchungen ohne Gastname, für unbekannte Wohnungen oder mit
ungültigem Datum werden mit HTTP 200 quittiert (eine Wiederholung würde nichts ändern) und
im Log bzw. per HA-Benachrichtigung gemeldet. Gastdaten (E-Mail, Telefon) werden nicht mehr
ins Log geschrieben.

Platzhalter in Nachrichten:

    Tür-PIN: [doorPin]

***

# ✅ Run Mode

Nach Abschluss aller Konfigurationen:

*   Add-on starten
*   Gäste erhalten automatisch PINs
*   Visitors erscheinen im UniFi Access und/oder Codes auf dem Nuki Keypad, je nach
    Konfiguration der jeweiligen Wohnung
*   Türgruppen werden korrekt zugeordnet
*   Der Fortschritt jedes Webhooks (angenommen, ignoriert, fehlgeschlagen) ist im Add-on‑Log sichtbar
*   Nuki-Codes werden nach dem Anlegen zusätzlich verifiziert (Nukis API ist
    asynchron) — bleibt ein Code zunächst unbestätigt, wird bis zu 5 Minuten im
    Hintergrund weitergeprüft und der Eintrag korrigiert sich bei Erfolg automatisch,
    ohne UniFi oder die Smoobu-PIN-Rückschreibung zu blockieren

***

# ✅ Dateistruktur des Add-ons

    /
    ├── config.yaml
    ├── run.py
    ├── DOCS.md          (Dokumentation, wird in Home Assistant angezeigt)
    ├── CHANGELOG.md     (Changelog, wird in Home Assistant angezeigt)
    └── Dockerfile

***

# ✅ Entstehung

Die wichtigsten Ausbaustufen, von der ersten Code-Durchsicht bis zur robusten
Zwei-Systeme-Automation:

| Version | Meilenstein | Beschreibung |
|---|---|---|
| v1.x | Grundgerüst | Vom blockierenden Prototyp zum durchgängig asynchronen Add-on, mit strukturiertem Logging und sicherer PIN-/Secret-Erzeugung |
| v3.0 | HMAC-Migration | Rechtzeitig auf Smoobus signierte Authentifizierung umgestellt, bevor der alte Klartext-Key abgeschaltet wird |
| v3.5 | Web-Dashboard | Buchungsübersicht und manuelle Besucher-Anlage direkt in der Home-Assistant-Seitenleiste |
| v3.6 | Ingress-Login | Basic-Auth abgelöst durch native Home-Assistant-Authentifizierung |
| v3.7 | Nuki-Unterstützung | Zweites Zutrittssystem, pro Wohnung oder sogar pro Tür frei mit UniFi Access kombinierbar |
| v3.8 | Verifizierte Zustellung | Prüfung, ob Nuki-Codes tatsächlich ankommen, plus konfigurierbare Admin-Kontaktadresse |
| v3.9 | Besucher-Historie | Lokale, persistente PIN-Zuordnung sowie frei einstellbare Check-in-/-out-Zeiten |
| v3.10 | Fein-Schliff | Abgleich mit extern angelegten UniFi-Visitoren, mobile Kartenansicht, Status-Badges |
| v3.11 | Nuki-Retry | Mehrfache Bestätigungsprüfung statt einmaligem Check — robuster gegen Sync-Verzögerungen |
| v3.12 | Zeitraum-Bearbeitung | Anreise/Abreise bereits angelegter Besucher im Dashboard änderbar, PIN bleibt gleich |
| v3.16 | Zuverlässigkeit & Sicherheit | Stornos entziehen den Zutritt, keine Duplikate bei Änderungen, UniFi-Fehler werden erkannt, Diagnose nur noch mit HA-Login |
| v3.17 | Einrichtungs-Assistent | Wohnungen, Türgruppen, Policies und Nuki per Auswahlliste, Secret automatisch, neues Design, CSV-Export |

***

# ✅ Changelog

Siehe [smoobu-unifi-autopin/CHANGELOG.md](smoobu-unifi-autopin/CHANGELOG.md) für die
vollständige Versionshistorie. Dieselbe Datei wird auch im Update-Dialog von Home Assistant
angezeigt.

***
