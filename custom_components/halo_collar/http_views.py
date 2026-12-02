from __future__ import annotations

from aiohttp import web
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView

from .const import DOMAIN
from .fences import GEOJSON_URL, geojson_bytes

_VIEW_REGISTERED = "_fence_view_registered"


class HaloFenceOutlinesView(HomeAssistantView):
    """Serve one entry's cached fence outlines. It never contacts Halo."""

    url = GEOJSON_URL
    name = "api:halo_collar:fences_geojson"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        runtime = request.app[KEY_HASS].data.get(DOMAIN, {}).get(entry_id)
        outlines = runtime.get("fence_outlines") if isinstance(runtime, dict) else None
        if outlines is None or outlines.feature_collection is None:
            return web.Response(status=404)
        return web.Response(
            body=geojson_bytes(outlines.feature_collection),
            content_type="application/geo+json",
            headers={"Cache-Control": "no-store"},
        )


def async_register_fence_view(hass) -> None:
    """Register the view once per Home Assistant instance, if HTTP is loaded."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if hass.http is None or domain_data.get(_VIEW_REGISTERED):
        return
    hass.http.register_view(HaloFenceOutlinesView())
    domain_data[_VIEW_REGISTERED] = True
