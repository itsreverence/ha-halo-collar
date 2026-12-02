from __future__ import annotations

import asyncio
import json
import logging
import math

import pytest

from custom_components.halo_collar import api as halo_api
from custom_components.halo_collar.api import HaloApiClient, HaloAuthError
from custom_components.halo_collar.fences import (
    FENCE_OUTLINES_REFRESH_INTERVAL,
    MAX_FENCES,
    MAX_TOTAL_VERTICES,
    MAX_ZONE_VERTICES,
    FenceOutlines,
    active_fence_keys,
    fence_feature_collection,
    serialized_size_bytes,
)

# A counterclockwise square as Halo would send it: latitude/longitude objects.
SQUARE = [
    {"latitude": 40.0, "longitude": -75.0},
    {"latitude": 40.0, "longitude": -74.0},
    {"latitude": 41.0, "longitude": -74.0},
    {"latitude": 41.0, "longitude": -75.0},
]
SQUARE_RING = [[-75.0, 40.0], [-74.0, 40.0], [-74.0, 41.0], [-75.0, 41.0], [-75.0, 40.0]]


def _fence(points=SQUARE, **fields):
    """One fence as GET /geo-fence/my returns it, with the fields the parser must drop."""
    return {
        "zones": [{"type": "safe", "locationPoints": points}],
        "publicVisibilityType": "private",
        "activityType": "home",
        "isEnabled": True,
        "description": None,
        "petsSync": [{"petId": "PRIVATE_PET_ID", "status": "completed", "isAssigned": True}],
        "created": "2026-01-01T00:00:00Z",
        "address": {"publicPlaceName": None, "city": "PRIVATE_CITY"},
        "thumbnailUrl": "https://storage.invalid/PRIVATE_THUMBNAIL.png",
        "id": "PRIVATE_FENCE_ID",
        "name": "Back yard",
        **fields,
    }


def _page(fences):
    return {
        "pageNumber": 1,
        "pageSize": MAX_FENCES,
        "totalNumberOfPages": 1,
        "totalNumberOfItems": len(fences),
        "results": fences,
    }


def _rings(collection):
    return [feature["geometry"]["coordinates"][0] for feature in collection["features"]]


def test_each_live_zone_becomes_an_rfc7946_polygon_in_longitude_latitude_order():
    zone_types = ("safe", "warning", "danger")
    fence = _fence()
    fence["zones"] = [{"type": zone_type, "locationPoints": SQUARE} for zone_type in zone_types]

    collection = fence_feature_collection(_page([fence]))

    assert collection == {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [SQUARE_RING]},
                "properties": {"name": "Back yard", "enabled": True, "zone_type": zone_type},
            }
            for zone_type in zone_types
        ],
    }


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "fences",
        42,
        {},
        [_fence()],
        {"results": None},
        {"results": {"zones": []}},
        {"geoFencesToDisplay": [_fence()]},
    ],
)
def test_unrecognized_payload_is_none(payload):
    assert fence_feature_collection(payload) is None


def test_recognized_payload_without_valid_zones_is_an_empty_collection():
    collection = fence_feature_collection(
        _page(["not-a-fence", {"zones": "none"}, _fence(points=[])])
    )

    assert collection == {"type": "FeatureCollection", "features": []}


def test_closed_input_ring_is_not_closed_twice():
    collection = fence_feature_collection(_page([_fence(points=[*SQUARE, SQUARE[0]])]))

    assert _rings(collection) == [SQUARE_RING]


def test_clockwise_ring_is_rewound_counterclockwise():
    collection = fence_feature_collection(_page([_fence(points=list(reversed(SQUARE)))]))

    ring = _rings(collection)[0]
    assert ring[0] == ring[-1]
    assert sorted(map(tuple, ring[:-1])) == sorted(map(tuple, SQUARE_RING[:-1]))
    shoelace = sum(
        x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring[:-1], ring[1:], strict=True)
    )
    assert shoelace > 0


@pytest.mark.parametrize(
    "bad_point",
    [
        {"latitude": math.nan, "longitude": -74.5},
        {"latitude": 40.5, "longitude": math.inf},
        {"latitude": True, "longitude": -74.5},
        {"latitude": "40.5", "longitude": -74.5},
        {"latitude": 90.5, "longitude": -74.5},
        {"latitude": 40.5, "longitude": -180.5},
        {"latitude": 10**400, "longitude": -74.5},
        {"longitude": -74.5},
        ["40.5", "-74.5"],
    ],
)
def test_one_invalid_vertex_drops_only_its_zone(bad_point):
    fence = _fence()
    fence["zones"].append({"type": "danger", "locationPoints": [*SQUARE[:2], bad_point, SQUARE[3]]})

    collection = fence_feature_collection(_page([fence]))

    assert _rings(collection) == [SQUARE_RING]


@pytest.mark.parametrize(
    "points",
    [SQUARE[:2], [SQUARE[0], SQUARE[1], SQUARE[0]], "not-a-list"],
)
def test_zone_needs_three_distinct_vertices(points):
    assert fence_feature_collection(_page([_fence(points=points)]))["features"] == []


def test_integer_coordinates_and_boundary_values_are_valid():
    points = [
        {"latitude": -90, "longitude": -180},
        {"latitude": -90, "longitude": 180},
        {"latitude": 90, "longitude": 180},
    ]

    ring = _rings(fence_feature_collection(_page([_fence(points=points)])))[0]

    assert ring == [[-180.0, -90.0], [180.0, -90.0], [180.0, 90.0], [-180.0, -90.0]]
    assert all(type(value) is float for vertex in ring for value in vertex)


def test_fence_count_is_capped():
    collection = fence_feature_collection(_page([_fence() for _ in range(MAX_FENCES + 5)]))

    assert len(collection["features"]) == MAX_FENCES


def _polygon(vertex_count):
    """A convex polygon with the given number of distinct vertices."""
    return [
        {
            "latitude": 40 + 0.01 * math.sin(2 * math.pi * index / vertex_count),
            "longitude": -75 + 0.01 * math.cos(2 * math.pi * index / vertex_count),
        }
        for index in range(vertex_count)
    ]


def test_oversized_zone_is_dropped_rather_than_truncated():
    fence = _fence(points=_polygon(MAX_ZONE_VERTICES))
    fence["zones"].append({"type": "warning", "locationPoints": _polygon(MAX_ZONE_VERTICES + 1)})

    rings = _rings(fence_feature_collection(_page([fence])))

    assert [len(ring) for ring in rings] == [MAX_ZONE_VERTICES + 1]


def test_total_vertex_budget_stops_the_collection():
    zone_vertices = MAX_ZONE_VERTICES
    fits = MAX_TOTAL_VERTICES // (zone_vertices + 1)
    fences = [_fence(points=_polygon(zone_vertices)) for _ in range(fits + 3)]

    collection = fence_feature_collection(_page(fences))

    assert len(collection["features"]) == fits
    assert sum(len(ring) for ring in _rings(collection)) <= MAX_TOTAL_VERTICES


def test_properties_keep_display_fields_and_never_ids_addresses_or_thumbnails():
    fence = _fence(name="  Front yard  ", isEnabled=False, accountId="PRIVATE_ACCOUNT_ID")
    fence["zones"] = [
        {"type": "  Warning ", "locationPoints": SQUARE, "id": "PRIVATE_ZONE_ID"},
        {"type": 2, "locationPoints": SQUARE},
        {"type": True, "locationPoints": SQUARE},
        {"locationPoints": SQUARE},
    ]
    unnamed = _fence(name="   ", isEnabled="yes")

    collection = fence_feature_collection(_page([fence, unnamed]))

    assert [feature["properties"] for feature in collection["features"]] == [
        {"name": "Front yard", "enabled": False, "zone_type": "warning"},
        {"name": "Front yard", "enabled": False, "zone_type": 2},
        {"name": "Front yard", "enabled": False},
        {"name": "Front yard", "enabled": False},
        {"zone_type": "safe"},
    ]
    serialized = json.dumps(collection)
    assert "PRIVATE" not in serialized
    assert all("id" not in feature for feature in collection["features"])


def test_serialized_size_counts_compact_utf8_bytes():
    empty = {"type": "FeatureCollection", "features": []}
    assert serialized_size_bytes(empty) == len('{"type":"FeatureCollection","features":[]}')

    ascii_name = fence_feature_collection(_page([_fence(name="Cafe")]))
    accented_name = fence_feature_collection(_page([_fence(name="Café")]))
    assert serialized_size_bytes(accented_name) == serialized_size_bytes(ascii_name) + 1


def _pet(fence_id="fence-1", fence_name="Back yard"):
    return {"id": "pet-1", "telemetry": {"geoFence": {"id": fence_id, "name": fence_name}}}


def test_active_fence_keys_change_with_reported_fence_id_or_name():
    base = active_fence_keys([_pet()])

    assert active_fence_keys([_pet()]) == base
    assert active_fence_keys([_pet(fence_id="fence-2")]) != base
    assert active_fence_keys([_pet(fence_name="Renamed")]) != base
    assert active_fence_keys([_pet(fence_id={"malformed": True})]) == active_fence_keys(
        [_pet(fence_id=None)]
    )


def test_outlines_are_read_first_then_hourly_or_on_fence_change():
    outlines = FenceOutlines()
    keys = active_fence_keys([_pet()])

    assert outlines.due(keys, now=0)
    outlines.record(fence_feature_collection(_page([_fence()])), keys, now=0)

    assert not outlines.due(keys, now=FENCE_OUTLINES_REFRESH_INTERVAL - 1)
    assert outlines.due(keys, now=FENCE_OUTLINES_REFRESH_INTERVAL)
    assert outlines.due(active_fence_keys([_pet(fence_id="fence-2")]), now=1)


def test_failed_read_keeps_last_outlines_and_waits_like_a_success():
    outlines = FenceOutlines()
    keys = active_fence_keys([_pet()])
    collection = fence_feature_collection(_page([_fence()]))
    outlines.record(collection, keys, now=0)
    assert outlines.status == "ok"

    outlines.record("unavailable", keys, now=FENCE_OUTLINES_REFRESH_INTERVAL)

    assert outlines.status == "unavailable"
    assert outlines.feature_collection == collection
    assert outlines.size_bytes == serialized_size_bytes(collection)
    assert not outlines.due(keys, now=FENCE_OUTLINES_REFRESH_INTERVAL + 1)

    outlines.record("unexpected_response", keys, now=2 * FENCE_OUTLINES_REFRESH_INTERVAL)
    assert outlines.status == "unexpected_response"
    assert outlines.feature_collection == collection

    outlines.record(
        fence_feature_collection(_page([])), keys, now=3 * FENCE_OUTLINES_REFRESH_INTERVAL
    )
    assert outlines.status == "empty"
    assert outlines.feature_collection == {"type": "FeatureCollection", "features": []}


class _Response:
    def __init__(self, status, payload, *, stall=False):
        self.status = status
        self._payload = payload
        self._stall = stall
        self.released = False

    async def json(self, content_type=None):
        if self._stall:
            await asyncio.sleep(60)
        return self._payload

    async def text(self):
        return json.dumps(self._payload)

    def release(self):
        self.released = True


class _Session:
    """Answers every GET with one scripted response and records each request."""

    def __init__(self, response):
        self.response = response
        self.requests = []

    async def get(self, url, headers=None, allow_redirects=True):
        self.requests.append(("GET", url, allow_redirects))
        return self.response

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.requests.append(("POST", url, allow_redirects))
        return _Response(200, {"access_token": "new", "refresh_token": "r", "expires_in": 3600})


def _client(session):
    return HaloApiClient(
        session=session,
        access_token="access",
        refresh_token="refresh",
        expires_at=4_102_444_800.0,
        client_id="halo.app.android",
        client_secret="secret",
        api_base="https://api.example",
        auth_base="https://auth.example",
    )


async def test_fetch_geofences_reads_one_page_of_the_live_route_without_redirects():
    session = _Session(_Response(200, _page([_fence()])))

    collection = await _client(session).async_fetch_geofences()

    assert _rings(collection) == [SQUARE_RING]
    assert session.requests == [
        ("GET", "https://api.example/geo-fence/my?page=1&pageSize=50", False)
    ]


async def test_fetch_geofences_fails_soft_on_http_error_without_logging_payload(
    monkeypatch, caplog
):
    monkeypatch.setattr(halo_api, "RETRY_BACKOFF_SECONDS", ())
    session = _Session(_Response(404, {"latitude": 40.123456}))

    with caplog.at_level(logging.DEBUG):
        assert await _client(session).async_fetch_geofences() == "unavailable"

    assert "fence outlines were unavailable" in caplog.text
    assert "40.123456" not in caplog.text


async def test_fetch_geofences_reports_unrecognized_shape():
    session = _Session(_Response(200, {"unexpected": [{"latitude": 40.123456}]}))

    assert await _client(session).async_fetch_geofences() == "unexpected_response"


async def test_fetch_geofences_has_its_own_total_budget(monkeypatch):
    monkeypatch.setattr(halo_api, "OPTIONAL_GEOFENCES_TIMEOUT_SECONDS", 0.01)
    response = _Response(200, _page([_fence()]), stall=True)

    assert await _client(_Session(response)).async_fetch_geofences() == "unavailable"
    assert response.released


async def test_fetch_geofences_propagates_auth_failure(monkeypatch):
    monkeypatch.setattr(halo_api, "RETRY_BACKOFF_SECONDS", ())
    session = _Session(_Response(401, {}))

    with pytest.raises(HaloAuthError):
        await _client(session).async_fetch_geofences()
