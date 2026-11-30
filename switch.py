"""Schalter »Automatik« für jedes virtuelle Gerät (Script regelt / regelt nicht)."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity

from .ventity import VEntity, setup_platform


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    setup_platform(entry, "switch", lambda v, vd: [AutomaticSwitch(v, vd)], async_add_entities)


class AutomaticSwitch(VEntity, SwitchEntity):
    suffix = "automatic"
    _attr_name = "Automatik"
    _attr_icon = "mdi:auto-mode"

    @property
    def is_on(self) -> bool:
        return bool(self.state_.get("en", True))

    @property
    def extra_state_attributes(self) -> dict:
        vd = self.vd
        return {"typ": vd.get("type"), "geraete": sorted((vd.get("deploy") or {}).keys()),
                "fehler": next((d.get("error") for d in (vd.get("deploy") or {}).values() if d.get("error")), None)}

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(en=True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(en=False)
