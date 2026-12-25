"""Sensor »Eigenverbrauch« (W) an jedem Shelly-Gerät und ein gemeinsamer Energiezähler für alle Shellys.

Datenbank schonen: Die Sensoren pro Gerät sind nur eine Momentaufnahme (für PowerTree) – ohne state_class,
also ohne Langzeitstatistik, ohne aufgezeichnete Attribute, und sie schreiben nur, wenn sich der Wert ändert
(Relais schaltet, Einstellung geändert). Für das Energie-Dashboard gibt es einen einzigen Zähler für alle.

Entity-IDs folgen immer dem Gerät: sensor.<bereich>_<gerät>_eigenverbrauch (auch nach Umbenennen).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.util import slugify

from .const import DOMAIN, SHELLY, SIGNAL_EVENT
from .selfuse import attributes, device_flags, object_id, power, profile

_LOGGER = logging.getLogger(__name__)
SUFFIX_POWER = "self_consumption"
SUFFIX_ENERGY = "self_consumption_energy"  # frühere Energie-Sensoren pro Gerät (werden entfernt)
SUFFIX_TOTAL = "self_consumption_total_energy"
CONF_KEY = "self_consumption"  # im Store: Eigenverbrauch für alle Shellys anlegen (Standard: an)


def enabled(manager) -> bool:
    return manager.data.get(CONF_KEY, True) is not False


class Tracker:
    """Zustand pro Gerät: Profil, aktuelle Leistung, aufsummierte Energie (für den Gesamtzähler)."""

    def __init__(self, hass: HomeAssistant, manager, mac: str, model_id: str, device_id: str) -> None:
        self.hass, self.m, self.mac, self.model_id, self.device_id = hass, manager, mac, model_id, device_id
        self.prof: dict | None = None
        self.flags: set[str] = set()
        self.status: dict | None = None
        self.watt: float | None = None
        self.available = True
        self.energy_kwh = 0.0
        self._at: float | None = None
        self._coord = None
        self._unsub_coord: Callable[[], None] | None = None
        self._shown: tuple | None = None
        self.listeners: list[Callable[[], None]] = []

    def _entry(self):
        for entry in self.hass.config_entries.async_entries(SHELLY):
            if (entry.unique_id or "").replace(":", "").upper() == self.mac:
                return entry
        return None

    def _source(self) -> tuple[dict | None, dict | None, bool, Any]:
        entry = self._entry()
        coord = None
        if entry is not None and entry.state is ConfigEntryState.LOADED:
            coord = getattr(getattr(entry, "runtime_data", None), "rpc", None)
        device = getattr(coord, "device", None)
        if device is not None:
            try:
                if getattr(device, "initialized", True):
                    return device.config, device.status, bool(getattr(coord, "last_update_success", True)), coord
            except Exception:  # noqa: BLE001 – aioshelly wirft bei nicht initialisierten Geräten
                pass
        cache = self.m.data.get("cache", {}).get(self.mac) or {}
        return cache.get("config"), None, False, coord

    def _watch(self, coord) -> None:
        if coord is self._coord:
            return
        if self._unsub_coord:
            self._unsub_coord()
            self._unsub_coord = None
        self._coord = coord
        if coord is not None and hasattr(coord, "async_add_listener"):
            self._unsub_coord = coord.async_add_listener(self.update)

    @callback
    def update(self) -> None:
        config, status, live, coord = self._source()
        self._watch(coord)
        now = time.monotonic()
        if self._at is not None and self.watt is not None and self.available:
            self.energy_kwh += self.watt * (now - self._at) / 3_600_000
        self._at = now
        if config is not None:
            self.flags = device_flags(config, status)
            self.prof = profile(self.model_id, self.flags) or self.prof
        self.status = status if status is not None else self.status
        self.available = live
        self.watt = power(self.prof, self.status) if self.prof else None
        # Nur schreiben, wenn sich etwas Sichtbares geändert hat (spart Datenbankeinträge)
        shown = (self.watt, (self.prof or {}).get("variant"), (self.prof or {}).get("match"))
        if shown != self._shown:
            self._shown = shown
            for fn in self.listeners:
                fn()

    def stop(self) -> None:
        if self._unsub_coord:
            self._unsub_coord()
            self._unsub_coord = None


async def async_setup(hass: HomeAssistant, entry, async_add_entities) -> None:
    manager = entry.runtime_data
    ent_reg = er.async_get(hass)
    _cleanup(hass, entry)
    if not enabled(manager):
        for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if (ent.unique_id or "").endswith((f"-{SUFFIX_POWER}", f"-{SUFFIX_ENERGY}", f"-{SUFFIX_TOTAL}")):
                ent_reg.async_remove(ent.entity_id)
        return
    trackers: dict[str, Tracker] = {}
    total = TotalEnergy(entry, trackers)
    async_add_entities([total])
    pending: dict[str, Any] = {"add": None, "ids": None}

    @callback
    def sync_ids(_now=None) -> None:
        """Entity-IDs an Bereich und Name des Shelly-Geräts anpassen."""
        pending["ids"] = None
        dev_reg, areas = dr.async_get(hass), ar.async_get(hass)
        for tr in trackers.values():
            eid = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{tr.mac}-{SUFFIX_POWER}")
            dev = dev_reg.async_get(tr.device_id)
            if not eid or dev is None:
                continue
            area = areas.async_get_area(dev.area_id) if dev.area_id else None
            oid = object_id(area.name if area else None, dev.name_by_user or dev.name, slugify)
            want = f"sensor.{oid}" if oid else None
            if not want or want == eid:
                continue
            if ent_reg.async_get(want) is not None or hass.states.get(want) is not None:
                _LOGGER.debug("Eigenverbrauch: %s ist schon vergeben, %s bleibt", want, eid)
                continue
            ent_reg.async_update_entity(eid, new_entity_id=want)

    @callback
    def schedule_ids(delay: float = 10) -> None:
        if pending["ids"] is None:
            pending["ids"] = async_call_later(hass, delay, sync_ids)

    @callback
    def add_new(_now=None) -> None:
        pending["add"] = None
        dev_reg = dr.async_get(hass)
        new = []
        for dev in manager.collect():
            mac, ha = dev["mac"], dev.get("ha")
            if mac in trackers or not ha or dev.get("gen") == 1 or dev.get("sleeping"):
                continue
            model_id = dev.get("model_id")
            if profile(model_id, set()) is None:
                continue
            root = dev_reg.async_get(ha["device_id"])
            if root is None:
                continue
            tr = trackers[mac] = Tracker(hass, manager, mac, model_id, root.id)
            tr.update()
            new.append(SelfPower(tr, root))
        if new:
            async_add_entities(new)
            schedule_ids(5)

    @callback
    def on_event(event: dict) -> None:
        kind = event.get("kind")
        if kind == "sampled":
            for tr in trackers.values():
                tr.update()
            if total.hass is not None:
                total.async_write_ha_state()
        elif kind == "changed" and pending["add"] is None:
            # Neue Geräte gebündelt übernehmen (»changed« kommt bei Registry-Änderungen oft in Serien)
            pending["add"] = async_call_later(hass, 30, add_new)

    @callback
    def on_registry(event: Event) -> None:
        data = event.data
        if event.event_type == dr.EVENT_DEVICE_REGISTRY_UPDATED:
            if data.get("action") != "update" or not ({"name", "name_by_user", "area_id"} & set(data.get("changes") or {})):
                return
            if data.get("device_id") not in {tr.device_id for tr in trackers.values()}:
                return
        schedule_ids()

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_EVENT, on_event))
    entry.async_on_unload(hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, on_registry))
    entry.async_on_unload(hass.bus.async_listen(ar.EVENT_AREA_REGISTRY_UPDATED, on_registry))
    entry.async_on_unload(lambda: [tr.stop() for tr in trackers.values()])
    entry.async_on_unload(lambda: [h() for h in pending.values() if h])
    add_new()


def _owned(dev, entry_id: str) -> bool:
    """Gerät gehört nur diesem Eintrag (ab HA 2026.12 hat ein Gerät genau einen Eintrag)."""
    if hasattr(dev, "config_entry_id"):
        return dev.config_entry_id == entry_id
    return dev.config_entries == {entry_id}


def _cleanup(hass: HomeAssistant, entry) -> None:
    """Reste früherer Versionen wegräumen: Energie-Sensoren pro Gerät und versehentlich angelegte Geräte."""
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    stray: set[str] = set()
    removed = 0
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        uid = ent.unique_id or ""
        if not uid.endswith((f"-{SUFFIX_POWER}", f"-{SUFFIX_ENERGY}")):
            continue
        dev = dev_reg.async_get(ent.device_id) if ent.device_id else None
        wrong = bool(dev and _owned(dev, entry.entry_id) and any(i[0] == SHELLY for i in dev.identifiers))
        if uid.endswith(f"-{SUFFIX_ENERGY}") or wrong:
            ent_reg.async_remove(ent.entity_id)
            removed += 1
            if wrong:
                stray.add(dev.id)
    for dev_id in stray:
        dev_reg.async_remove_device(dev_id)
    if removed or stray:
        _LOGGER.info("Eigenverbrauch: %d alte Entities und %d falsch angelegte Geräte entfernt", removed, len(stray))


class SelfPower(SensorEntity):
    """Momentaufnahme: keine Statistik, Attribute nicht in der Datenbank."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = SUFFIX_POWER
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:flash-triangle-outline"
    _unrecorded_attributes = frozenset({
        "source", "estimate", "model", "match", "settings", "outputs_on", "standby_w", "variant",
        "on_w", "per_channel_w", "note", "url", "device_online",
    })

    def __init__(self, tracker: Tracker, device: dr.DeviceEntry) -> None:
        self.tr = tracker
        self._attr_unique_id = f"{tracker.mac}-{SUFFIX_POWER}"
        # An das vorhandene Shelly-Gerät hängen (wie die Helfer von HA), ohne eigenes Gerät anzulegen
        self.device_entry = device

    async def async_added_to_hass(self) -> None:
        self.tr.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.tr.listeners.remove(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.tr.prof is not None

    @property
    def native_value(self) -> float | None:
        return self.tr.watt

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.tr.prof:
            return {}
        return {**attributes(self.tr.prof, self.tr.flags, self.tr.status), "device_online": self.tr.available}


class TotalEnergy(RestoreSensor):
    """Ein Energiezähler für alle Shellys zusammen (für das Energie-Dashboard)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = SUFFIX_TOTAL
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _unrecorded_attributes = frozenset({"power_w", "devices"})

    def __init__(self, entry, trackers: dict[str, Tracker]) -> None:
        self._trackers = trackers
        self._base = 0.0
        self._attr_unique_id = f"{entry.entry_id}-{SUFFIX_TOTAL}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name="Shelly Manager",
                                            manufacturer="Shelly Manager", entry_type=DeviceEntryType.SERVICE)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        try:
            self._base = float(last.native_value) if last is not None and last.native_value is not None else 0.0
        except (TypeError, ValueError):
            self._base = 0.0

    @property
    def native_value(self) -> float:
        return round(self._base + sum(tr.energy_kwh for tr in self._trackers.values()), 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"power_w": round(sum(tr.watt or 0 for tr in self._trackers.values()), 1),
                "devices": len(self._trackers)}
