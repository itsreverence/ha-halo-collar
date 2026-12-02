"""Experimental, read-only fence outlines as RFC 7946 GeoJSON.

The wire shape comes from the Halo Android app's DTOs, not from a live response:
GeoFencesInfoDto.geoFencesToDisplay holds FenceDto items, and each FenceDto.zones
item holds locationPoints. The FenceZoneDto.type values are unconfirmed, so a zone
type passes through as a lowercased string or an integer code.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from .helpers import current_fence_name, nested

# Bounds for one read, so a malformed payload cannot grow the served GeoJSON.
MAX_FENCES = 50
MAX_ZONE_VERTICES = 500
MAX_TOTAL_VERTICES = 20_000
FENCE_OUTLINES_REFRESH_INTERVAL = 3600
INLINE_GEOJSON_MAX_BYTES = 12 * 1024
GEOJSON_URL = "/api/halo_collar/{entry_id}/fences.geojson"

FenceFailure = Literal["unavailable", "unexpected_response"]
FenceStatus = Literal["ok", "empty", "unavailable", "unexpected_response"]
FenceKeys = frozenset[tuple[Any, Any, str | None]]


def fence_feature_collection(payload: Any) -> dict[str, Any] | None:
    """Return one Polygon Feature per valid zone, or None for an unrecognized payload."""
    fences = _fence_list(payload)
    if fences is None:
        return None
    return {"type": "FeatureCollection", "features": _features(fences)}


def geojson_bytes(feature_collection: dict[str, Any]) -> bytes:
    return json.dumps(feature_collection, ensure_ascii=False, separators=(",", ":")).encode()


def serialized_size_bytes(feature_collection: dict[str, Any]) -> int:
    return len(geojson_bytes(feature_collection))


def active_fence_keys(pets: list[dict[str, Any]]) -> FenceKeys:
    """Each dog's reported current fence. A change can mean an edited outline."""
    keys = set()
    for pet in pets:
        fence_id = nested(pet, "telemetry", "geoFence", "id")
        if not isinstance(fence_id, str | int):
            fence_id = None
        keys.add((pet.get("id"), fence_id, current_fence_name(pet)))
    return frozenset(keys)


class FenceOutlines:
    """The last valid outlines, and when and for which fences Halo was last read."""

    def __init__(self) -> None:
        self.feature_collection: dict[str, Any] | None = None
        self.size_bytes = 0
        self.status: FenceStatus = "unavailable"
        self._last_read: tuple[float, FenceKeys] | None = None

    @property
    def feature_count(self) -> int | None:
        collection = self.feature_collection
        return None if collection is None else len(collection["features"])

    def due(self, fence_keys: FenceKeys, now: float) -> bool:
        if self._last_read is None:
            return True
        read_at, read_keys = self._last_read
        return fence_keys != read_keys or now - read_at >= FENCE_OUTLINES_REFRESH_INTERVAL

    def record(
        self, fetched: dict[str, Any] | FenceFailure, fence_keys: FenceKeys, now: float
    ) -> None:
        """Count every read, failed or not, so a broken route is retried only hourly."""
        self._last_read = (now, fence_keys)
        if isinstance(fetched, str):
            self.status = fetched
            return
        self.feature_collection = fetched
        self.size_bytes = serialized_size_bytes(fetched)
        self.status = "ok" if fetched["features"] else "empty"


def _fence_list(payload: Any) -> list[Any] | None:
    """Accept a bare FenceDto list, a GeoFencesInfoDto, or a MapDataDto around one."""
    if isinstance(payload, dict) and isinstance(payload.get("geoFencesInfo"), dict):
        payload = payload["geoFencesInfo"]
    if isinstance(payload, dict):
        payload = payload.get("geoFencesToDisplay")
    return payload if isinstance(payload, list) else None


def _features(fences: list[Any]) -> list[dict[str, Any]]:
    features: list[dict[str, Any]] = []
    vertices_left = MAX_TOTAL_VERTICES
    for fence in fences[:MAX_FENCES]:
        if not isinstance(fence, dict) or not isinstance(fence.get("zones"), list):
            continue
        properties = _fence_properties(fence)
        for zone in fence["zones"]:
            ring = _zone_ring(zone)
            if ring is None:
                continue
            vertices_left -= len(ring)
            if vertices_left < 0:
                return features
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Polygon", "coordinates": [ring]},
                    "properties": {**properties, **_zone_type(zone)},
                }
            )
    return features


def _fence_properties(fence: dict[str, Any]) -> dict[str, Any]:
    """Display fields only. Fence, pet, and account IDs never reach GeoJSON."""
    properties: dict[str, Any] = {}
    name = fence.get("name")
    if isinstance(name, str) and name.strip():
        properties["name"] = name.strip()
    if isinstance(enabled := fence.get("isEnabled"), bool):
        properties["enabled"] = enabled
    return properties


def _zone_type(zone: dict[str, Any]) -> dict[str, str | int]:
    zone_type = zone.get("type")
    if isinstance(zone_type, str) and zone_type.strip():
        return {"zone_type": zone_type.strip().casefold()}
    if type(zone_type) is int:
        return {"zone_type": zone_type}
    return {}


def _zone_ring(zone: Any) -> list[list[float]] | None:
    """Return a closed counterclockwise ring of [longitude, latitude], or None.

    One bad vertex drops the zone, since a polygon without it is a different shape.
    """
    points = zone.get("locationPoints") if isinstance(zone, dict) else None
    if not isinstance(points, list) or len(points) > MAX_ZONE_VERTICES:
        return None
    ring: list[list[float]] = []
    for point in points:
        if not isinstance(point, dict):
            return None
        longitude = _coordinate(point.get("longitude"), 180)
        latitude = _coordinate(point.get("latitude"), 90)
        if longitude is None or latitude is None:
            return None
        ring.append([longitude, latitude])
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()
    if len(ring) < 3:
        return None
    if _signed_area(ring) < 0:
        ring.reverse()
    ring.append(list(ring[0]))
    return ring


def _coordinate(value: Any, limit: int) -> float | None:
    """A JSON number within ±limit. The range test also rejects NaN and infinity."""
    if type(value) not in (int, float) or not -limit <= value <= limit:
        return None
    return float(value)


def _signed_area(ring: list[list[float]]) -> float:
    """Shoelace sum over an open ring. Positive means counterclockwise."""
    return sum(
        x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=True)
    )
