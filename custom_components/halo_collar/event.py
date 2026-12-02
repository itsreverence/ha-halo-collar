from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import callback

from .const import DOMAIN
from .controls import telemetry_stale_after
from .entity import HaloEntity
from .helpers import is_online

EVENT_FENCE_BREACH = "fence_breach"


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        HaloFenceBreachEvent(coordinator, entry, collar) for collar in coordinator.data.collars
    )


class HaloFenceBreachEvent(HaloEntity, EventEntity):
    """Fires an event when Halo reports a new fence breach, for automation triggers."""

    _attr_translation_key = "fence_breach"
    _attr_event_types = [EVENT_FENCE_BREACH]

    def __init__(self, coordinator, entry, collar) -> None:
        super().__init__(coordinator, entry, collar)
        self._attr_unique_id = f"{self._collar_id}_fence_breach_event"
        self._last_breach = _breach(collar)

    @callback
    def _handle_coordinator_update(self) -> None:
        collar = self.collar
        if collar is not None and is_online(collar, stale_after=telemetry_stale_after(self._entry)):
            breach = _breach(collar)
            if breach is not None and breach != self._last_breach:
                attributes = breach if isinstance(breach, dict) else {"detail": breach}
                self._trigger_event(EVENT_FENCE_BREACH, attributes)
            self._last_breach = breach
        super()._handle_coordinator_update()


def _breach(collar: dict[str, Any]) -> Any:
    return (collar.get("telemetry") or {}).get("fenceBreach")
