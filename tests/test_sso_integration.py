from __future__ import annotations

# Home Assistant is intentionally checked before its optional test dependencies.
# ruff: noqa: E402, I001

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("homeassistant")

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.halo_collar.api import HaloApiError, HaloAuthError, HaloState
from custom_components.halo_collar.const import (
    AUTH_METHOD_SSO_PKCE,
    CONF_ACCESS_TOKEN,
    CONF_AUTH_METHOD,
    CONF_CALLBACK_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_EMAIL,
    CONF_EXPIRES_AT,
    CONF_REFRESH_TOKEN,
    CONF_SSO_ISSUER,
    CONF_SSO_SUBJECT,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DOMAIN,
)
from custom_components.halo_collar.diagnostics import async_get_config_entry_diagnostics
from custom_components.halo_collar.helpers import REDACTED
from custom_components.halo_collar.oidc import REDIRECT_URI, pkce_challenge, sso_unique_id

ISSUER = "https://auth.halocollar.com"
SUBJECT = "synthetic-subject"
UNIQUE_ID = sso_unique_id(ISSUER, DEFAULT_CLIENT_ID, SUBJECT)
NEW_TOKENS = {
    CONF_ACCESS_TOKEN: "new-access",
    CONF_REFRESH_TOKEN: "new-refresh",
    CONF_EXPIRES_AT: 4_102_444_800.0,
}


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(key):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}


def _page(result) -> dict[str, str]:
    url = urlsplit(result["description_placeholders"]["authorize_url"])
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "auth.halocollar.com",
        "/connect/authorize",
    )
    return {key: values[0] for key, values in parse_qs(url.query, strict_parsing=True).items()}


def _callback(page, **overrides) -> dict[str, str]:
    state = overrides.pop("state", page["state"])
    return {CONF_CALLBACK_URL: f"{REDIRECT_URI}?code=one-time-code&state={state}", **overrides}


def _client(key, page, *, exchange_error=None, jwks_error=None, **claims):
    """Stand in for Halo: redeem the code and sign an ID token for this sign-in page."""
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": DEFAULT_CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": page["nonce"],
        "email": "Owner@Example.com",
        "email_verified": True,
        **claims,
    }
    client = AsyncMock()
    client.async_exchange_authorization_code.side_effect = exchange_error
    client.async_exchange_authorization_code.return_value = jwt.encode(
        {key: value for key, value in payload.items() if value is not None},
        key,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    client.async_fetch_oidc_jwks.side_effect = jwks_error
    client.async_fetch_oidc_jwks.return_value = _jwks(key)
    client.token_snapshot = {
        "access_token": NEW_TOKENS[CONF_ACCESS_TOKEN],
        "refresh_token": NEW_TOKENS[CONF_REFRESH_TOKEN],
        "expires_at": NEW_TOKENS[CONF_EXPIRES_AT],
    }
    return client


def _sso_entry(**data) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Halo Collar",
        unique_id=UNIQUE_ID,
        data={
            CONF_AUTH_METHOD: AUTH_METHOD_SSO_PKCE,
            CONF_SSO_ISSUER: ISSUER,
            CONF_SSO_SUBJECT: SUBJECT,
            CONF_ACCESS_TOKEN: "old-access",
            CONF_REFRESH_TOKEN: "old-refresh",
            CONF_EXPIRES_AT: 1.0,
            **data,
        },
        options={"enable_fence_controls": True},
    )


async def _start_sso_flow(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["sso_pkce", "password"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "sso_pkce"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sso_pkce"
    return result


async def _start_sso_reauth(hass, entry):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_sso_pkce"
    return result


async def test_sso_sign_in_creates_entry_bound_to_verified_identity(hass, signing_key):
    form = await _start_sso_flow(hass)
    page = _page(form)
    assert page["client_id"] == DEFAULT_CLIENT_ID
    assert page["redirect_uri"] == REDIRECT_URI
    assert page["code_challenge_method"] == "S256"
    client = _client(signing_key, page)

    with patch("custom_components.halo_collar.config_flow._client", return_value=client) as factory:
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], _callback(page, **{CONF_NAME: "Synthetic Halo"})
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Synthetic Halo"
    assert result["result"].unique_id == UNIQUE_ID
    assert result["data"] == {
        CONF_AUTH_METHOD: AUTH_METHOD_SSO_PKCE,
        CONF_SSO_ISSUER: ISSUER,
        CONF_SSO_SUBJECT: SUBJECT,
        **NEW_TOKENS,
        CONF_EMAIL: "owner@example.com",
    }
    factory.assert_called_once_with(hass, DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
    exchange = client.async_exchange_authorization_code.await_args
    assert exchange.args == ("one-time-code",)
    assert exchange.kwargs["redirect_uri"] == REDIRECT_URI
    verifier = exchange.kwargs["code_verifier"]
    assert pkce_challenge(verifier) == page["code_challenge"]
    saved = json.dumps(result["data"])
    for secret in (page["state"], page["nonce"], verifier, "one-time-code"):
        assert secret not in saved


@pytest.mark.parametrize("claims", [{"email_verified": False}, {"email": None}])
async def test_sso_sign_in_saves_only_a_verified_email(hass, signing_key, claims):
    form = await _start_sso_flow(hass)
    page = _page(form)

    with patch(
        "custom_components.halo_collar.config_flow._client",
        return_value=_client(signing_key, page, **claims),
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_EMAIL not in result["data"]


@pytest.mark.parametrize(
    ("callback", "error"),
    [
        ({"state": "another-sign-in"}, "callback_state_mismatch"),
        ({CONF_CALLBACK_URL: "https://auth.halocollar.com/?code=c"}, "invalid_callback"),
        ({CONF_CALLBACK_URL: "not a callback"}, "invalid_callback"),
    ],
)
async def test_bad_paste_keeps_the_same_sign_in_page(hass, callback, error):
    form = await _start_sso_flow(hass)
    page = _page(form)

    with patch("custom_components.halo_collar.config_flow._client") as factory:
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], _callback(page, **callback)
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert _page(result) == page
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ({"exchange_error": HaloAuthError("invalid_grant")}, "sso_code_rejected"),
        ({"exchange_error": HaloApiError("unreachable")}, "cannot_connect"),
        ({"jwks_error": HaloApiError("untrusted keys")}, "cannot_connect"),
        ({"nonce": "replayed-nonce"}, "sso_identity_invalid"),
        ({"aud": "another-client"}, "sso_identity_invalid"),
    ],
)
async def test_failed_sign_in_saves_nothing_and_issues_a_new_page(
    hass, signing_key, failure, error
):
    form = await _start_sso_flow(hass)
    page = _page(form)

    with patch(
        "custom_components.halo_collar.config_flow._client",
        return_value=_client(signing_key, page, **failure),
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert hass.config_entries.async_entries(DOMAIN) == []
    new_page = _page(result)
    for field in ("state", "nonce", "code_challenge"):
        assert new_page[field] != page[field]

    with patch("custom_components.halo_collar.config_flow._client") as factory:
        replay = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
    assert replay["errors"] == {"base": "callback_state_mismatch"}
    factory.assert_not_called()


async def test_sso_sign_in_aborts_for_an_account_already_configured(hass, signing_key):
    _sso_entry().add_to_hass(hass)
    form = await _start_sso_flow(hass)
    page = _page(form)

    with patch(
        "custom_components.halo_collar.config_flow._client",
        return_value=_client(signing_key, page),
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize(
    ("verified", "unique_id", "saved_email", "created"),
    [
        (True, "owner@example.com", "owner@example.com", False),
        (True, None, " Owner@Example.COM ", False),
        (True, "other@example.com", "other@example.com", True),
        (False, "owner@example.com", "owner@example.com", True),
    ],
)
async def test_verified_email_of_a_password_entry_blocks_a_duplicate(
    hass, signing_key, verified, unique_id, saved_email, created
):
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        data={CONF_EMAIL: saved_email, CONF_REFRESH_TOKEN: "r"},
    ).add_to_hass(hass)
    form = await _start_sso_flow(hass)
    page = _page(form)

    with patch(
        "custom_components.halo_collar.config_flow._client",
        return_value=_client(signing_key, page, email_verified=verified),
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))

    if created:
        assert result["type"] is FlowResultType.CREATE_ENTRY
    else:
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1 + created


@pytest.mark.parametrize(
    "oauth",
    [{}, {CONF_CLIENT_ID: DEFAULT_CLIENT_ID, CONF_CLIENT_SECRET: DEFAULT_CLIENT_SECRET}],
)
async def test_sso_reauth_same_account_replaces_only_tokens(hass, signing_key, oauth):
    entry = _sso_entry(**oauth)
    entry.add_to_hass(hass)
    original = dict(entry.data)
    form = await _start_sso_reauth(hass, entry)
    page = _page(form)
    client = _client(signing_key, page, email="changed@example.com")

    with (
        patch("custom_components.halo_collar.config_flow._client", return_value=client) as factory,
        patch.object(hass.config_entries, "async_reload", return_value=True) as reload_entry,
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {**original, **NEW_TOKENS}
    assert entry.unique_id == UNIQUE_ID
    assert entry.options == {"enable_fence_controls": True}
    factory.assert_called_once_with(hass, DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
    reload_entry.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize("claims", [{"sub": "another-subject"}, {"sub": SUBJECT.upper()}])
async def test_sso_reauth_rejects_a_different_account(hass, signing_key, claims):
    entry = _sso_entry()
    entry.add_to_hass(hass)
    before = (dict(entry.data), dict(entry.options), entry.unique_id)
    form = await _start_sso_reauth(hass, entry)
    page = _page(form)

    with (
        patch(
            "custom_components.halo_collar.config_flow._client",
            return_value=_client(signing_key, page, **claims),
        ),
        patch.object(hass.config_entries, "async_reload") as reload_entry,
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "sso_account_mismatch"}
    assert (dict(entry.data), dict(entry.options), entry.unique_id) == before
    reload_entry.assert_not_called()


@pytest.mark.parametrize(
    ("data", "unique_id"),
    [
        ({CONF_SSO_SUBJECT: None}, UNIQUE_ID),
        ({CONF_SSO_SUBJECT: ""}, UNIQUE_ID),
        ({CONF_SSO_ISSUER: 7}, UNIQUE_ID),
        ({CONF_SSO_SUBJECT: "another-subject"}, UNIQUE_ID),
        ({CONF_CLIENT_ID: "another-client"}, UNIQUE_ID),
        ({}, "oidc:another"),
        ({}, None),
    ],
)
async def test_sso_reauth_aborts_an_inconsistent_entry(hass, data, unique_id):
    entry = _sso_entry(**data)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, unique_id=unique_id)
    before = dict(entry.data)

    with patch("custom_components.halo_collar.config_flow._client") as factory:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=entry.data,
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_account_unavailable"
    assert dict(entry.data) == before
    factory.assert_not_called()


@pytest.mark.parametrize("data", [{}, {CONF_EMAIL: "owner@example.com"}])
async def test_reconfigure_is_unavailable_for_an_sso_entry(hass, data):
    entry = _sso_entry(**data)
    entry.add_to_hass(hass)
    before = dict(entry.data)

    with patch("custom_components.halo_collar.config_flow._client") as factory:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_account_unavailable"
    assert dict(entry.data) == before
    factory.assert_not_called()


@pytest.mark.parametrize("change", ["remove", "subject", "client_id", "unique_id", "method"])
async def test_sso_reauth_discards_tokens_if_the_entry_changes_during_sign_in(
    hass, signing_key, change
):
    entry = _sso_entry()
    entry.add_to_hass(hass)
    form = await _start_sso_reauth(hass, entry)
    page = _page(form)
    client = _client(signing_key, page)
    entered = asyncio.Event()
    resume = asyncio.Event()
    token = client.async_exchange_authorization_code.return_value

    async def exchange(*args, **kwargs):
        entered.set()
        await resume.wait()
        return token

    client.async_exchange_authorization_code.side_effect = exchange
    with (
        patch("custom_components.halo_collar.config_flow._client", return_value=client),
        patch.object(hass.config_entries, "async_reload") as reload_entry,
    ):
        task = asyncio.create_task(
            hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        )
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                if change == "remove":
                    await hass.config_entries.async_remove(entry.entry_id)
                elif change == "unique_id":
                    hass.config_entries.async_update_entry(entry, unique_id="oidc:another")
                else:
                    key = {
                        "subject": CONF_SSO_SUBJECT,
                        "client_id": CONF_CLIENT_ID,
                        "method": CONF_AUTH_METHOD,
                    }[change]
                    hass.config_entries.async_update_entry(
                        entry, data={**entry.data, key: "changed"}
                    )
                before = (dict(entry.data), entry.unique_id)
                resume.set()
                result = await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_entry_changed"
    assert (dict(entry.data), entry.unique_id) == before
    reload_entry.assert_not_called()


async def test_diagnostics_redact_the_sso_subject():
    entry = _sso_entry(**{CONF_EMAIL: "owner@example.com"})
    state = HaloState(pets=[], collars=[], subscription={})
    fake_hass = SimpleNamespace(
        data={
            DOMAIN: {
                entry.entry_id: {
                    "coordinator": SimpleNamespace(data=state),
                    "fence_outlines": None,
                }
            }
        }
    )

    diagnostics = await async_get_config_entry_diagnostics(fake_hass, entry)

    data = diagnostics["entry"]["data"]
    assert data[CONF_SSO_SUBJECT] == REDACTED
    assert data[CONF_SSO_ISSUER] == ISSUER
    for key in (CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_EMAIL):
        assert data[key] == REDACTED
    assert SUBJECT not in json.dumps(diagnostics)


RECOVERY_PLACEHOLDERS = {
    "recovery_url": (
        "https://github.com/itsreverence/ha-halo-collar/blob/main/SUPPORT.md#recover-authentication"
    )
}


def _password_entry(*, unique_id="owner@example.com", **data) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Halo Collar",
        unique_id=unique_id,
        data={
            CONF_EMAIL: "owner@example.com",
            CONF_ACCESS_TOKEN: "old-access",
            CONF_REFRESH_TOKEN: "old-refresh",
            CONF_EXPIRES_AT: 1.0,
            CONF_CLIENT_ID: DEFAULT_CLIENT_ID,
            CONF_CLIENT_SECRET: DEFAULT_CLIENT_SECRET,
            "unrelated_setting": "preserved",
            **data,
        },
        options={"enable_fence_controls": True},
    )


async def _start_legacy_browser_reauth(hass, entry):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "reauth"
    assert result["menu_options"] == ["reauth_browser", "reauth_confirm"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "reauth_browser"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_browser"
    return result


@pytest.mark.parametrize(
    ("extra_data", "unique_id", "expected_oauth", "expected_client"),
    [
        (
            {},
            "owner@example.com",
            {},
            (DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET),
        ),
        (
            {CONF_EMAIL: " Owner@Example.COM "},
            None,
            {},
            (DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET),
        ),
        (
            {CONF_CLIENT_ID: "custom-client", CONF_CLIENT_SECRET: DEFAULT_CLIENT_SECRET},
            "owner@example.com",
            {CONF_CLIENT_ID: "custom-client"},
            ("custom-client", DEFAULT_CLIENT_SECRET),
        ),
    ],
    ids=["default-oauth-stripped", "padded-email-no-uid", "custom-client-preserved"],
)
async def test_legacy_password_entry_reauth_browser_updates_tokens_and_preserves_identity(
    hass, signing_key, extra_data, unique_id, expected_oauth, expected_client
):
    entry = _password_entry(unique_id=unique_id, **extra_data)
    entry.add_to_hass(hass)
    expected_email = entry.data[CONF_EMAIL]
    form = await _start_legacy_browser_reauth(hass, entry)
    page = _page(form)
    assert page["client_id"] == expected_client[0]
    client = _client(signing_key, page, aud=expected_client[0], email=" Owner@Example.com ")

    with (
        patch("custom_components.halo_collar.config_flow._client", return_value=client) as factory,
        patch.object(hass.config_entries, "async_reload", return_value=True) as reload_entry,
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {
        CONF_EMAIL: expected_email,
        **NEW_TOKENS,
        "unrelated_setting": "preserved",
        **expected_oauth,
    }
    assert CONF_AUTH_METHOD not in entry.data
    assert CONF_SSO_ISSUER not in entry.data
    assert CONF_SSO_SUBJECT not in entry.data
    assert entry.unique_id == unique_id
    assert entry.options == {"enable_fence_controls": True}
    factory.assert_called_once_with(hass, *expected_client)
    reload_entry.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "other@example.com", "email_verified": True},
        {"email": "owner@example.com", "email_verified": False},
        {"email": None, "email_verified": True},
    ],
    ids=["different-email", "unverified-email", "missing-email"],
)
async def test_legacy_reauth_browser_rejects_mismatched_or_unverified_email(
    hass, signing_key, claims
):
    entry = _password_entry()
    entry.add_to_hass(hass)
    before = (dict(entry.data), dict(entry.options), entry.unique_id)
    form = await _start_legacy_browser_reauth(hass, entry)
    page = _page(form)

    with (
        patch(
            "custom_components.halo_collar.config_flow._client",
            return_value=_client(signing_key, page, **claims),
        ),
        patch.object(hass.config_entries, "async_reload") as reload_entry,
    ):
        result = await hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_browser"
    assert result["errors"] == {"base": "sso_account_mismatch"}
    assert (dict(entry.data), dict(entry.options), entry.unique_id) == before
    reload_entry.assert_not_called()
    assert _page(result)["state"] != page["state"]


@pytest.mark.parametrize("change", ["remove", "email", "unique_id", "client_id", "client_secret"])
async def test_legacy_reauth_browser_discards_tokens_if_entry_changes_during_sign_in(
    hass, signing_key, change
):
    entry = _password_entry()
    entry.add_to_hass(hass)
    form = await _start_legacy_browser_reauth(hass, entry)
    page = _page(form)
    client = _client(signing_key, page)
    entered = asyncio.Event()
    resume = asyncio.Event()
    token = client.async_exchange_authorization_code.return_value

    async def exchange(*args, **kwargs):
        entered.set()
        await resume.wait()
        return token

    client.async_exchange_authorization_code.side_effect = exchange
    with (
        patch("custom_components.halo_collar.config_flow._client", return_value=client),
        patch.object(hass.config_entries, "async_reload") as reload_entry,
    ):
        task = asyncio.create_task(
            hass.config_entries.flow.async_configure(form["flow_id"], _callback(page))
        )
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                if change == "remove":
                    await hass.config_entries.async_remove(entry.entry_id)
                elif change == "unique_id":
                    hass.config_entries.async_update_entry(entry, unique_id=None)
                else:
                    hass.config_entries.async_update_entry(
                        entry, data={**entry.data, change: "changed"}
                    )
                before = (dict(entry.data), entry.unique_id)
                resume.set()
                result = await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_entry_changed"
    assert result["description_placeholders"] == RECOVERY_PLACEHOLDERS
    assert (dict(entry.data), entry.unique_id) == before
    reload_entry.assert_not_called()


@pytest.mark.parametrize("email", [None, "", "other@example.com"])
async def test_legacy_reauth_aborts_broken_entry_before_showing_menu(hass, email):
    entry = _password_entry()
    entry.add_to_hass(hass)
    data = {**entry.data, CONF_EMAIL: email}
    if email is None:
        del data[CONF_EMAIL]
    hass.config_entries.async_update_entry(entry, data=data)

    with patch("custom_components.halo_collar.config_flow._client") as factory:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=entry.data,
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_account_unavailable"
    assert result["description_placeholders"] == RECOVERY_PLACEHOLDERS
    factory.assert_not_called()
