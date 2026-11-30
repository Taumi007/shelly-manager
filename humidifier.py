"""Virtueller Hygrostat: Regelung läuft im Shelly-Script, HA zeigt und stellt Sollwert und Modus."""

from __future__ import annotations

from homeassistant.components.humidifier import (HumidifierAction, HumidifierDeviceClass, HumidifierEntity,
                                                 HumidifierEntityFeature)

from . import vtypes
from .ventity import VEntity, setup_platform

MODES = {"dry": "Entfeuchten", "wet": "Befeuchten"}
BY_LABEL = {v: k for k, v in MODES.items()}


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    setup_platform(entry, "humidifier", lambda v, vd: [VirtualHygrostat(v, vd)], async_add_entities)


class VirtualHygrostat(VEntity, HumidifierEntity):
    suffix = "humidifier"
    _attr_name = None
    _attr_supported_features = HumidifierEntityFeature.MODES
    _attr_available_modes = list(MODES.values())

    def watched_entities(self) -> list[str]:
        return [e for e in [self.v.current_entity(self.vd), *self.v.actor_entities(self.vd)] if e]

    @property
    def _opts(self) -> dict:
        return vtypes.TYPES["hygrostat"].opts(self.vd)

    @property
    def _mode(self) -> str:
        md = self.state_.get("md")
        return md if md in MODES else (self.state_.get("last_md") or "dry")

    @property
    def device_class(self) -> HumidifierDeviceClass:
        return HumidifierDeviceClass.DEHUMIDIFIER if self._mode == "dry" else HumidifierDeviceClass.HUMIDIFIER

    @property
    def min_humidity(self) -> float:
        return float(self._opts["min"])

    @property
    def max_humidity(self) -> float:
        return float(self._opts["max"])

    @property
    def is_on(self) -> bool:
        return self.state_.get("md", "off") != "off"

    @property
    def mode(self) -> str:
        return MODES[self._mode]

    @property
    def target_humidity(self) -> float | None:
        return self.state_.get("sp")

    @property
    def current_humidity(self) -> float | None:
        return self._float(self.v.current_entity(self.vd))

    @property
    def action(self) -> HumidifierAction | None:
        if not self.is_on:
            return HumidifierAction.OFF
        on = self._actors_on()
        if on is None:
            return None
        if not on:
            return HumidifierAction.IDLE
        return HumidifierAction.DRYING if self._mode == "dry" else HumidifierAction.HUMIDIFYING

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(md=self._mode)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(md="off")

    async def async_set_humidity(self, humidity: int) -> None:
        await self._set(sp=humidity)

    async def async_set_mode(self, mode: str) -> None:
        await self._set(md=BY_LABEL.get(mode, mode))
