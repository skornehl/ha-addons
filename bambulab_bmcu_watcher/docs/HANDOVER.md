Übergabe: bambulab-bmcu-watcher (Home-Assistant-App)
Für die RC-Session: Dieses Dokument ist dein vollständiger Auftrag. Alles, was hier als verifiziert markiert ist, stammt aus gelesenem Quellcode bzw. offizieller Doku (Stand 2026-11-30). Alles, was als offen markiert ist, musst du am echten Drucker prüfen oder mit dem User klären. Baue in Phasen (siehe §11) und gehe erst zur nächsten, wenn die Abnahmekriterien erfüllt sind.

1. Ziel in einem Satz
Eine Home-Assistant-App (früher „Add-on“), die sich lokal per MQTT mit einem Bambu Lab P1S mit BMCU verbindet, den BMCU-bedingten Startfehler 050X-409D erkennt und den zuletzt gesendeten Druckauftrag automatisch erneut startet (max. N Versuche), ohne andere Bambu-Integrationen in HA zu stören.

2. Hintergrund (warum es das braucht)
BMCU = Open-Source-Mehrfarbeinheit (Community-Alternative zum AMS), Firmware z. B. von jarczakpawel/BMCU-C-PJARCZAK. Beim User: BMCU-Firmware 11.00.00.00 (aktuell), P1S-Firmware „11“ laut User (genaue Version offen, siehe §12; in meinen Quellen ist 01.10.00.00 die neueste P1S-Version).
Seit der „Authorization Control“ (P1-Serie ab 01.08.02.00) prüft der Drucker Geräte am Bus per Zertifikat (Bus-Frames 0x040D/0x040E). Die BMCU kann das nicht.
Folge (beim User beobachtet): Beim Start eines Drucks meldet der Drucker sehr oft einen AMS-Versions-/Firmware-Fehler und bricht ab. Nach 2–3 erneuten Sendungen startet der Druck. Community-Berichte: „manchmal 4× Fehler, beim 5. Mal druckt er“.
Der modifizierte Slicer OrcaStudio (jarczakpawel/OrcaStudio, AGPL-3.0) löst genau das slicer-seitig: Er quittiert den Fehler und sendet den Druck bis zu 3× automatisch neu. Offiziell nur für A1/A1 mini beworben, der Code prüft aber kein Druckermodell, nur den Fehlercode. Unsere App macht dasselbe slicer-unabhängig als Hintergrunddienst in HA.

3. Nicht-Ziele
Keine Umgehung der Zertifikatsprüfung am Bus. Wir ändern weder Drucker- noch BMCU-Firmware.
Kein eingebetteter, aus Bambu Connect extrahierter X.509-Schlüssel (rechtlich/ToS heikel, kann jederzeit gesperrt werden). Schreibende Befehle funktionieren daher nur im Developer Mode (siehe §6.5).
Kein Ersatz für ha-bambulab oder BamBuddy (keine Temperatur-/Kamera-/AMS-Entitäten usw.).
Keine Cloud-Anbindung. Ausschließlich lokales LAN.
v1: ein Drucker. Mehrere Drucker erst später (Schema so anlegen, dass es erweiterbar ist).

4. Kollisionsfreiheit (harte Anforderung des Users)
Der User nutzt bzw. plant: die Bambu-Lab-Integration aus dem HA-Marketplace (= greghesp/ha-bambulab, Domain bambu_lab; HA 2026.11 hat HACS durch den eingebauten Marketplace ersetzt) und ein „neues Bambu-Lab-Add-on“. Gemeint ist sehr wahrscheinlich BamBuddy (HA-App + separate Integration Spegeli/hacs_bambuddy). Offen: beim User kurz bestätigen lassen, welches genau.

Regeln, die die App einhalten muss:
- App-Slug / Name: Slug bambulab_bmcu_watcher, Anzeigename „Bambu Lab BMCU Watcher“. Niemals Domain/Präfix bambu_lab oder bambuddy verwenden.
- Ports: Keine Host-Ports. BamBuddy belegt u. a. 8000 und für seinen virtuellen Drucker 8883/990/322 u. a. Wenn später eine Web-UI kommt: nur über Ingress.
- MQTT zum Drucker: Genau eine Verbindung, eigene Client-ID bmcu-watcher-<uuid4> (ha-bambulab nutzt ha-bambulab-<uuid>, BamBuddy bambuddy_<serial>_…). Gleiche Client-IDs würden sich gegenseitig rauswerfen.
- Last auf dem Drucker: pushall nur einmal beim Connect (und höchstens alle ≥ 5 min, falls Zustand fehlt). P1-Firmware schickt sonst nur Deltas und ist empfindlich gegen häufige pushalls. Reconnect mit exponentiellem Backoff (5 s → max. 5 min), damit wir anderen Clients keine Verbindungsplätze wegnehmen (die P1-Serie hat ein begrenztes Verbindungslimit).
- Schreibende Befehle: Nur auf die konfigurierten BMCU-Fehlercodes reagieren. Nie andere HMS-/print_error-Fehler quittieren oder ignorieren.
- Doppelte Retries: ha-bambulab, BamBuddy, OrcaStudio oder der User selbst könnten parallel „Retry“ drücken. Vor jedem eigenen Resend prüfen, ob in den letzten X Sekunden ein neuer project_file auf dem Request-Topic gesehen wurde (jemand anderes war schneller) → dann eigenen Retry abbrechen.
- Druckerzustand: Niemals project_file senden, wenn gcode_state ∈ {PREPARE, SLICING, RUNNING, PAUSE}. Der Drucker antwortet sonst mit 0500_4004 „Device is busy“, und auf manchen Modellen bricht das den laufenden Druck ab (aus BamBuddy-Code, §13).
- HA-Entitäten: Nur über MQTT-Discovery am HA-Broker (Mosquitto-App), unique_id-Präfix bambulab_bmcu_watcher_, eigenes Gerät „BMCU Watcher (<Seriennummer>)“. Keine Entitäten im Namensraum von ha-bambulab. Die Ziel-Entity-IDs sensor.bmcu_watcher_* usw. sind kollisionsfrei.
- HA-Events: Eigene Event-Typen bambulab_bmcu_watcher_* (siehe §9).
- Persistenz: Nur /data (App-intern). Kein Schreiben in /config.
Optional, nicht in v1: Statt eigener Druckerverbindung ha-bambulab mitnutzen (dessen print_error-Sensor plus Service bambu_lab.print_project_file). Das geht nicht als Ersatz, weil ha-bambulab den ursprünglichen project_file-Befehl (inkl. AMS-Mapping) nicht kennt.

5. HA-App-Vorgaben (Stand 2026, verifiziert in der offiziellen Doku)
Add-ons heißen jetzt „Apps“. Doku: developers.home-assistant.io/docs/apps/configuration, Vorlage: Repo home-assistant/apps-example (Stand 2026-11-23).
build.yaml ist abgeschafft. Basis-Image per FROM im Dockerfile. Seit Supervisor 2026.04.0 wird BUILD_FROM nicht mehr automatisch gesetzt. Labels per LABEL im Dockerfile. Siehe Blogpost „Migrating app builds to Docker BuildKit“ (2026-04-02).
Architekturen: nur aarch64, amd64. armhf/armv7/i386 sind deprecated (Warnung).
map-Typ für die HA-Config heißt jetzt homeassistant_config. Wir brauchen ihn aber nicht.
s6-overlay v3 → init: false in config.yaml, Dienst unter rootfs/etc/services.d/<name>/run + finish (Muster aus apps-example übernehmen).
CI: Workflows aus apps-example kopieren (builder.yaml, build-app.yaml, lint.yaml; neue composite Actions home-assistant/builder, nicht mehr home-assistant/builder@master). Image generisch, z. B. ghcr.io/<owner>/bambulab-bmcu-watcher (ohne {arch}).

Repo-Layout (Vorschlag)
bambulab-bmcu-watcher/                 # GitHub-Repo = App-Repository
├── repository.yaml                    # name, url, maintainer
├── README.md                          # Installation (my.home-assistant.io-Link), Warnhinweise
├── LICENSE                            # siehe §12 (Lizenzentscheidung)
├── .github/workflows/                 # aus apps-example
└── bambulab_bmcu_watcher/             # App-Ordner (= slug)
    ├── config.yaml
    ├── Dockerfile
    ├── DOCS.md                        # Nutzerdoku (Developer Mode, Modi, Fehlercodes)
    ├── README.md
    ├── CHANGELOG.md
    ├── icon.png / logo.png
    ├── translations/en.yaml, de.yaml
    ├── requirements.txt               # paho-mqtt>=2,<3 (gepinnt)
    └── rootfs/
        ├── etc/services.d/bmcu-watcher/{run,finish}
        └── usr/src/bmcu_watcher/      # Python-Paket
            ├── __main__.py
            ├── config.py              # liest /data/options.json
            ├── printer_mqtt.py        # Verbindung, TLS, Topics, Merge der Delta-Pushes
            ├── state.py               # zusammengeführter Druckerzustand
            ├── codes.py               # Fehlercodes, Dekodierung
            ├── retry.py               # State-Machine (§7)
            ├── ha_bridge.py           # MQTT-Discovery + Events/Notify
            └── redact.py              # Access-Code/URLs maskieren
tests/                                 # pytest, ohne echten Drucker (§10)

config.yaml (Entwurf)
name: "Bambu Lab BMCU Watcher"
version: "0.1.0"
slug: bambulab_bmcu_watcher
description: "Erkennt BMCU-Startfehler (050X-409D) am Bambu-Lab-Drucker und startet den Druck automatisch neu."
url: "https://github.com/<owner>/bambulab-bmcu-watcher"
arch: [aarch64, amd64]
init: false
startup: application
boot: auto
stage: experimental
homeassistant_api: true          # Events + persistent_notification + notify-Service
services:
  - mqtt:want                    # HA-Broker für Discovery (optional)
options:
  printer_host: ""
  printer_serial: ""
  access_code: ""
  mode: observe                  # observe | notify | retry
  max_retries: 3
  retry_countdown_seconds: 3
  ready_timeout_seconds: 20
  recent_foreign_dispatch_seconds: 10
  error_codes: ["0500409D", "0501409D", "0502409D", "0503409D"]
  suppress_hms_codes: ["0500040000010044", "0501040000010044", "0502040000010044", "0503040000010044"]
  ha_mqtt_discovery: true
  log_level: info
schema:
  printer_host: str
  printer_serial: "match(^[0-9A-Z]{10,20}$)"
  access_code: password
  mode: "list(observe|notify|retry)"
  max_retries: "int(1,10)"
  retry_countdown_seconds: "int(1,60)"
  ready_timeout_seconds: "int(5,120)"
  recent_foreign_dispatch_seconds: "int(0,120)"
  error_codes: ["match(^[0-9A-Fa-f]{8}$)"]
  suppress_hms_codes: ["match(^[0-9A-Fa-f]{16}$)"]
  ha_mqtt_discovery: bool
  notify_service: "str?"         # z. B. notify.mobile_app_handy (optional)
  log_level: "list(debug|info|warning|error)"
image: "ghcr.io/<owner>/bambulab-bmcu-watcher"

Dockerfile (Entwurf)
ARG BUILD_FROM=ghcr.io/home-assistant/base:3.23
FROM ${BUILD_FROM}
RUN apk add --no-cache python3 py3-pip
COPY requirements.txt /tmp/requirements.txt   # Build-Kontext = App-Ordner (wie in apps-example)
RUN pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt
COPY rootfs /
LABEL \
  io.hass.type="app" \
  io.hass.arch="aarch64|amd64" \
  org.opencontainers.image.title="Home Assistant App: Bambu Lab BMCU Watcher" \
  org.opencontainers.image.source="https://github.com/<owner>/bambulab-bmcu-watcher"
Offen: Ob es ein offizielles base-python-Image für Alpine 3.23 gibt, prüfen. Sonst bleibt es bei base + apk python3. Base-Tag pinnen.

6. Drucker-Protokoll (verifiziert aus Code von OrcaStudio, BamBuddy und ha-bambulab)
6.1 Verbindung
MQTT über TLS, <printer_host>:8883, Benutzer bblp, Passwort = LAN-Access-Code (8-stellig, Drucker-Display → WLAN).
Zertifikat ist selbstsigniert: ssl_context.check_hostname = False, verify_mode = CERT_NONE (so machen es BamBuddy und ha-bambulab). Später optional die Bambu-CA bündeln.
paho-mqtt 2.x, CallbackAPIVersion.VERSION2, MQTT 3.1.1.
6.2 Topics
Abonnieren: device/<SERIAL>/report (Statusberichte, Antworten).
Senden: device/<SERIAL>/request.
Zusätzlich device/<SERIAL>/request abonnieren, um die project_file-Befehle des Slicers mitzulesen. Achtung: Nicht jeder Broker erlaubt das. BamBuddy behandelt drei Fälle: (a) SUBACK mit Fehlercode → abgelehnt, (b) Broker trennt innerhalb von ~10 s nach dem Subscribe → wahrscheinlich abgelehnt (nach mehreren Fehlschlägen deaktivieren), (c) SUBACK ok → aktiv. Das genauso implementieren und das Ergebnis in /data/state.json cachen. Ohne Request-Topic → kein automatischer Resend möglich, die App fällt auf notify zurück (klar loggen + HA-Benachrichtigung).
Im Cloud-Modus kommen Slicer-Befehle über die Bambu-Cloud, nicht über den lokalen Broker. Mitlesen klappt also realistisch nur, wenn der Slicer per LAN druckt (Developer Mode). Offen, am Gerät prüfen.
6.3 Relevante Felder in report ({"print": {...}})
print_error (int, 32 Bit): 0 = kein Fehler. Kurzcode = MMMM_EEEE (High/Low 16 Bit).
hms (Liste von {attr, code}): langer HMS-Code = %08X(attr) + %08X(code), z. B. 0500040000010044.
gcode_state: IDLE | PREPARE | SLICING | RUNNING | PAUSE | FINISH | FAILED.
subtask_id, job_id, subtask_name, gcode_file, mc_percent, layer_num.
P1-Serie sendet Deltas: Jede Nachricht enthält nur geänderte Felder. Der Zustand muss gemergt werden (Dict-Update), nicht ersetzt.
6.4 Fehlercodes
- print_error 0x0500409D (= 83902621), 0x0501409D, 0x0502409D, 0x0503409D (X = AMS-Index 0–3): Druckstart wegen BMCU/AMS-Prüfung abgelehnt → Retry-Auslöser. Quelle OrcaStudio DeviceManager.cpp. Für P1S unbestätigt → Phase 1 klärt das.
- HMS 050X_0400_0001_0044: „The firmware of AMS A does not match the printer.“ (Warnung). Bambu-Wiki/OrcaStudio blendet es aus. Nur loggen bzw. als Attribut zeigen, nicht quittieren.
- HMS 050X_0600_0001_0010: wird von OrcaStudio ebenfalls ausgeblendet, Bedeutung nicht geprüft. Nur loggen.
- print_error 0x0300400C (= 50348044): „The task was canceled“ (User-Aktion). Ignorieren, beendet einen laufenden Retry-Zyklus.
- 0500_4004: „Device is busy and cannot start a new task“. Indiz für zu frühen Resend → Zyklus abbrechen + warnen.
- HMS 0500050000010007: „MQTT command verification failed“: Drucker verwirft unsignierte Befehle (Developer Mode aus) → Status developer_mode_required, keine weiteren Schreibversuche.
6.5 Befehle (JSON auf request; sequence_id als String, fortlaufend)
// Status einmalig anfordern
{"pushing": {"sequence_id": "1", "command": "pushall", "version": 1, "push_target": 1}}
// Druckfehler quittieren (OrcaStudio: command_clean_print_error)
{"print": {"command": "clean_print_error", "sequence_id": "2", "subtask_id": "<subtask_id aus report>", "print_error": 83902621}}
// Fehlerdialog am Display schließen (OrcaStudio: command_clean_print_error_uiop)
{"system": {"command": "uiop", "sequence_id": "3", "name": "print_error", "action": "close", "source": 1, "type": "dialog", "err": "0500409D"}}
// HMS ignorieren (OrcaStudio: command_hms_ignore; err = Dezimalstring des print_error)
{"print": {"command": "ignore", "sequence_id": "4", "err": "83902621", "param": "reserve", "job_id": "<job_id aus report>"}}
// Resend: exakt das mitgelesene project_file-Objekt, nur sequence_id neu setzen
{"print": {"command": "project_file", "sequence_id": "5", "param": "Metadata/plate_1.gcode", "url": "ftp://<datei>.3mf", "subtask_name": "...", "use_ams": true, "ams_mapping": [ ... ], "bed_leveling": true, "flow_cali": false, ... }}
Ab Authorization-Control-Firmware werden schreibende Befehle ohne Signatur nur im Developer Mode (Drucker: Einstellungen → LAN-only → Developer Mode) angenommen. Folge für den User: Bambu Handy/Cloud funktionieren dann nicht. Lesende Abfragen (pushall, get_version) funktionieren laut BamBuddy-Code auch ohne Developer Mode. Damit läuft Phase 1 (observe) voraussichtlich ohne Developer Mode. Am Gerät prüfen.
url aus dem mitgelesenen Befehl kann bei Cloud-Drucken eine signierte HTTPS-URL sein (läuft ab, ist sensibel). v1: nur ftp://- und file://-URLs resenden, andere → notify.

7. Retry-State-Machine
Zeitwerte übernommen aus OrcaStudio (BMCU_AUTO_RETRY_COUNTDOWN_SECONDS=3, MAX_ATTEMPTS=3, MAX_READY_CHECKS=20 à 1 s, Quittier-Befehle frühestens alle 1,5 s, Resend frühestens alle 2,5 s).
IDLE_WATCHING
  ├─ project_file auf Request-Topic gesehen → last_dispatch = payload, ts; attempts = 0
  └─ print_error ∈ error_codes und last_dispatch vorhanden → ERROR_SEEN (Event bambulab_bmcu_watcher_error)
ERROR_SEEN
  ├─ mode = observe → nur loggen → IDLE_WATCHING
  ├─ mode = notify  → Benachrichtigung → IDLE_WATCHING
  └─ mode = retry:
        attempts ≥ max_retries → EXHAUSTED (Benachrichtigung „bitte manuell neu senden / BMCU resetten“)
        sonst: clean_print_error + uiop close (+ ignore, falls job_id vorhanden) → WAIT_READY
WAIT_READY (max. ready_timeout_seconds, 1-s-Ticks)
  ├─ gcode_state ∈ {IDLE, FINISH, FAILED} und print_error == 0 → COUNTDOWN
  ├─ neuer fremder project_file < recent_foreign_dispatch_seconds → ABORTED_FOREIGN
  └─ Timeout → EXHAUSTED (Grund: printer_not_ready)
COUNTDOWN (retry_countdown_seconds)
  └─ erneut prüfen (Zustand, fremde Dispatches), dann project_file resend; attempts += 1 → VERIFY
VERIFY (bis 60 s)
  ├─ gcode_state ∈ {PREPARE, RUNNING} ohne print_error → SUCCESS (Event, Zähler), reset → IDLE_WATCHING
  ├─ print_error ∈ error_codes erneut → ERROR_SEEN
  ├─ 0500_4004 / 0x0300400C / HMS 0500050000010007 → ABORTED (mit Grund)
  └─ Timeout → EXHAUSTED
Zusätzliche Regeln:
Ein Retry-Zyklus gehört zu genau einem last_dispatch. Ein neuer Dispatch (von wem auch immer) beendet den alten Zyklus.
Bei MQTT-Disconnect während eines Zyklus: Zyklus abbrechen (kein Resend „blind“ nach Reconnect).
max_retries niemals > 10 (Schema). Nach EXHAUSTED keine weiteren Versuche, bis ein neuer Dispatch kommt.

8. Betriebsmodi
- observe (Default): Verbindet, merged Zustand, loggt Fehlercodes, HMS, gcode_state-Wechsel und (redigierte) project_file-Dispatches. Schreibt zusätzlich ein Diagnose-JSONL nach /data/diagnostics/YYYY-MM-DD.jsonl (Rotation, max. 7 Tage). Developer Mode: voraussichtlich nein.
- notify: wie observe + HA-Benachrichtigung/Event bei BMCU-Fehler. Developer Mode: voraussichtlich nein.
- retry: volle State-Machine (§7). Developer Mode: ja.

9. HA-Anbindung
MQTT-Discovery (wenn ha_mqtt_discovery: true und die Supervisor-Service-API mqtt verfügbar ist; Zugangsdaten über bashio::services mqtt holen):
sensor.bmcu_watcher_status: connected | disconnected | watching | retrying | exhausted | developer_mode_required | request_topic_unavailable
sensor.bmcu_watcher_last_error: letzter Code + Zeitstempel (Attribute: Versuch, Job-Name)
sensor.bmcu_watcher_retries_total (state_class total_increasing), sensor.bmcu_watcher_retries_success_total
select.bmcu_watcher_mode (observe/notify/retry, zur Laufzeit umschaltbar, persistiert in /data)
binary_sensor.bmcu_watcher_request_topic_available
Gerät: Name „BMCU Watcher (<Serial>)“, Hersteller „bambulab-bmcu-watcher“, via_device nicht auf das ha-bambulab-Gerät setzen (keine Kopplung).
Events über die Core-API (homeassistant_api: true, POST http://supervisor/core/api/events/<type>, Header Authorization: Bearer $SUPERVISOR_TOKEN): bambulab_bmcu_watcher_error, bambulab_bmcu_watcher_retry, bambulab_bmcu_watcher_success, bambulab_bmcu_watcher_exhausted.
Benachrichtigung: persistent_notification.create immer bei exhausted/developer_mode_required. Optional zusätzlich notify_service.
Ohne Mosquitto-App muss die App trotzdem voll funktionieren (dann nur Events und Benachrichtigungen).

10. Sicherheit, Datenschutz, Qualität
Access-Code ist ein Geheimnis: Schema-Typ password, nie loggen. redact.py maskiert Access-Code, Seriennummer (bis auf letzte 4 Zeichen) und url-Felder in project_file. BamBuddy loggt project_file aus demselben Grund nur mit Namen.
Keine eingehenden Ports, kein host_network, keine Privilegien, AppArmor-Profil aus apps-example übernehmen und anpassen.
Lizenz-Hygiene: OrcaStudio und BamBuddy sind AGPL-3.0. Keinen Code kopieren, nur die hier beschriebenen Protokoll-Fakten verwenden (siehe §12, Lizenzentscheidung).
Tests (pytest, ohne Drucker):
Unit: Code-Dekodierung (print_error ↔ Kurzcode, HMS-Langcode), Delta-Merge, Redaction.
State-Machine mit simulierter Zeit und eingespielten Nachrichten: Erfolg nach 1/2/3 Versuchen, Exhausted, fremder Dispatch, Busy-Zustand, Disconnect, Developer-Mode-Fehler, Request-Topic abgelehnt (SUBACK-Fehler und Disconnect-nach-Subscribe).
Fixtures aus den echten Diagnose-JSONLs von Phase 1 (redigiert) übernehmen.
Optional Integrationstest mit Mosquitto im Container (TLS, Fake-Drucker-Skript).
Lint: ruff, mypy (locker), Hadolint, YAML-Lint, App-Lint-Action aus apps-example.

11. Phasenplan und Abnahme
Phase 0: Gerüst. Repo nach §5 anlegen, CI grün (Build für aarch64 + amd64), App ist in HA über die Repository-URL installierbar und startet (loggt nur „config ok“). Abnahme: Installation auf dem HA des Users per Repository-URL klappt. Keine Warnungen vom Supervisor (deprecated arch/map/build.yaml).
Phase 1: observe + Diagnose (wichtigste Phase, klärt die offenen Fakten). Verbindung, Delta-Merge, Request-Topic-Probe, Logging/JSONL. User lässt die App laufen und startet einen Druck, bis der BMCU-Fehler auftritt (normaler Slicer-Workflow). Abnahme: Im Log/JSONL sind sichtbar: (1) der genaue print_error-Wert beim P1S, (2) ob das Request-Topic mitlesbar ist und der project_file des Slicers inkl. ams_mapping ankommt, (3) ob im aktuellen Modus (Cloud oder LAN/Developer) gelesen werden kann. Ergebnis im README unter „Getestet mit“ dokumentieren. Falls der Code nicht 050X409D ist: Default-error_codes anpassen, bevor Phase 2 beginnt.
Phase 2: retry. State-Machine §7, alle Tests aus §10 grün. Abnahme: Am echten P1S mit BMCU im Developer Mode startet ein Druck, der vorher 1–3× mit BMCU-Fehler abgebrochen wäre, ohne Eingriff. Kein doppelter Start. Ein laufender Druck wird nie gestört (Test: während eines laufenden Drucks einen BMCU-Fehler simulieren bzw. Code-Review der Guards).
Phase 3: HA-Komfort. MQTT-Discovery-Entitäten, Events, Benachrichtigungen, select für den Modus, DOCS.md (de/en), Übersetzungen. Abnahme: Parallel laufende ha-bambulab-Integration und BamBuddy (falls installiert) zeigen keine Verbindungsabbrüche oder Entitätskonflikte (Logs beider über 24 h prüfen).

12. Offen / mit dem User klären
Genaue Firmware-Version des P1S (Drucker: Einstellungen → Firmware). „11“ ist unklar. In meinen Quellen ist 01.10.00.00 (März 2026) die neueste P1S-Version.
Welches „neue Bambu-Lab-Add-on“ ist gemeint? Vermutlich BamBuddy (HA-App). Falls installiert: dessen virtuellen Drucker/Proxy berücksichtigen (Slicer → BamBuddy → Drucker). Die Befehle kommen trotzdem am Drucker-Broker an.
Developer Mode: Ist der User bereit, für den retry-Modus auf Bambu Handy/Cloud zu verzichten? Wenn nein, bleibt nur observe/notify.
Druckweg: Druckt der User aus Bambu Studio per Cloud oder per LAN? Mitlesen und Resend funktionieren nur sicher bei LAN.
Lizenz: Vorschlag MIT (keine Code-Übernahme aus AGPL-Projekten). Alternativ AGPL-3.0, falls später Code von BamBuddy/OrcaStudio übernommen werden soll.
GitHub-Owner/Repo-Name für url/image: <owner>/bambulab-bmcu-watcher.
Netz: HA muss den Drucker auf TCP 8883 erreichen (gleiches VLAN/Firewall).
Ob der P1S-Broker die zusätzliche (dritte/vierte) Verbindung neben ha-bambulab, BamBuddy und Slicer verkraftet. In Phase 1 beobachten.

13. Referenzen zum Nachlesen
Code (gelesen, Stand Ende Nov. 2026):
jarczakpawel/OrcaStudio (Commit bef044f, 2026-09-27), AGPL-3.0: src/slic3r/GUI/DeviceManager.cpp: is_auto_ignored_print_error / should_filter_hms_item / auto_ignore_print_error_if_needed (ca. Z. 60–230), Befehle command_request_push_all (Z. 1513), command_clean_print_error (Z. 1562), command_clean_print_error_uiop (Z. 1574), command_hms_ignore (Z. 1748). src/slic3r/GUI/SelectMachine.cpp: Retry-Ablauf und Zeitkonstanten (ca. Z. 3174–3290, 3660–3700)
maziggy/bambuddy (Commit vom 2026-11-29), AGPL-3.0: backend/app/services/bambu_mqtt.py: aktive Zustände/Busy-Warnung (Z. ~65), HMS_MQTT_VERIFY_FAILED (Z. ~1030), Request-Topic-Subscribe (Z. ~2189), SUBACK-Auswertung (Z. ~2255), Disconnect-nach-Subscribe-Erkennung (Z. ~2325), Request-Topic-Interception (Z. ~2410), TLS-Setup (Z. ~6600), project_file-Payload (Z. ~6882)
greghesp/ha-bambulab (Commit vom 2026-11-28): custom_components/bambu_lab/pybambu/bambu_client.py (Client-ID Z. 584, Subscribe Z. 819), pybambu/commands.py (PUSH_ALL Z. 30), services.yaml (print_project_file)
home-assistant/apps-example (Stand 2026-11-23): Dockerfile, config.yaml, s6-Dienst, Workflows
Doku/Artikel:
HA-App-Konfiguration: https://developers.home-assistant.io/docs/apps/configuration
HA-App-Repository: https://developers.home-assistant.io/docs/apps/repository
Builder-Migration (2026-04-02): https://developers.home-assistant.io/blog/2026/04/02/builder-migration
BMCU-Kompatibilitätstabelle: https://github.com/jarczakpawel/BMCU-C-PJARCZAK
BMCU vs. Firmware-Sperren: https://github.com/jarczakpawel/BMCU-C-PJARCZAK/blob/main/bmcu-vs-firmware-locks.md
BMCU-Issue zu Firmware 1.08 (Retry-Berichte): https://github.com/jarczakpawel/BMCU-C-PJARCZAK/issues/71
MQTT-Protokoll: https://github.com/Doridian/OpenBambuAPI und https://synman.github.io/bambu-printer-manager/mqtt-protocol-reference
BamBuddy als HA-App: https://community.home-assistant.io/t/bambuddy-self-hosted-bambu-lab-printer-management-as-a-home-assistant-app/1026198
