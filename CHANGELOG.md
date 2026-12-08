# Änderungen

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
