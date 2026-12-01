"""Virtueller Thermostat: Regelung läuft im Shelly-Script, HA zeigt und stellt Sollwert und Modus."""

from __future__ import annotations

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature

from . import vtypes
from .ventity import VEntity, setup_platform

MODE_TO_HA = {"heat": HVACMode.HEAT, "cool": HVACMode.COOL, "off": HVACMode.OFF}
# Neuere HA-Versionen erwarten native_*-Eigenschaften, ältere die bisherigen Namen
NATIVE = hasattr(ClimateEntity, "native_current_temperature")
HA_TO_MODE = {v: k for k, v in MODE_TO_HA.items()}


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    setup_platform(entry, "climate", lambda v, vd: [VirtualThermostat(v, vd)], async_add_entities)


class VirtualThermostat(VEntity, ClimateEntity):
    suffix = "climate"
    _attr_name = None
    _attr_target_temperature_step = 0.1
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.COOL, HVACMode.OFF]
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON
                                | ClimateEntityFeature.TURN_OFF)
    _enable_turn_on_off_backwards_compatibility = False

    def watched_entities(self) -> list[str]:
        return [e for e in [self.v.current_entity(self.vd), *self.v.actor_entities(self.vd)] if e]

    @property
    def _opts(self) -> dict:
        return vtypes.TYPES["thermostat"].opts(self.vd)

    @property
    def min_temp(self) -> float:
        return float(self._opts["min"])

    @property
    def max_temp(self) -> float:
        return float(self._opts["max"])

    def _current(self) -> float | None:
        return self._float(self.v.current_entity(self.vd))

    def _target(self) -> float | None:
        return self.state_.get("sp")

    if NATIVE:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        native_current_temperature = property(_current)
        native_target_temperature = property(_target)
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS
        current_temperature = property(_current)
        target_temperature = property(_target)

    @property
    def hvac_mode(self) -> HVACMode:
        return MODE_TO_HA.get(self.state_.get("md"), HVACMode.OFF)

    @property
    def hvac_action(self) -> HVACAction | None:
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        on = self._actors_on()
        if on is None:
            return None
        if not on:
            return HVACAction.IDLE
        return HVACAction.HEATING if self.hvac_mode == HVACMode.HEAT else HVACAction.COOLING

    @property
    def extra_state_attributes(self) -> dict:
        return {"automatik": self.state_.get("en", True)}

    async def async_set_temperature(self, **kwargs) -> None:
        changes = {}
        if (t := kwargs.get(ATTR_TEMPERATURE)) is not None:
            changes["sp"] = t
        if (mode := kwargs.get("hvac_mode")) is not None:
            changes["md"] = HA_TO_MODE[mode]
        if changes:
            await self._set(**changes)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self._set(md=HA_TO_MODE[hvac_mode])

    async def async_turn_on(self) -> None:
        await self._set(md=self.state_.get("last_md") or "heat")

    async def async_turn_off(self) -> None:
        await self._set(md="off")
