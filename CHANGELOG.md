# Änderungen

## Unveröffentlicht

- Thread-Assistent: »IPv6 übernehmen« legt das Gerät in der Shelly-Integration neu an, wenn es dort nicht mehr eingetragen ist (z. B. beim Einbinden über Matter entfernt)

## 0.4.0b3 – Beta: Thread-Assistent findet umgestellte Geräte, Prüfung und Tests

- Thread-Assistent: ist das Gerät unter der bisherigen Adresse nicht erreichbar (z. B. im Webinterface auf Thread umgestellt), sucht er es im Thread-Netz – über den mDNS-Fund und die Adressen der Shelly-Knoten im Matter-Server – und bietet an, die IPv6-Adresse zu übernehmen. Wird nichts gefunden, lässt sich die Adresse von Hand eintragen, statt dass der Assistent nur »nicht erreichbar« meldet
- Thread-Assistent: nach der Thread-Firmware weist er darauf hin, dass das Gerät noch im WLAN ist und »Auf Thread umstellen« der nächste Schritt ist
- Thread-Assistent: Suche nach dem Matter-Gerät liest die Geräte aus der Registry richtig aus
- Sicherheit: die WebSocket-Befehle `thread/state` und `thread/hue_shellys` verlangen jetzt wie alle anderen Admin-Rechte
- Fallback: Gen1-Shellys erscheinen im Belegungs-Dialog als Ziel (ihre Kanäle werden jetzt erkannt)
- Thread-Assistent: Zigbee2MQTT-Gerät ohne das veraltete `async_get_device(identifiers=…)` suchen
- Tests: laufen mit `python -m pytest tests` in einem Rutsch und bei jedem Push auf GitHub; neu: Admin-Prüfung aller Befehle, Melder-Übergabe (auch erneute Bewegung), Gen1-Kennungen, Zigbee2MQTT-Suche

## 0.4.0b2 – Beta: Fallback für Dimmer, Gen1 und Melder-Übergabe

- Fallback: Shelly-Dimmer (Light) als Ziel – Ein/Aus/Umschalten über Light.Set/Toggle; Gen1-Shellys als Ziel über ihre HTTP-Schnittstelle (`/relay/0`, `/light/0`)
- Fallback: Übergabe der Bewegungsmelder an HA – hat ein Hue-Melder während des Ausfalls Licht eingeschaltet, übernimmt der Manager nach der Rückkehr von HA den Aus-Timer: meldet der Melder noch Bewegung, sind die normalen Automationen zuständig; sonst schaltet er nach der Restzeit aus, außer vorher kommt wieder Bewegung. Ohne Übernahme (3 min) läuft das Licht wie bisher am Shelly aus

## 0.4.0b1 – Beta: Thread, Zigbee, Eigenverbrauch

Vorabversion zum Testen – in HACS sichtbar, wenn beim Shelly Manager »Beta-Versionen anzeigen« eingeschaltet ist.

- Neu-Banner: Abschnitte einklappbar, lange Listen scrollen in sich – die Gerätetabelle bleibt erreichbar. In HA auf »Ignorieren« gesetzte Shellys erscheinen nicht mehr als »noch nicht eingerichtet«
- **Thread und Matter (Assistent)**: für Shelly Gen4 mit Thread-Firmware (ab 2.3.0-beta2). Zeigt Thread-Netz, Rolle, IPv6-Adressen und Matter-Status; stellt per RPC auf Thread um (Thread-Netz aus HA, WLAN-Einstellungen werden gesichert), sucht das Gerät danach über den Border Router, trägt die IPv6-Adresse in der Shelly-Integration ein, liest den Matter-Code aus und koppelt das Gerät über den Matter-Server. Das passende Matter-Gerät in HA wird über die IPv6-Adresse erkannt. »Zurück auf WLAN« schaltet Thread wieder ab. Alles ohne Webinterface, das über Thread sehr langsam lädt
- **IPv6**: Geräte unter IPv6-Adressen (Thread) werden abgefragt, über mDNS gefunden und mit längeren Zeitlimits angesprochen. Über Thread lädt der Manager Einstellungen und Status seitenweise (Shelly.GetComponents), fragt höchstens ein Thread-Gerät gleichzeitig ab und wiederholt lesende Abfragen einmal
- **Firmware-Varianten**: der Thread-Assistent installiert die Thread-Firmware selbst und führt zurück zur WLAN-Firmware mit Matter oder auf Zigbee – mit Matter-Abmeldung, WLAN-Wechsel vor dem Download, neuer Adresse in der Shelly-Integration, Matter-Neukopplung bzw. Zigbee-Anmeldung. Das Zigbee-Netz ist wählbar (Zigbee2MQTT, ZHA oder Hue Bridge – die Bridge nimmt Shellys bisher nicht an); der Assistent prüft, ob das Gerät beigetreten ist. Steht es auf der Sperrliste von Zigbee2MQTT, bietet der Dialog an, es davon zu nehmen. Vor einem Wechsel weg von Zigbee wird das Gerät aus Zigbee2MQTT abgemeldet (ohne Sperre). Startet das Gerät nach dem Firmware-Befehl nicht neu, wiederholt der Assistent ihn einmal und meldet sonst, ob der Download oder der Neustart scheiterte. Matter-Geräte im WLAN werden über IPv4 bzw. die MAC des Knotens zugeordnet
- **Eigenverbrauch**: neuer Sensor »Eigenverbrauch« (W) an jedem Shelly – ein Wert pro Gerät, auch bei Mehrkanalgeräten. Werte aus den Powercalc-Profilen; der Manager wählt das Profil passend zu den Geräteeinstellungen (Eco, Bluetooth, Access Point, LED, LAN, Display, Add-on) und zum Relaiszustand. Modelle ohne Profil bekommen die Obergrenze laut Hersteller, markiert als Schätzwert. Die Sensoren sind Momentaufnahmen ohne Statistik und schreiben nur bei Änderungen; die Entity-ID folgt immer dem Gerät (`sensor.<bereich>_<gerät>_eigenverbrauch`). Ein gemeinsamer Energiezähler »Eigenverbrauch Shellys Energie« (kWh) für alle. Schalter »Für alle Shellys anlegen« im Tab »Vorgaben«; einzelne Geräte über die Entity deaktivieren
- **Fallback-Modus: Hue-Sensoren** – neue Belegungsarten »Hue-Dimmschalter« (Taste 1 ein/Szenen, 2/3 heller/dunkler, 4 aus) und »Hue-Bewegungsmelder« (ein bei Bewegung, aus nach einstellbarer Wartezeit, wahlweise nur bei Dunkelheit). Ist HA nicht erreichbar, fragt der Shelly die Sensoren reihum bei der Bridge ab und schaltet seinen Ausgang, andere Shellys oder Hue. Damit gehen jetzt auch Geräte ohne Eingänge (z. B. Steckdosen)
- Fallback: Hue-Adresse einstellbar (leer = aus der Hue-Integration), Verbindungstest direkt vom Shelly
- Fallback: Speichern der Belegungen hat »Dauerhaft aktiv« und die gemerkte WebSocket-Einstellung vergessen; der Stand am Gerät wird jetzt übernommen
- Fallback: Abgleich der Scripts (neue Ziel-Adressen) robuster – Fehler werden protokolliert, ein Ziel ohne IP blockiert nichts mehr
- Sicherungen: Script-Code wird vollständig ausgelesen (Umlaute an Teilstück-Grenzen)

## 0.3.0 – Sicherungen und Gerätewechsel

Neuer Tab **»Sicherungen«** und ein Assistent, mit dem ein neuer Shelly ein altes Gerät ersetzt – auch ein anderes Modell, z. B. Plus Plug S → Plug M Gen3.

- **Sicherungen**: mehrere Stände je Gerät (manuell, vor dem Zurücksetzen, vor dem Gerätewechsel, importiert) mit Gerätekonfiguration, Scripts samt Code, Webhooks, Zeitplänen, KVS und dem Stand in Home Assistant (Entity-IDs, Namen, Icons, Bereiche, Labels); ansehen, herunterladen, importieren, löschen
- **Gerät ersetzen** – im Gerätemenü, bei neuen Funden (auch Bluetooth) und im Einrichtungs-Assistenten; Vorschau, welche Einstellungen und Entity-IDs übernommen werden; jeder Schritt abwählbar:
  - neues Gerät koppeln und **stufenweise auf die neueste Firmware** bringen (bis zu 5 Updates, mit Prozent und Zeit in der Fortschrittsliste)
  - Namen, Bereiche und Einstellungen übernehmen – nur was das neue Modell kennt
  - Scripts, Webhooks, Zeitpläne und KVS übertragen
  - altes Gerät erst danach aus HA entfernen; neue Entitäten übernehmen die alten Entity-IDs samt Verlauf und Statistiken
  - Verweise auf Geräte-IDs umschreiben (z. B. Geräte-Trigger in Automationen), rückgängig unter »Verweise«
  - altes Gerät zurücksetzen, UniFi-Name und feste IP übernehmen, Fallback-Modus und virtuelle Geräte umstellen, Manager aufräumen
  - Abbrechen jederzeit möglich
- Frühere Sicherungen werden beim ersten Start übernommen

Nach dem Update ist ein Neustart von Home Assistant nötig.

## 0.2.0 – Virtuelle Geräte

Neuer Tab **»Virtuell«**: mehrere Shellys zu einer Funktion verbinden, die als Script lokal auf einem Shelly läuft – auch wenn Home Assistant nicht erreichbar ist.

- **Master/Slave-Steckdosen** – Leistung am Master schaltet weitere Ausgänge mit (Schwellen, Verzögerungen)
- **Lichtgruppe** – Leitkanal schaltet Mitglieder mit: ein und aus, nur aus oder nur ein; wahlweise nur vom Wandschalter
- **Thermostat** – Sensor (H&T per Webhook oder MQTT, Add-on lokal, jeder HA-Sensor über HA) regelt Heizen oder Kühlen mit Hysterese, Mindestlaufzeit und Sicherheitsabschaltung; in HA als `climate`
- **Hygrostat** – Betriebsart Entfeuchten, Befeuchten oder Beides (»Automatisch«: unter dem Sollwert befeuchten, darüber entfeuchten, nie beides zugleich); in HA als `humidifier`
- Assistent mit Prüfung von Erreichbarkeit, Gerätepasswort, fremden Scripts und fester IP (aktuelle Adresse in UniFi reservieren), Webhook-Einrichtung am Batteriesensor beim Aufwachen
- Schalter »Automatik« je virtuellem Gerät; Diagnose direkt aus dem Script
- Erweiterbar: neuer Typ = Klasse in `vtypes.py` + Script in `vscripts/`

Nach dem Update ist ein Neustart von Home Assistant nötig.

## 0.1.0

Erste Version: Katalog, Namensabgleich, Batch-Einstellungen, Firmware-Updates, Monitoring, Bluetooth-Einrichtung, Zurücksetzen, UniFi, Fallback-Modus, Verweise umschreiben.
