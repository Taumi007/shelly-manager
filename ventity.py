"""Gemeinsame Basis der Entitäten virtueller Geräte (ein HA-Gerät pro virtuellem Gerät)."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.event import async_track_state_change_event

from . import vtypes
from .const import DOMAIN
from .virtual import Virtual, VirtualError, signal


class VEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    suffix = ""

    def __init__(self, virtual: Virtual, vd: dict) -> None:
        self.v = virtual
        self.vid = vd["id"]
        self._attr_unique_id = f"vd_{vd['id']}_{self.suffix}"
        t = vtypes.TYPES[vd["type"]]
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"vd_{vd['id']}")}, name=vd["name"],
                                            manufacturer="Shelly Manager", model=f"Virtuell: {t.label}")

    @property
    def vd(self) -> dict:
        return self.v.cfg.get(self.vid) or {}

    @property
    def state_(self) -> dict:
        return self.vd.get("state") or {}

    @property
    def available(self) -> bool:
        return bool(self.vd.get("deployed"))

    def watched_entities(self) -> list[str]:
        return []

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, signal(self.vid), self._changed))
        ents = self.watched_entities()
        if ents:
            # Als Callback markiert, sonst führt HA die Funktion in einem Worker-Thread aus
            @callback
            def entity_changed(_event) -> None:
                self._changed()

            self.async_on_remove(async_track_state_change_event(self.hass, ents, entity_changed))
        # Bereich beim ersten Anlegen übernehmen
        self.v._sync_area(self.vd)

    @callback
    def _changed(self) -> None:
        if self.vid in self.v.cfg:
            self.async_write_ha_state()

    async def _set(self, **changes) -> None:
        try:
            await self.v.set_state(self.vid, changes)
        except (VirtualError, vtypes.PlanError) as err:
            raise HomeAssistantError(str(err)) from err

    def _float(self, entity_id: str | None) -> float | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        try:
            return float(st.state) if st else None
        except ValueError:
            return None

    def _actors_on(self, role: str = "actors") -> bool | None:
        states = [self.hass.states.get(e) for e in self.v.actor_entities(self.vd, role)]
        states = [s for s in states if s is not None and s.state in ("on", "off")]
        if not states:
            return None
        return any(s.state == "on" for s in states)


def setup_platform(entry, platform: str, factory, async_add_entities) -> None:
    virtual = entry.runtime_data.virtual

    @callback
    def add(vd: dict) -> None:
        async_add_entities(factory(virtual, vd))

    virtual.register_platform(platform, add)
