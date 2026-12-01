# Änderungen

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
