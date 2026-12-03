from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import timedelta
from time import monotonic
from typing import Any, NamedTuple

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ALLOW_FENCE_DISABLE,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENABLE_FENCE_CONTROLS,
    CONF_ENABLE_FENCE_OUTLINES,
    CONF_ENABLE_FIND_COLLAR,
    CONF_ENABLE_RECALL_WHISTLE,
    CONF_EXPIRES_AT,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_API_BASE,
    DEFAULT_AUTH_BASE,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    PLATFORMS,
)

_LOGGER = logging.getLogger(__name__)
_RELOAD_REQUESTS = "_reload_requests"


def async_request_reload(hass, entry) -> None:
    """Coalesce Halo reload requests independently of the entry's runtime."""
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry:
        return
    entry.async_cancel_retry_setup()
    requests = hass.data.setdefault(DOMAIN, {}).setdefault(_RELOAD_REQUESTS, {})
    worker_active = entry.entry_id in requests
    requests[entry.entry_id] = True
    if not worker_active:
        # Reauth must return its successful abort before reload can abort linked flows.
        hass.async_create_task(
            _async_reload_worker(hass, entry, requests),
            f"{DOMAIN} reload {entry.entry_id}",
            eager_start=False,
        )


async def _async_reload_worker(hass, entry, requests: dict[str, bool]) -> None:
    from homeassistant.config_entries import UnknownEntry

    try:
        while requests[entry.entry_id]:
            if hass.config_entries.async_get_entry(entry.entry_id) is not entry:
                return
            requests[entry.entry_id] = False
            await hass.config_entries.async_reload(entry.entry_id)
    except UnknownEntry:
        pass
    finally:
        requests.pop(entry.entry_id, None)


def _absorb_reload_requests(hass, entry_id: str) -> None:
    requests = hass.data.get(DOMAIN, {}).get(_RELOAD_REQUESTS, {})
    if entry_id in requests:
        requests[entry_id] = False


def _scan_interval(entry) -> timedelta:
    seconds = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SECONDS)
    return timedelta(seconds=int(seconds))


def _entity_signature(entry) -> tuple[bool, ...]:
    """The options that add or remove entities. A change reloads the entry."""
    return (
        bool(entry.options.get(CONF_ENABLE_FENCE_CONTROLS, False)),
        bool(entry.options.get(CONF_ENABLE_FIND_COLLAR, False)),
        bool(entry.options.get(CONF_ALLOW_FENCE_DISABLE, False)),
        bool(entry.options.get(CONF_ENABLE_RECALL_WHISTLE, False)),
        bool(entry.options.get(CONF_ENABLE_FENCE_OUTLINES, False)),
    )


async def async_setup_entry(hass, entry) -> bool:
    from homeassistant.const import Platform
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
    from homeassistant.util.ssl import client_context

    from .api import HaloApiClient, HaloApiError, HaloAuthError
    from .fences import FenceOutlines, active_fence_keys
    from .recall import recall_wearers
    from .recall_runtime import recall_owner_for
    from .transport import HaloWriteTransport

    session = async_get_clientsession(hass)
    ssl_context = await hass.async_add_executor_job(client_context)
    _absorb_reload_requests(hass, entry.entry_id)
    data = dict(entry.data)
    credentials = _credentials(data)
    client_id, client_secret = oauth_client_settings(data)
    writer = _TokenWriter(hass, entry, credentials)
    setup_complete = False
    try:
        entry.async_on_unload(writer.retire)
        client = HaloApiClient(
            session=session,
            access_token=credentials.access_token,
            refresh_token=credentials.refresh_token,
            expires_at=credentials.expires_at,
            client_id=client_id,
            client_secret=client_secret,
            api_base=DEFAULT_API_BASE,
            auth_base=DEFAULT_AUTH_BASE,
            write_transport=HaloWriteTransport(
                ssl_context=ssl_context,
                default_headers=session.headers,
                trust_env=session.trust_env,
            ),
            on_token_update=writer.persist,
        )

        fence_outlines = (
            FenceOutlines() if entry.options.get(CONF_ENABLE_FENCE_OUTLINES, False) else None
        )

        async def _async_update():
            try:
                state = await client.async_fetch_state()
                if fence_outlines is not None:
                    fence_keys = active_fence_keys(state.pets)
                    now = monotonic()
                    if fence_outlines.due(fence_keys, now):
                        fetched = await client.async_fetch_geofences()
                        fence_outlines.record(fetched, fence_keys, now)
            except HaloAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except HaloApiError as err:
                raise UpdateFailed(str(err)) from err
            return state

        coordinator = DataUpdateCoordinator(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_method=_async_update,
            update_interval=_scan_interval(entry),
        )
        await coordinator.async_config_entry_first_refresh()
        recall_enabled = bool(entry.options.get(CONF_ENABLE_RECALL_WHISTLE, False))
        if recall_enabled:
            await recall_owner_for(hass, entry).async_load()
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "client": client,
            "coordinator": coordinator,
            "entity_signature": _entity_signature(entry),
            "fence_outlines": fence_outlines,
        }
        if fence_outlines is not None:
            from .http_views import async_register_fence_view

            async_register_fence_view(hass)
        # Applied in place rather than via reload: the entry is also updated when
        # refreshed tokens are persisted, and a reload there would loop.
        entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
        await hass.config_entries.async_forward_entry_setups(
            entry,
            [Platform(p) for p in PLATFORMS],
        )

        known_collar_ids = {
            collar.get("id")
            for collar in coordinator.data.collars
            if isinstance(collar.get("id"), str) and collar.get("id")
        }

        def _recall_wearer_ids() -> dict[str, str | None]:
            if not recall_enabled:
                return {}
            wearers = recall_wearers(coordinator.data)
            return {
                pet_id: None if collar is None else collar["id"]
                for pet_id, collar in wearers.items()
            }

        known_recall_wearers = _recall_wearer_ids()
        inventory_reload_pending = False

        def _reload_on_inventory_change() -> None:
            nonlocal inventory_reload_pending
            if inventory_reload_pending:
                return
            current_collar_ids = {
                collar.get("id")
                for collar in coordinator.data.collars
                if isinstance(collar.get("id"), str) and collar.get("id")
            }
            wearers_changed = _recall_wearer_ids() != known_recall_wearers
            if current_collar_ids - known_collar_ids or wearers_changed:
                inventory_reload_pending = True
                async_request_reload(hass, entry)

        entry.async_on_unload(coordinator.async_add_listener(_reload_on_inventory_change))
        setup_complete = True
        return True
    finally:
        # Minimum HA does not run unload callbacks for every incomplete setup.
        if not setup_complete:
            writer.retire()


async def _async_entry_updated(hass, entry) -> None:
    stored = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if stored is None:
        return
    coordinator = stored["coordinator"]
    if _entity_signature(entry) != stored["entity_signature"]:
        async_request_reload(hass, entry)
        return
    interval = _scan_interval(entry)
    if coordinator.update_interval != interval:
        coordinator.update_interval = interval
    # Entities read options (e.g. staleness threshold) at evaluation time; push a
    # state refresh so option changes apply without waiting for the next poll.
    coordinator.async_update_listeners()


def oauth_client_settings(data: Mapping[str, Any]) -> tuple[str, str]:
    """Return the OAuth client ID and secret, using the built-in value for each blank one."""
    return (
        data.get(CONF_CLIENT_ID) or DEFAULT_CLIENT_ID,
        data.get(CONF_CLIENT_SECRET) or DEFAULT_CLIENT_SECRET,
    )


class _Credentials(NamedTuple):
    access_token: str
    refresh_token: str
    expires_at: float


def _credentials(data: Mapping[str, Any]) -> _Credentials:
    return _Credentials(
        data.get(CONF_ACCESS_TOKEN, ""),
        data[CONF_REFRESH_TOKEN],
        float(data.get(CONF_EXPIRES_AT, 0) or 0),
    )


class _TokenWriter:
    def __init__(self, hass, entry, credentials: _Credentials) -> None:
        self._hass = hass
        self._entry = entry
        self._head = credentials
        self._live = True

    def retire(self) -> None:
        self._live = False

    def persist(self, snapshot: Mapping[str, Any]) -> None:
        entry = self._entry
        if not self._live or self._hass.config_entries.async_get_entry(entry.entry_id) is not entry:
            return
        if _credentials(entry.data) != self._head:
            self.retire()
            return
        rotated = _credentials(snapshot)
        if rotated != self._head:
            self._hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_ACCESS_TOKEN: rotated.access_token,
                    CONF_REFRESH_TOKEN: rotated.refresh_token,
                    CONF_EXPIRES_AT: rotated.expires_at,
                },
            )
            self._head = rotated


async def async_remove_entry(hass, entry) -> None:
    """Remove durable control state after permanent config-entry deletion."""
    from .controls import control_lock_for, remove_control_lock
    from .recall_runtime import async_remove_recall_state

    async with control_lock_for(hass.data.setdefault(DOMAIN, {}), entry.entry_id):
        await async_remove_recall_state(hass, entry)
    remove_control_lock(hass.data.get(DOMAIN, {}), entry.entry_id)


async def async_unload_entry(hass, entry) -> bool:
    from homeassistant.const import Platform

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry,
        [Platform(p) for p in PLATFORMS],
    )
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
