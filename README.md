# Shelly Manager für Home Assistant

Custom Integration mit eigenem Panel (»Shellys«) zum lokalen Verwalten vieler Shelly-Geräte (Gen2+) in Home Assistant.

## Funktionen

- **Katalog** aller Shellys aus der Shelly-Integration, mDNS, IP-Scan, UniFi-Clientliste und Bluetooth-Funden – große Tabelle mit Spalten-Presets, Filtern, Suche und Symbolspalten (Sonstige / Firmware / WLAN)
- **Namen** zwischen Shelly und HA abgleichen (Shelly: Bereich + Name, HA: Name ohne Bereich + Bereich), Namensregeln, Problemstufen
- **Einstellungen im Batch** mit Vorschau, Rückgängig und gestaffeltem Neustart; Vorgaben für WLAN/MQTT/WebSocket (Werte optional aus `secrets.yaml`)
- **Firmware-Updates** gestaffelt, mit Schutz der Schaltzustände
- **Monitoring**: Signalstärke, Neustarts, Abstürze, Ausfälle
- **Bluetooth-Einrichtung** neuer Geräte (optional automatisch), Einrichtungs-Assistent, Sicherung und Wiederherstellung
- **Zurücksetzen und entfernen**: Werksreset, HA-Eintrag, UniFi-Client und IP-Reservierung, optional Verlauf/Statistiken
- **UniFi**: Client-Aliasse, feste IPs aus einem frei wählbaren Bereich, Aufräumen alter Reservierungen, Funkdiagnose
- **Fallback-Modus** für Taster (i4 & Co.): schaltet Hue, andere Shellys oder den eigenen Ausgang direkt, wenn Home Assistant nicht erreichbar ist (WebSocket- und Herzschlag-Überwachung, Szenen per Klick-Geste); auch **Hue-Dimmschalter und -Bewegungsmelder** steuern Shellys weiter – der Shelly fragt sie nur bei ausgefallenem HA bei der Bridge ab
- **Sicherungen** (Tab »Sicherungen«): mehrere Stände je Gerät mit Gerätekonfiguration, Scripts, Webhooks, Zeitplänen, KVS und dem HA-Stand (Entity-IDs, Namen, Bereiche, Labels); ansehen, herunterladen, importieren
- **Gerät ersetzen**: ein neues Gerät (auch anderes Modell, z. B. Plus Plug S → Plug M Gen3) übernimmt Namen, Einstellungen, Scripts, Entity-IDs samt Verlauf und Statistiken, Verweise auf Geräte-IDs, UniFi-Name und feste IP; das alte wird erst danach entfernt und zurückgesetzt
- **Virtuelle Geräte** (Tab »Virtuell«): mehrere Shellys zu einer Funktion verbinden, die als Script lokal auf einem Shelly läuft – auch ohne Home Assistant. Assistent mit Prüfung (Erreichbarkeit, Gerätepasswort, fremde Scripts, feste IP über UniFi), Webhook-Einrichtung am Sensor und HA-Entitäten. Typen:
  - *Master/Slave-Steckdosen*: Leistung am Master schaltet weitere Ausgänge mit (Schwellen, Verzögerungen)
  - *Lichtgruppe*: Leitkanal schaltet Mitglieder mit – ein/aus, nur aus oder nur ein, wahlweise nur vom Wandschalter
  - *Thermostat* / *Hygrostat*: Sensor (H&T per Webhook oder MQTT, Add-on lokal, jeder HA-Sensor über HA) regelt einen Ausgang mit Hysterese, Mindestlaufzeit und Sicherheitsabschaltung; in HA als `climate` bzw. `humidifier`
  - Erweiterbar: neuer Typ = Klasse in `vtypes.py` + Script in `vscripts/`
- **Thread und Matter**: Assistent für Shelly Gen4 mit Thread-Firmware – auf Thread umstellen, IPv6 in der Shelly-Integration eintragen, Matter-Code auslesen und über den Matter-Server koppeln, zurück auf WLAN, Thread-Firmware installieren oder zurück zu Matter (WLAN) bzw. Zigbee wechseln; alles per RPC ohne Webinterface
- **Eigenverbrauch**: je Shelly ein Sensor »Eigenverbrauch« (W) am bestehenden Gerät – Werte aus den Powercalc-Profilen, passend zu Eco-Modus, Bluetooth, LED, LAN und Display und abhängig vom Relais; Modelle ohne Profil mit der Obergrenze laut Hersteller (als Schätzwert markiert). Momentaufnahme ohne Statistik (schont die Datenbank), Entity-ID immer `sensor.<bereich>_<gerät>_eigenverbrauch`. Dazu ein gemeinsamer Energiezähler »Eigenverbrauch Shellys Energie« (kWh) für das Energie-Dashboard. Die gemessene Leistung der Kanäle bleibt unverändert. Global abschaltbar (Tab »Vorgaben«), einzeln über die Entity. Kennung: unique_id `<MAC>-self_consumption`, translation_key `self_consumption`
- **Verweise umschreiben** nach geänderten Entity-IDs (YAML, Dashboards, Energie, Helfer) – ohne KI, mit Vorschau, Sicherung und Rückgängig; Suche nach verwaisten Verweisen

## Installation

1. Dieses Repository nach `config/custom_components/shelly_manager/` kopieren (oder per HACS als benutzerdefiniertes Repository hinzufügen).
2. Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → Integration hinzufügen → »Shelly Manager«.

Voraussetzung: die offizielle Shelly-Integration. Optional: UniFi-Network-Integration, Philips Hue.

## Tests

```bash
python3 tests/test_model.py
python3 tests/test_vtypes.py   # inkl. Simulation der Shelly-Scripts (Node.js, falls installiert)
```

## Version und Release

Version in `manifest.json` anheben und einen Abschnitt `## <Version> – Titel` in `CHANGELOG.md` ergänzen. Nach dem Push auf `main` legt der Workflow `.github/workflows/release.yml` Tag und Release automatisch an.

## Lizenz

MIT – siehe [LICENSE](LICENSE).

Die Werte für den Eigenverbrauch (`selfuse_profiles.py`) stammen aus der Profilbibliothek von [Powercalc](https://github.com/bramstroker/homeassistant-powercalc) (MIT License, Copyright (c) 2021 Bram Gerritsen).
