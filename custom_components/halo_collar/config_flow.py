from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import async_request_reload, oauth_client_settings
from .api import HaloApiClient, HaloApiError, HaloAuthError, HaloCaptchaRequiredError
from .const import (
    AUTH_METHOD_SSO_PKCE,
    CONF_ACCESS_TOKEN,
    CONF_ALLOW_FENCE_DISABLE,
    CONF_AUTH_METHOD,
    CONF_CALLBACK_URL,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONFIRM_RECALL_REGISTRATION,
    CONF_EMAIL,
    CONF_ENABLE_FENCE_CONTROLS,
    CONF_ENABLE_FENCE_OUTLINES,
    CONF_ENABLE_FIND_COLLAR,
    CONF_ENABLE_RECALL_WHISTLE,
    CONF_EXPIRES_AT,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONF_SSO_ISSUER,
    CONF_SSO_SUBJECT,
    CONF_STALE_AFTER,
    DEFAULT_ALLOW_FENCE_DISABLE,
    DEFAULT_API_BASE,
    DEFAULT_AUTH_BASE,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_ENABLE_FENCE_CONTROLS,
    DEFAULT_ENABLE_FENCE_OUTLINES,
    DEFAULT_ENABLE_FIND_COLLAR,
    DEFAULT_ENABLE_RECALL_WHISTLE,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DEFAULT_STALE_AFTER_SECONDS,
    DEFAULT_TOKEN_SCOPE,
    DOMAIN,
    MAX_SCAN_INTERVAL_SECONDS,
    MAX_STALE_AFTER_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
    MIN_STALE_AFTER_SECONDS,
)
from .controls import HaloControlError, live_runtime_check
from .oidc import (
    REDIRECT_URI,
    AuthorizationRequest,
    HaloOidcError,
    VerifiedOidcIdentity,
    create_authorization_request,
    parse_callback_url,
    sso_unique_id,
    verify_id_token,
)
from .recall import Registered, registration_state_name
from .recall_runtime import recall_owner_for

_ACCOUNT_RECOVERY_URL = (
    "https://github.com/itsreverence/ha-halo-collar/blob/main/SUPPORT.md#recover-authentication"
)
_OAUTH_FIELDS = (CONF_CLIENT_ID, CONF_CLIENT_SECRET)
_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _client(hass, client_id: str, client_secret: str) -> HaloApiClient:
    return HaloApiClient(
        session=async_get_clientsession(hass),
        access_token="",
        refresh_token="",
        expires_at=0,
        client_id=client_id,
        client_secret=client_secret,
        api_base=DEFAULT_API_BASE,
        auth_base=DEFAULT_AUTH_BASE,
    )


def _oauth_overrides(values: Mapping[str, Any]) -> dict[str, str]:
    """Return only the OAuth client fields that differ from the built-in values."""
    client_id, client_secret = oauth_client_settings(values)
    overrides = {}
    if client_id != DEFAULT_CLIENT_ID:
        overrides[CONF_CLIENT_ID] = client_id
    if client_secret != DEFAULT_CLIENT_SECRET:
        overrides[CONF_CLIENT_SECRET] = client_secret
    return overrides


def _reauth_context(entry: config_entries.ConfigEntry) -> tuple[str, str | None, str, str] | None:
    email = entry.data.get(CONF_EMAIL)
    if not isinstance(email, str) or not email.strip():
        return None
    unique_id = entry.unique_id
    if unique_id is not None and unique_id.strip().lower() != email.strip().lower():
        return None
    return (email, unique_id, *oauth_client_settings(entry.data))


def _sso_reauth_context(entry: config_entries.ConfigEntry) -> tuple[str, str, str, str, str] | None:
    issuer = entry.data.get(CONF_SSO_ISSUER)
    subject = entry.data.get(CONF_SSO_SUBJECT)
    client_id, client_secret = oauth_client_settings(entry.data)
    if (
        entry.data.get(CONF_AUTH_METHOD) != AUTH_METHOD_SSO_PKCE
        or not isinstance(issuer, str)
        or not isinstance(subject, str)
        or not subject
        or entry.unique_id != sso_unique_id(issuer, client_id, subject)
    ):
        return None
    return (
        issuer,
        subject,
        entry.unique_id,
        client_id,
        client_secret,
    )


class HaloCollarConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    _sso_request: AuthorizationRequest | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> HaloCollarOptionsFlow:
        return HaloCollarOptionsFlow()

    async def _async_validate(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Sign in with the given credentials and return the entry data to save."""
        client = _client(self.hass, *oauth_client_settings(user_input))
        email = user_input[CONF_EMAIL].strip().lower()
        await client.async_login(
            email,
            user_input[CONF_PASSWORD],
            scope=DEFAULT_TOKEN_SCOPE,
        )
        snapshot = client.token_snapshot
        return {
            CONF_EMAIL: email,
            CONF_ACCESS_TOKEN: snapshot["access_token"],
            CONF_REFRESH_TOKEN: snapshot["refresh_token"],
            CONF_EXPIRES_AT: snapshot["expires_at"],
            **_oauth_overrides(user_input),
        }

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        return self.async_show_menu(step_id="user", menu_options=["sso_pkce", "password"])

    async def async_step_password(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_EMAIL].strip().lower())
            self._abort_if_unique_id_configured()
            try:
                data = await self._async_validate(user_input)
            except HaloCaptchaRequiredError:
                errors["base"] = "captcha_required"
            except HaloAuthError:
                errors["base"] = "invalid_auth"
            except HaloApiError:
                errors["base"] = "cannot_connect"
            else:
                title = user_input.get(CONF_NAME) or "Halo Collar"
                return self.async_create_entry(title=title, data=data)

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
                vol.Optional(CONF_NAME, default="Halo Collar"): str,
                vol.Optional(CONF_CLIENT_ID, default=DEFAULT_CLIENT_ID): str,
                vol.Optional(CONF_CLIENT_SECRET, default=DEFAULT_CLIENT_SECRET): str,
            }
        )
        if user_input is not None:
            suggested = {
                key: user_input[key]
                for key in (CONF_EMAIL, CONF_NAME, CONF_CLIENT_ID, CONF_CLIENT_SECRET)
                if key in user_input
            }
            schema = self.add_suggested_values_to_schema(schema, suggested)
        return self.async_show_form(
            step_id="password",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_sso_pkce(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                identity, tokens = await self._async_sso_sign_in(
                    user_input[CONF_CALLBACK_URL], DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET
                )
            except HaloOidcError as err:
                errors["base"] = err.reason
            else:
                await self.async_set_unique_id(identity.unique_id)
                self._abort_if_unique_id_configured()
                email = identity.verified_email
                if email is not None and self._has_password_entry(email):
                    return self.async_abort(reason="already_configured")
                data = {
                    CONF_AUTH_METHOD: AUTH_METHOD_SSO_PKCE,
                    CONF_SSO_ISSUER: identity.issuer,
                    CONF_SSO_SUBJECT: identity.subject,
                    **tokens,
                }
                if email is not None:
                    data[CONF_EMAIL] = email
                title = user_input.get(CONF_NAME) or "Halo Collar"
                return self.async_create_entry(title=title, data=data)

        return self._show_sso_form(
            "sso_pkce",
            DEFAULT_CLIENT_ID,
            errors,
            {vol.Optional(CONF_NAME, default="Halo Collar"): str},
        )

    def _has_password_entry(self, email: str) -> bool:
        return any(
            isinstance(saved, str) and saved.strip().lower() == email
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data.get(CONF_AUTH_METHOD) != AUTH_METHOD_SSO_PKCE
            for saved in (entry.unique_id, entry.data.get(CONF_EMAIL))
        )

    def _show_sso_form(
        self,
        step_id: str,
        client_id: str,
        errors: dict[str, str],
        extra_fields: dict[Any, Any],
    ):
        if self._sso_request is None:
            self._sso_request = create_authorization_request(
                auth_base=DEFAULT_AUTH_BASE, client_id=client_id, scope=DEFAULT_TOKEN_SCOPE
            )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(CONF_CALLBACK_URL): str, **extra_fields}),
            errors=errors,
            description_placeholders={"authorize_url": self._sso_request.authorize_url},
        )

    async def _async_sso_sign_in(
        self, callback_url: str, client_id: str, client_secret: str
    ) -> tuple[VerifiedOidcIdentity, dict[str, Any]]:
        """Redeem one pasted callback and verify who signed in. Raises HaloOidcError."""
        request = self._sso_request
        if request is None:
            raise HaloOidcError("callback_state_mismatch")
        code = parse_callback_url(callback_url, request)
        # Each sign-in page is redeemed at most once. The next form shows a new page.
        self._sso_request = None
        client = _client(self.hass, client_id, client_secret)
        try:
            id_token = await client.async_exchange_authorization_code(
                code, redirect_uri=REDIRECT_URI, code_verifier=request.code_verifier
            )
            jwks = await client.async_fetch_oidc_jwks()
        except HaloAuthError:
            raise HaloOidcError("sso_code_rejected") from None
        except HaloApiError:
            raise HaloOidcError("cannot_connect") from None
        identity = verify_id_token(
            id_token,
            jwks=jwks,
            client_id=client_id,
            expected_nonce=request.nonce,
            issuer=DEFAULT_AUTH_BASE,
        )
        snapshot = client.token_snapshot
        return identity, {
            CONF_ACCESS_TOKEN: snapshot["access_token"],
            CONF_REFRESH_TOKEN: snapshot["refresh_token"],
            CONF_EXPIRES_AT: snapshot["expires_at"],
        }

    async def async_step_reauth(self, entry_data: Mapping[str, Any]):
        if entry_data.get(CONF_AUTH_METHOD) == AUTH_METHOD_SSO_PKCE:
            return await self.async_step_reauth_sso_pkce()
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None or _reauth_context(entry) is None:
            return self.async_abort(
                reason="reauth_account_unavailable",
                description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
            )
        return self.async_show_menu(
            step_id="reauth", menu_options=["reauth_browser", "reauth_confirm"]
        )

    async def async_step_reauth_browser(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None or (login_context := _reauth_context(entry)) is None:
            return self.async_abort(
                reason="reauth_account_unavailable",
                description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
            )
        saved_email, _, client_id, client_secret = login_context
        expected_email = saved_email.strip().lower()
        if user_input is not None:
            try:
                identity, tokens = await self._async_sso_sign_in(
                    user_input[CONF_CALLBACK_URL], client_id, client_secret
                )
            except HaloOidcError as err:
                errors["base"] = err.reason
            else:
                if identity.verified_email is None or identity.verified_email != expected_email:
                    errors["base"] = "sso_account_mismatch"
                else:
                    current = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                    if current is None or _reauth_context(current) != login_context:
                        return self.async_abort(
                            reason="reauth_entry_changed",
                            description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
                        )
                    kept = {
                        key: value
                        for key, value in current.data.items()
                        if key not in _OAUTH_FIELDS
                    }
                    oauth = _oauth_overrides(
                        {CONF_CLIENT_ID: client_id, CONF_CLIENT_SECRET: client_secret}
                    )
                    self.hass.config_entries.async_update_entry(
                        current, data={**kept, **tokens, **oauth}
                    )
                    async_request_reload(self.hass, current)
                    return self.async_abort(reason="reauth_successful")

        return self._show_sso_form("reauth_browser", client_id, errors, {})

    async def async_step_reauth_sso_pkce(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None or (account := _sso_reauth_context(entry)) is None:
            return self.async_abort(
                reason="reauth_account_unavailable",
                description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
            )
        issuer, subject, unique_id, client_id, client_secret = account
        if user_input is not None:
            try:
                identity, tokens = await self._async_sso_sign_in(
                    user_input[CONF_CALLBACK_URL], client_id, client_secret
                )
            except HaloOidcError as err:
                errors["base"] = err.reason
            else:
                if (identity.issuer, identity.subject, identity.unique_id) != (
                    issuer,
                    subject,
                    unique_id,
                ):
                    errors["base"] = "sso_account_mismatch"
                else:
                    current = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                    if current is None or _sso_reauth_context(current) != account:
                        return self.async_abort(
                            reason="reauth_entry_changed",
                            description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
                        )
                    self.hass.config_entries.async_update_entry(
                        current, data={**current.data, **tokens}
                    )
                    async_request_reload(self.hass, current)
                    return self.async_abort(reason="reauth_successful")

        return self._show_sso_form("reauth_sso_pkce", client_id, errors, {})

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        return await self._async_step_saved_account(user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        return await self._async_step_saved_account(user_input)

    async def _async_step_saved_account(self, user_input: dict[str, Any] | None):
        """Sign in again as the saved account. Reconfigure can also change the OAuth client."""
        errors: dict[str, str] = {}
        reconfigure = self.source == config_entries.SOURCE_RECONFIGURE
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None or (login_context := _reauth_context(entry)) is None:
            return self.async_abort(
                reason=f"{self.source}_account_unavailable",
                description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
            )
        saved_email, _, client_id, client_secret = login_context
        email = saved_email.strip().lower()
        oauth = {CONF_CLIENT_ID: client_id, CONF_CLIENT_SECRET: client_secret}
        if user_input is not None:
            if reconfigure:
                oauth = {key: user_input[key] for key in _OAUTH_FIELDS if key in user_input}
            if user_input[CONF_EMAIL].strip().lower() != email:
                errors[CONF_EMAIL] = "account_mismatch"
            else:
                try:
                    data = await self._async_validate(
                        {CONF_EMAIL: email, CONF_PASSWORD: user_input[CONF_PASSWORD], **oauth}
                    )
                except HaloCaptchaRequiredError:
                    errors["base"] = "captcha_required"
                except HaloAuthError:
                    errors["base"] = "invalid_auth"
                except HaloApiError:
                    errors["base"] = "cannot_connect"
                else:
                    current = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                    if current is None or _reauth_context(current) != login_context:
                        return self.async_abort(
                            reason=f"{self.source}_entry_changed",
                            description_placeholders={"recovery_url": _ACCOUNT_RECOVERY_URL},
                        )
                    kept = {
                        key: value
                        for key, value in current.data.items()
                        if key not in _OAUTH_FIELDS
                    }
                    self.hass.config_entries.async_update_entry(current, data={**kept, **data})
                    async_request_reload(self.hass, current)
                    return self.async_abort(reason=f"{self.source}_successful")

        fields = {
            vol.Required(CONF_EMAIL, default=saved_email): str,
            vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
        }
        if not reconfigure:
            return self.async_show_form(
                step_id="reauth_confirm", data_schema=vol.Schema(fields), errors=errors
            )
        # Suggested values, unlike defaults, let a cleared field return to the built-in value.
        fields[vol.Optional(CONF_CLIENT_ID)] = str
        fields[vol.Optional(CONF_CLIENT_SECRET)] = str
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), oauth),
            errors=errors,
        )


_REGISTRATION_ERRORS = {
    "unavailable": "recall_storage_unavailable",
    "unregistered": "registration_failed",
    "pending": "registration_uncertain",
    "uncertain": "registration_uncertain",
}


class HaloCollarOptionsFlow(config_entries.OptionsFlow):
    _options: dict[str, Any]

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            if not user_input.get(CONF_ENABLE_FENCE_CONTROLS):
                user_input[CONF_ALLOW_FENCE_DISABLE] = False
            if user_input.get(CONF_ENABLE_RECALL_WHISTLE):
                recall = recall_owner_for(self.hass, self.config_entry)
                await recall.async_load()
                if not isinstance(recall.registration, Registered):
                    self._options = user_input
                    return await self.async_step_recall_registration()
            return self.async_create_entry(title="", data=user_input)

        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SECONDS),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL_SECONDS, max=MAX_SCAN_INTERVAL_SECONDS),
                    ),
                    vol.Required(
                        CONF_STALE_AFTER,
                        default=options.get(CONF_STALE_AFTER, DEFAULT_STALE_AFTER_SECONDS),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_STALE_AFTER_SECONDS, max=MAX_STALE_AFTER_SECONDS),
                    ),
                    vol.Required(
                        CONF_ENABLE_FENCE_CONTROLS,
                        default=options.get(
                            CONF_ENABLE_FENCE_CONTROLS, DEFAULT_ENABLE_FENCE_CONTROLS
                        ),
                    ): bool,
                    vol.Required(
                        CONF_ENABLE_FIND_COLLAR,
                        default=options.get(CONF_ENABLE_FIND_COLLAR, DEFAULT_ENABLE_FIND_COLLAR),
                    ): bool,
                    vol.Required(
                        CONF_ALLOW_FENCE_DISABLE,
                        default=options.get(CONF_ALLOW_FENCE_DISABLE, DEFAULT_ALLOW_FENCE_DISABLE),
                    ): bool,
                    vol.Required(
                        CONF_ENABLE_RECALL_WHISTLE,
                        default=options.get(
                            CONF_ENABLE_RECALL_WHISTLE, DEFAULT_ENABLE_RECALL_WHISTLE
                        ),
                    ): bool,
                    vol.Required(
                        CONF_ENABLE_FENCE_OUTLINES,
                        default=options.get(
                            CONF_ENABLE_FENCE_OUTLINES, DEFAULT_ENABLE_FENCE_OUTLINES
                        ),
                    ): bool,
                }
            ),
        )

    async def async_step_recall_registration(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_CONFIRM_RECALL_REGISTRATION):
                errors["base"] = "registration_not_confirmed"
            elif (error := await self._async_register_recall()) is not None:
                errors["base"] = error
            else:
                return self.async_create_entry(title="", data=self._options)
        return self.async_show_form(
            step_id="recall_registration",
            data_schema=vol.Schema(
                {vol.Required(CONF_CONFIRM_RECALL_REGISTRATION, default=False): bool}
            ),
            errors=errors,
        )

    async def _async_register_recall(self) -> str | None:
        entry = self.config_entry
        runtime = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if runtime is None:
            return "integration_not_loaded"
        recall = recall_owner_for(self.hass, entry)
        try:
            await recall.async_register(
                client=runtime["client"],
                version_string=HA_VERSION,
                is_current=live_runtime_check(self.hass.data[DOMAIN], entry.entry_id),
            )
        except (HaloApiError, HaloControlError):
            return _REGISTRATION_ERRORS[registration_state_name(recall.registration)]
        return None
