"""Virtueller Hygrostat: Regelung läuft im Shelly-Script, HA zeigt und stellt Sollwert und Modus."""

from __future__ import annotations

from homeassistant.components.humidifier import (HumidifierAction, HumidifierDeviceClass, HumidifierEntity,
                                                 HumidifierEntityFeature)

from . import vtypes
from .ventity import VEntity, setup_platform


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    setup_platform(entry, "humidifier", lambda v, vd: [VirtualHygrostat(v, vd)], async_add_entities)


class VirtualHygrostat(VEntity, HumidifierEntity):
    suffix = "humidifier"
    _attr_name = None
    _attr_supported_features = HumidifierEntityFeature.MODES

    def watched_entities(self) -> list[str]:
        return [e for e in [self.v.current_entity(self.vd), *self.v.actor_entities(self.vd),
                            *self.v.actor_entities(self.vd, "actors_wet")] if e]

    @property
    def _type(self) -> vtypes.Hygrostat:
        return vtypes.TYPES["hygrostat"]

    @property
    def _opts(self) -> dict:
        return self._type.opts(self.vd)

    @property
    def _modes(self) -> dict[str, str]:
        """Betriebsarten ohne »Aus« (Ein/Aus ist in HA ein eigener Schalter)."""
        return {k: v for k, v in self._type.modes_for(self.vd).items() if k != "off"}

    @property
    def _mode(self) -> str:
        md = self.state_.get("md")
        if md in self._modes:
            return md
        last = self.state_.get("last_md")
        return last if last in self._modes else next(iter(self._modes), "dry")

    @property
    def available_modes(self) -> list[str]:
        return list(self._modes.values())

    @property
    def device_class(self) -> HumidifierDeviceClass:
        return HumidifierDeviceClass.HUMIDIFIER if self._opts["function"] == "wet" else HumidifierDeviceClass.DEHUMIDIFIER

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
    def mode(self) -> str | None:
        return self._modes.get(self._mode)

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
        dry, wet = self._actors_on("actors"), self._actors_on("actors_wet")
        if dry:
            return HumidifierAction.DRYING
        if wet:
            return HumidifierAction.HUMIDIFYING
        if dry is None and wet is None:
            return None
        return HumidifierAction.IDLE

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(md=self._mode)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(md="off")

    async def async_set_humidity(self, humidity: int) -> None:
        await self._set(sp=humidity)

    async def async_set_mode(self, mode: str) -> None:
        by_label = {v: k for k, v in self._modes.items()}
        await self._set(md=by_label.get(mode, mode))
