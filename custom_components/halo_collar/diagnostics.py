from __future__ import annotations

from typing import Any

from .const import CONF_CLIENT_ID, DOMAIN
from .helpers import redact
from .recall import registration_state_name
from .recall_runtime import existing_recall_owner

_WALK_DIAGNOSTIC_KEYS = ("walkedDurationInSeconds", "walkedDistanceInMeters", "feedbacksCount")


def _walk_history_diagnostics(walks: list[Any]) -> list[dict[str, Any]]:
    """Keep only per-dog scalar walk metrics: no IDs, timestamps, routes, or locations."""
    return [
        {
            "pets": [
                {key: pet[key] for key in _WALK_DIAGNOSTIC_KEYS if key in pet}
                for pet in walk.get("pets") or []
                if isinstance(pet, dict)
            ]
        }
        for walk in walks
        if isinstance(walk, dict) and isinstance(walk.get("pets") or [], list)
    ]


async def async_get_config_entry_diagnostics(hass, entry) -> dict[str, Any]:
    stored = hass.data[DOMAIN][entry.entry_id]
    state = stored["coordinator"].data
    recall = existing_recall_owner(hass, entry)
    outlines = stored["fence_outlines"]
    feature_count = outlines.feature_count if outlines is not None else None
    data = redact(dict(entry.data))
    if CONF_CLIENT_ID in entry.data:
        # The app-level OAuth client ID is public; it shows whether the default client is in use.
        data[CONF_CLIENT_ID] = entry.data[CONF_CLIENT_ID]
    return {
        "entry": {"data": data, "options": dict(entry.options)},
        "pets": redact(state.pets),
        "collars": redact(state.collars),
        "subscription": redact(state.subscription),
        "server_time": state.server_time,
        "walk_history_status": state.walk_history_status,
        "walk_history": _walk_history_diagnostics(state.walks),
        "recall_whistle_registration": (
            "not_loaded" if recall is None else registration_state_name(recall.registration)
        ),
        # Counts only: outlines and fence names locate the household.
        "fence_outlines_enabled": outlines is not None,
        "fence_outlines_status": "disabled" if outlines is None else outlines.status,
        "fence_outlines_feature_count": feature_count or 0,
    }
