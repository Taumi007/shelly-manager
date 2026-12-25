"""Sensoren »Eigenverbrauch« (W) und »Eigenverbrauch Energie« (kWh) an jedem Shelly-Gerät."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later

from .const import SHELLY, SIGNAL_EVENT
from .selfuse import attributes, device_flags, power, profile

_LOGGER = logging.getLogger(__name__)
SUFFIX_POWER = "self_consumption"
SUFFIX_ENERGY = "self_consumption_energy"
CONF_KEY = "self_consumption"  # im Store: Eigenverbrauch für alle Shellys anlegen (Standard: an)


def enabled(manager) -> bool:
    return manager.data.get(CONF_KEY, True) is not False


class Tracker:
    """Gemeinsamer Zustand pro Gerät: Profil, aktuelle Leistung, aufsummierte Energie."""

    def __init__(self, hass: HomeAssistant, manager, mac: str, model_id: str) -> None:
        self.hass, self.m, self.mac, self.model_id = hass, manager, mac, model_id
        self.prof: dict | None = None
        self.flags: set[str] = set()
        self.status: dict | None = None
        self.watt: float | None = None
        self.available = True
        self.energy_kwh = 0.0
        self._at: float | None = None
        self._coord = None
        self._unsub_coord: Callable[[], None] | None = None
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
        old = self.watt
        self.watt = power(self.prof, self.status) if self.prof else None
        if old != self.watt or not live:
            for fn in self.listeners:
                fn()

    def stop(self) -> None:
        if self._unsub_coord:
            self._unsub_coord()
            self._unsub_coord = None


async def async_setup(hass: HomeAssistant, entry, async_add_entities) -> None:
    manager = entry.runtime_data
    ent_reg = er.async_get(hass)
    _cleanup_stray(hass, entry)
    if not enabled(manager):
        for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if (ent.unique_id or "").endswith((f"-{SUFFIX_POWER}", f"-{SUFFIX_ENERGY}")):
                ent_reg.async_remove(ent.entity_id)
        return
    trackers: dict[str, Tracker] = {}

    @callback
    def add_new() -> None:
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
            tr = trackers[mac] = Tracker(hass, manager, mac, model_id)
            tr.update()
            new += [SelfPower(tr, root), SelfEnergy(tr, root)]
        if new:
            async_add_entities(new)

    @callback
    def on_event(event: dict) -> None:
        kind = event.get("kind")
        if kind == "sampled":
            for tr in trackers.values():
                tr.update()
                for fn in list(tr.listeners):
                    fn()
        elif kind == "changed" and pending[0] is None:
            # Neue Geräte gebündelt übernehmen (»changed« kommt bei Registry-Änderungen oft in Serien)
            pending[0] = async_call_later(hass, 30, lambda _now: (pending.__setitem__(0, None), add_new()))

    pending: list = [None]

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_EVENT, on_event))
    entry.async_on_unload(lambda: [tr.stop() for tr in trackers.values()])
    entry.async_on_unload(lambda: pending[0] and pending[0]())
    add_new()


def _owned(dev, entry_id: str) -> bool:
    """Gerät gehört nur diesem Eintrag (ab HA 2026.12 hat ein Gerät genau einen Eintrag)."""
    if hasattr(dev, "config_entry_id"):
        return dev.config_entry_id == entry_id
    return dev.config_entries == {entry_id}


def _cleanup_stray(hass: HomeAssistant, entry) -> None:
    """Frühere Version: eigene Geräte (nur dieser Eintrag, Kennung »shelly«) statt Verknüpfung – wegräumen.

    Die Sensoren werden danach am richtigen Shelly-Gerät neu angelegt (mit dessen Namen in der Entity-ID).
    """
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    stray: set[str] = set()
    renamed = 0
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not (ent.unique_id or "").endswith((f"-{SUFFIX_POWER}", f"-{SUFFIX_ENERGY}")) or not ent.device_id:
            continue
        dev = dev_reg.async_get(ent.device_id)
        if dev and _owned(dev, entry.entry_id) and any(i[0] == SHELLY for i in dev.identifiers):
            ent_reg.async_remove(ent.entity_id)
            stray.add(dev.id)
        elif dev and ent.entity_id.startswith("sensor.shelly_manager_eigenverbrauch") and hasattr(ent_reg, "async_regenerate_entity_id"):
            # HA vergibt beim Neuanlegen die alte ID wieder: an den Gerätenamen anpassen
            new_id = ent_reg.async_regenerate_entity_id(ent)
            if new_id != ent.entity_id:
                ent_reg.async_update_entity(ent.entity_id, new_entity_id=new_id)
                renamed += 1
    for dev_id in stray:
        dev_reg.async_remove_device(dev_id)
    if stray or renamed:
        _LOGGER.info("Eigenverbrauch: %d falsch zugeordnete Geräte entfernt, %d Entity-IDs angepasst", len(stray), renamed)


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, tracker: Tracker, device: dr.DeviceEntry, suffix: str) -> None:
        self.tr = tracker
        # An das vorhandene Shelly-Gerät hängen (wie die Helfer von HA), ohne eigenes Gerät anzulegen
        self.device_entry = device
        self._attr_unique_id = f"{tracker.mac}-{suffix}"
        self._attr_translation_key = suffix

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.tr.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.tr.listeners.remove(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.tr.prof is not None


class SelfPower(_Base):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:flash-triangle-outline"

    def __init__(self, tracker: Tracker, device: dr.DeviceEntry) -> None:
        super().__init__(tracker, device, SUFFIX_POWER)

    @property
    def native_value(self) -> float | None:
        return self.tr.watt

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.tr.prof:
            return {}
        return {**attributes(self.tr.prof, self.tr.flags, self.tr.status), "device_online": self.tr.available}


class SelfEnergy(_Base, RestoreSensor):
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, tracker: Tracker, device: dr.DeviceEntry) -> None:
        super().__init__(tracker, device, SUFFIX_ENERGY)
        self._written: float | None = None

    async def async_added_to_hass(self) -> None:
        last = await self.async_get_last_sensor_data()
        try:
            self.tr.energy_kwh += float(last.native_value) if last is not None and last.native_value is not None else 0.0
        except (TypeError, ValueError):
            pass
        await super().async_added_to_hass()

    @callback
    def async_write_ha_state(self) -> None:
        # Nur bei spürbarer Änderung oder im 5-Minuten-Takt schreiben (Leistung ändert sich oft)
        now = time.monotonic()
        if self._written is not None and now - self._written < 240:
            return
        self._written = now
        super().async_write_ha_state()

    @property
    def native_value(self) -> float:
        return round(self.tr.energy_kwh, 5)
