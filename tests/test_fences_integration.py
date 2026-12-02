from __future__ import annotations

import json
import math
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components import halo_collar
from custom_components.halo_collar.api import HaloApiError, HaloState
from custom_components.halo_collar.const import (
    CONF_ACCESS_TOKEN,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENABLE_FENCE_OUTLINES,
    CONF_EXPIRES_AT,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_STALE_AFTER,
    DEFAULT_API_BASE,
    DOMAIN,
)
from custom_components.halo_collar.diagnostics import async_get_config_entry_diagnostics
from custom_components.halo_collar.fences import (
    FENCE_OUTLINES_REFRESH_INTERVAL,
    INLINE_GEOJSON_MAX_BYTES,
    fence_feature_collection,
    serialized_size_bytes,
)

SQUARE = [
    {"latitude": 40.123456, "longitude": -75.654321},
    {"latitude": 40.123456, "longitude": -75.554321},
    {"latitude": 40.223456, "longitude": -75.554321},
    {"latitude": 40.223456, "longitude": -75.654321},
]


GEOFENCES_URL = f"{DEFAULT_API_BASE}/geo-fence/my?page=1&pageSize=50"


def _fence_payload(count=1, points=SQUARE):
    """One page of GET /geo-fence/my in the shape a live account returns."""
    return {
        "pageNumber": 1,
        "pageSize": 50,
        "totalNumberOfPages": 1,
        "totalNumberOfItems": count,
        "results": [
            {
                "zones": [
                    {"type": zone_type, "locationPoints": points}
                    for zone_type in ("safe", "warning", "danger")
                ],
                "publicVisibilityType": "private",
                "activityType": "home",
                "isEnabled": True,
                "description": None,
                "petsSync": [
                    {"petId": "PRIVATE_PET_ID", "status": "completed", "isAssigned": True}
                ],
                "created": "2026-01-01T00:00:00Z",
                "address": {"publicPlaceName": None, "city": "PRIVATE_CITY"},
                "thumbnailUrl": "https://storage.invalid/PRIVATE_THUMBNAIL.png",
                "id": "PRIVATE_FENCE_ID",
                "name": "PRIVATE_FENCE_NAME",
            }
            for _ in range(count)
        ],
    }


def _state(*, fence_id="fence-1", fence_name="Back yard", report_age=timedelta(0)):
    timestamp = (datetime.now(UTC) - report_age).replace(microsecond=0).isoformat()
    pet = {
        "id": "pet-1",
        "name": "Synthetic Dog",
        "collarInfo": {"id": "collar-1", "telemetry": {"walk": None}},
        "telemetry": {"geoFence": {"id": fence_id, "name": fence_name}},
    }
    collar = {
        "id": "collar-1",
        "petInfo": {"id": "pet-1", "name": "Synthetic Dog"},
        "telemetry": {
            "manifest": {"timestamp": timestamp},
            "walk": None,
            "batteryChargePercent": 90,
        },
    }
    return HaloState(pets=[pet], collars=[collar], subscription={}, server_time=timestamp)


class FenceClient:
    def __init__(self, state, fences):
        self.state = state
        self.fences = fences
        self.state_error: Exception | None = None
        self.state_fetches = 0
        self.fence_fetches = 0
        self.on_token_update = None

    async def async_fetch_state(self):
        self.state_fetches += 1
        if self.state_error is not None:
            raise self.state_error
        return deepcopy(self.state)

    async def async_fetch_geofences(self):
        self.fence_fetches += 1
        return deepcopy(self.fences)


class Clock:
    def __init__(self):
        self.now = 10_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(halo_collar, "monotonic", clock)
    return clock


@pytest.fixture
def fake_client():
    client = FenceClient(_state(), fence_feature_collection(_fence_payload()))

    def build_client(**kwargs):
        client.on_token_update = kwargs["on_token_update"]
        return client

    with patch("custom_components.halo_collar.api.HaloApiClient", side_effect=build_client):
        yield client


def _entry(**options):
    return MockConfigEntry(
        domain=DOMAIN,
        title="Halo Collar",
        unique_id="owner@example.com",
        data={
            CONF_ACCESS_TOKEN: "access",
            CONF_REFRESH_TOKEN: "refresh",
            CONF_EXPIRES_AT: 4_102_444_800.0,
            CONF_CLIENT_ID: "halo.app.android",
            CONF_CLIENT_SECRET: "public-client-secret",
        },
        options={CONF_SCAN_INTERVAL: 300, CONF_STALE_AFTER: 900, **options},
    )


async def _setup(hass, **options):
    entry = _entry(**options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _refresh(hass, entry):
    await hass.data[DOMAIN][entry.entry_id]["coordinator"].async_refresh()
    await hass.async_block_till_done()


def _entity_id(hass, unique_id):
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)


def _outlines(hass, entry):
    state = hass.states.get(_entity_id(hass, f"{entry.entry_id}_fence_outlines"))
    assert state is not None
    return state


def _url(entry_id):
    return f"/api/halo_collar/{entry_id}/fences.geojson"


def _geofence_calls(aioclient_mock):
    return [call for call in aioclient_mock.mock_calls if str(call[1]) == GEOFENCES_URL]


async def test_default_install_sends_no_fence_request_and_has_no_entity_or_route(
    hass, aioclient_mock, hass_client
):
    assert await async_setup_component(hass, "http", {})
    state = _state()
    for path, payload in (
        ("/pet/my", state.pets),
        ("/collar/my", state.collars),
        ("/subscription/my", state.subscription),
        ("/system/server-date-time", state.server_time),
        ("/walk/my?page=1&pageSize=30", {"results": []}),
    ):
        aioclient_mock.get(f"{DEFAULT_API_BASE}{path}", json=payload)

    entry = await _setup(hass)
    await _refresh(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert len(aioclient_mock.mock_calls) == 10
    assert _geofence_calls(aioclient_mock) == []
    assert _entity_id(hass, f"{entry.entry_id}_fence_outlines") is None
    response = await (await hass_client()).get(_url(entry.entry_id))
    assert response.status == 404
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["fence_outlines_enabled"] is False
    assert diagnostics["fence_outlines_status"] == "disabled"
    assert diagnostics["fence_outlines_feature_count"] == 0


@pytest.mark.parametrize(
    ("route", "count", "status"),
    [
        pytest.param({"json": _fence_payload(count=2)}, "6", "ok", id="live-page"),
        pytest.param({"status": 404, "text": "not found"}, STATE_UNKNOWN, "unavailable", id="404"),
        pytest.param({"json": {"other": []}}, STATE_UNKNOWN, "unexpected_response", id="shape"),
    ],
)
async def test_real_client_reads_route_once_and_fence_failure_keeps_telemetry(
    hass, aioclient_mock, route, count, status
):
    state = _state()
    for path, payload in (
        ("/pet/my", state.pets),
        ("/collar/my", state.collars),
        ("/subscription/my", state.subscription),
        ("/system/server-date-time", state.server_time),
        ("/walk/my?page=1&pageSize=30", {"results": []}),
    ):
        aioclient_mock.get(f"{DEFAULT_API_BASE}{path}", json=payload)
    aioclient_mock.get(GEOFENCES_URL, **route)

    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})
    await _refresh(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert [call[0] for call in _geofence_calls(aioclient_mock)] == ["GET"]
    assert hass.states.get(_entity_id(hass, "collar-1_battery")).state == "90"
    outlines = _outlines(hass, entry)
    assert outlines.state == count
    assert outlines.attributes["fetch_status"] == status


async def test_outlines_are_read_at_startup_then_hourly_or_when_the_fence_changes(
    hass, fake_client, clock
):
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})
    assert (fake_client.state_fetches, fake_client.fence_fetches) == (1, 1)

    clock.now += FENCE_OUTLINES_REFRESH_INTERVAL - 1
    await _refresh(hass, entry)
    assert (fake_client.state_fetches, fake_client.fence_fetches) == (2, 1)

    clock.now += 1
    await _refresh(hass, entry)
    assert fake_client.fence_fetches == 2

    fake_client.state = _state(fence_id="fence-2", fence_name="Front yard")
    clock.now += 1
    await _refresh(hass, entry)
    assert fake_client.fence_fetches == 3

    await _refresh(hass, entry)
    assert (fake_client.state_fetches, fake_client.fence_fetches) == (5, 3)


async def test_failed_reread_keeps_the_last_outlines(hass, fake_client, clock):
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})
    cached = _outlines(hass, entry).attributes["geojson"]

    fake_client.fences = "unavailable"
    clock.now += FENCE_OUTLINES_REFRESH_INTERVAL
    await _refresh(hass, entry)

    outlines = _outlines(hass, entry)
    assert fake_client.fence_fetches == 2
    assert outlines.state == "3"
    assert outlines.attributes["fetch_status"] == "unavailable"
    assert outlines.attributes["geojson"] == cached


async def test_outlines_stay_available_for_a_stale_collar_and_a_failed_poll(
    hass, fake_client, clock
):
    fake_client.state = _state(report_age=timedelta(hours=2))
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})

    assert hass.states.get(_entity_id(hass, "collar-1_current_fence")).state == STATE_UNKNOWN
    assert _outlines(hass, entry).state == "3"

    fake_client.state_error = HaloApiError("cloud outage")
    await _refresh(hass, entry)

    assert hass.states.get(_entity_id(hass, "collar-1_battery")).state == STATE_UNAVAILABLE
    outlines = _outlines(hass, entry)
    assert outlines.state == "3"
    assert outlines.attributes["geojson"]["features"]


async def test_recorder_attribute_serializer_drops_inline_geojson(hass, fake_client, clock):
    # The recorder fixture cannot start under Python 3.14 in this harness, so this feeds
    # the real state_changed event to the serializer the recorder writes with.
    from homeassistant.components.recorder.db_schema import StateAttributes

    events = []

    @callback
    def capture(event):
        events.append(event)

    hass.bus.async_listen(EVENT_STATE_CHANGED, capture)
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})
    entity_id = _entity_id(hass, f"{entry.entry_id}_fence_outlines")

    event = [event for event in events if event.data["entity_id"] == entity_id][-1]
    assert event.data["new_state"].attributes["geojson"]["features"]
    recorded = json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))

    assert recorded["fetch_status"] == "ok"
    assert "geojson" not in recorded


def _polygon(vertex_count):
    return [
        {
            "latitude": 40 + 0.01 * math.sin(2 * math.pi * index / vertex_count),
            "longitude": -75 + 0.01 * math.cos(2 * math.pi * index / vertex_count),
        }
        for index in range(vertex_count)
    ]


async def test_large_outlines_are_served_only_from_the_authenticated_view(
    hass, fake_client, clock, hass_client, hass_client_no_auth
):
    assert await async_setup_component(hass, "http", {})
    large = fence_feature_collection(_fence_payload(count=4, points=_polygon(60)))
    assert serialized_size_bytes(large) > INLINE_GEOJSON_MAX_BYTES
    fake_client.fences = large
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})

    outlines = _outlines(hass, entry)
    assert outlines.state == "12"
    assert outlines.attributes["geojson"] is None
    assert outlines.attributes["geojson_truncated"] is True
    assert outlines.attributes["geojson_url"] == _url(entry.entry_id)

    client = await hass_client()
    response = await client.get(_url(entry.entry_id))
    assert response.status == 200
    assert response.headers["Content-Type"] == "application/geo+json"
    assert response.headers["Cache-Control"] == "no-store"
    assert json.loads(await response.read()) == large

    assert (await (await hass_client_no_auth()).get(_url(entry.entry_id))).status == 401
    for entry_id in ("missing-entry", "_reload_requests", "_fence_view_registered"):
        assert (await client.get(_url(entry_id))).status == 404


async def test_turning_the_option_off_reloads_and_stops_reads_and_the_view(
    hass, fake_client, clock, hass_client
):
    assert await async_setup_component(hass, "http", {})
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})
    client = await hass_client()
    assert (await client.get(_url(entry.entry_id))).status == 200
    small = _outlines(hass, entry)
    assert small.attributes["geojson_truncated"] is False

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ENABLE_FENCE_OUTLINES: False}
    )
    await hass.async_block_till_done()
    clock.now += FENCE_OUTLINES_REFRESH_INTERVAL
    await _refresh(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert fake_client.fence_fetches == 1
    assert hass.data[DOMAIN][entry.entry_id]["fence_outlines"] is None
    assert (await client.get(_url(entry.entry_id))).status == 404

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ENABLE_FENCE_OUTLINES: True}
    )
    await hass.async_block_till_done()

    assert fake_client.fence_fetches == 2
    assert _outlines(hass, entry).state == "3"
    assert (await client.get(_url(entry.entry_id))).status == 200


async def test_geojson_and_diagnostics_never_carry_ids_addresses_or_thumbnails(
    hass, fake_client, clock
):
    entry = await _setup(hass, **{CONF_ENABLE_FENCE_OUTLINES: True})

    geojson = json.dumps(_outlines(hass, entry).attributes["geojson"])
    for private in ("PRIVATE_FENCE_ID", "PRIVATE_PET_ID", "PRIVATE_CITY", "PRIVATE_THUMBNAIL"):
        assert private not in geojson

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["fence_outlines_enabled"] is True
    assert diagnostics["fence_outlines_status"] == "ok"
    assert diagnostics["fence_outlines_feature_count"] == 3
    serialized = json.dumps(diagnostics, default=str).lower()
    for private in ("private", "back yard", "40.123456", "75.654321", "polygon"):
        assert private not in serialized
