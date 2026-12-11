from __future__ import annotations

import asyncio
import json
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.halo_collar import api as halo_api
from custom_components.halo_collar.api import (
    HaloApiClient,
    HaloApiError,
    HaloAuthError,
    HaloCaptchaRequiredError,
    HaloCollarNotFound,
    HaloWriteOutcomeUnknown,
)


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload
        self.released = False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return str(self._payload)

    def release(self):
        self.released = True


class FakeSession:
    def __init__(self, token_status=200, *, expires_in=3600):
        self.posts = []
        self.post_redirects = []
        self.gets = []
        self.get_redirects = []
        self.puts = []
        self.put_redirects = []
        self._token_status = token_status
        self.expires_in = expires_in

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.post_redirects.append(allow_redirects)
        self.posts.append((url, data, headers))
        if self._token_status >= 400:
            return FakeResponse(self._token_status, {"error": "invalid_grant"})
        return FakeResponse(
            200,
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": self.expires_in,
            },
        )

    async def get(self, url, headers=None, allow_redirects=True):
        self.get_redirects.append(allow_redirects)
        self.gets.append((url, headers))
        if url.endswith("/pet/my"):
            return FakeResponse(200, [{"id": "pet1"}])
        if url.endswith("/collar/my"):
            return FakeResponse(200, [{"id": "collar1", "telemetry": {}}])
        if url.endswith("/subscription/my"):
            return FakeResponse(200, {"accessLevel": "basic"})
        if url.endswith("/system/server-date-time"):
            return FakeResponse(200, "2026-07-06T00:32:03Z")
        if url.endswith("/walk/my?page=1&pageSize=30"):
            return FakeResponse(200, {"results": []})
        return FakeResponse(404, {})

    async def put(self, url, json=None, headers=None, allow_redirects=True):
        assert json is not None
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        enabled = json["modePatch"]["fencesOn"]
        return FakeResponse(
            200,
            {
                "desiredMode": {"fencesOn": enabled},
                "telemetry": {"mode": {"fencesOn": enabled}},
            },
        )


class MinimumClientVersionSession(FakeSession):
    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        client_header = headers["Halo-Client"]
        version = client_header.split("version=", 1)[1].split("&", 1)[0]
        parts = tuple(int(part) for part in version.split("."))
        provided = (*parts, *(0 for _ in range(4 - len(parts))))
        if provided < (2, 16, 0, 605):
            self.gets.append((url, headers))
            return JsonTextResponse(
                400,
                {
                    "details": {
                        "minimalSupportedVersion": "2.16.0.605",
                        "providedVersion": ".".join(str(part) for part in provided),
                    },
                    "errorCode": 3003,
                    "message": "The provided client's version is not supported",
                },
            )
        return await super().get(url, headers=headers, allow_redirects=allow_redirects)


class JsonTextResponse(FakeResponse):
    async def text(self):
        return json.dumps(self._payload)


class ObservedVersionFloorSession(FakeSession):
    def __init__(self):
        super().__init__()
        # Sanitized protocol fields captured from GET /pet/my on 2026-10-02 UTC.
        # No credentials were sent; account data and provider prose are omitted.
        self.rejection = json.loads(
            (Path(__file__).parent / "fixtures/minimum_client_version_error.json").read_text()
        )
        self.versions = []

    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        version = headers["Halo-Client"].split("version=", 1)[1].split("&", 1)[0]
        self.versions.append(version)
        if version == "2.13.0":
            self.gets.append((url, headers))
            self.get_redirects.append(allow_redirects)
            return JsonTextResponse(400, self.rejection)
        assert version == "2.13.0.594"
        return await super().get(url, headers=headers, allow_redirects=allow_redirects)


@pytest.mark.asyncio
async def test_fetch_state_recovers_from_observed_version_error(monkeypatch):
    # Keep exercising recovery even if the bundled default later rises above the floor.
    monkeypatch.setattr(halo_api, "HALO_ANDROID_CLIENT_VERSION", "2.13.0")
    session = ObservedVersionFloorSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet1"}]
    assert session.versions == ["2.13.0"] + ["2.13.0.594"] * 5
    assert session.get_redirects == [False] * 6
    assert session.posts == []
    assert session.puts == []


class FutureMinimumClientVersionSession(FakeSession):
    def __init__(self, minimum_version="2.20.0.100", *, error_code=3003, reject_attempts=1):
        super().__init__()
        self.minimum_version = minimum_version
        self.error_code = error_code
        self.reject_attempts = reject_attempts
        self.versions = []

    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        client_header = headers["Halo-Client"]
        version = client_header.split("version=", 1)[1].split("&", 1)[0]
        self.versions.append(version)
        self.get_redirects.append(allow_redirects)
        self.gets.append((url, headers))
        if url.endswith("/pet/my") and len(self.versions) <= self.reject_attempts:
            return JsonTextResponse(
                400,
                {
                    "details": {
                        "minimalSupportedVersion": self.minimum_version,
                        "providedVersion": version,
                    },
                    "errorCode": self.error_code,
                    "message": "The provided client's version is not supported",
                },
            )
        return await FakeSession.get(self, url, headers=headers, allow_redirects=allow_redirects)


class ConcurrentFutureMinimumClientVersionSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.initial_requests = 0
        self.initial_request_barrier = asyncio.Event()
        self.versions = []

    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        version = headers["Halo-Client"].split("version=", 1)[1].split("&", 1)[0]
        self.versions.append((url, version))
        if version == "2.19.0":
            self.initial_requests += 1
            if self.initial_requests == 2:
                self.initial_request_barrier.set()
            await self.initial_request_barrier.wait()
            return JsonTextResponse(
                400,
                {
                    "details": {
                        "minimalSupportedVersion": "2.20.0.100",
                        "providedVersion": version,
                    },
                    "errorCode": 3003,
                },
            )
        return await FakeSession.get(self, url, headers=headers, allow_redirects=allow_redirects)


class UnauthorizedThenVersionFloorSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.pet_attempts = 0
        self.versions = []

    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        version = headers["Halo-Client"].split("version=", 1)[1].split("&", 1)[0]
        self.versions.append(version)
        if url.endswith("/pet/my"):
            self.pet_attempts += 1
            if self.pet_attempts == 1:
                return FakeResponse(401, {"error": "unauthorized"})
            if self.pet_attempts == 2:
                return JsonTextResponse(
                    400,
                    {
                        "details": {
                            "minimalSupportedVersion": "2.20.0.100",
                            "providedVersion": version,
                        },
                        "errorCode": 3003,
                    },
                )
        return await FakeSession.get(self, url, headers=headers, allow_redirects=allow_redirects)


class TokenVersionFloorSession(FakeSession):
    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        return JsonTextResponse(
            400,
            {
                "details": {
                    "minimalSupportedVersion": "2.20.0.100",
                },
                "errorCode": 3003,
            },
        )


@pytest.mark.asyncio
async def test_fetch_state_uses_supported_halo_android_client_version():
    session = MinimumClientVersionSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet1"}]
    assert "version=2.19.0" in session.gets[0][1]["Halo-Client"]


@pytest.mark.asyncio
@pytest.mark.parametrize("minimum_version", ["2.20.0", "2.20.0.100"])
async def test_read_adopts_valid_future_minimum_client_version_once(minimum_version):
    session = FutureMinimumClientVersionSession(minimum_version)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    pets = await client.async_get("/pet/my")

    assert pets == [{"id": "pet1"}]
    assert session.versions[:2] == ["2.19.0", minimum_version]


@pytest.mark.asyncio
async def test_read_retries_future_minimum_client_version_only_once():
    session = FutureMinimumClientVersionSession(reject_attempts=2)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloApiError, match=r"GET /pet/my failed: HTTP 400"):
        await client.async_get("/pet/my")

    assert session.versions == ["2.19.0", "2.20.0.100"]


@pytest.mark.asyncio
async def test_concurrent_reads_share_future_minimum_without_spurious_failure():
    session = ConcurrentFutureMinimumClientVersionSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    pets, collars = await asyncio.gather(
        client.async_get("/pet/my"), client.async_get("/collar/my")
    )

    assert pets == [{"id": "pet1"}]
    assert collars == [{"id": "collar1", "telemetry": {}}]
    assert [version for _url, version in session.versions].count("2.19.0") == 2
    assert [version for _url, version in session.versions].count("2.20.0.100") == 2


@pytest.mark.asyncio
async def test_401_refresh_then_future_minimum_retries_each_recovery_once():
    session = UnauthorizedThenVersionFloorSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    pets = await client.async_get("/pet/my")

    assert pets == [{"id": "pet1"}]
    assert session.pet_attempts == 3
    assert session.versions == ["2.19.0", "2.19.0", "2.20.0.100"]
    assert len(session.posts) == 1


@pytest.mark.asyncio
async def test_token_endpoint_version_floor_fails_closed_without_negotiation():
    session = TokenVersionFloorSession()
    client = _new_client(session)

    with pytest.raises(HaloAuthError, match=r"Token request failed: HTTP 400"):
        await client.async_refresh_token()

    assert len(session.posts) == 1
    assert "version=2.19.0" in session.posts[0][2]["Halo-Client"]
    assert client._client_version == "2.19.0"
    assert session.gets == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("minimum_version", "error_code"),
    [
        ("2.20", 3003),
        ("2.20.0.100.1", 3003),
        ("2.20.0.beta", 3003),
        ("2.20.0.100000", 3003),
        ("2.19.0.0", 3003),
        ("2.18.9.999", 3003),
        ("2.20.0.100", 3004),
        ("2.20.0.100", 3003.0),
        ("2.20.0.100", "3003"),
        ("2.20.0.100", True),
    ],
)
async def test_read_rejects_untrusted_client_version_negotiation(minimum_version, error_code):
    session = FutureMinimumClientVersionSession(minimum_version, error_code=error_code)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloApiError, match=r"GET /pet/my failed: HTTP 400"):
        await client.async_get("/pet/my")

    assert session.versions == ["2.19.0"]


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        '{"errorCode": 3003}',
        '{"errorCode": 3003, "details": []}',
        '{"errorCode": 3003, "details": {"minimalSupportedVersion": 214}}',
        '{"details": {"errorCode": 3003, "minimalSupportedVersion": "2.20.0"}}',
        '{"errorCode": 3004, "details": {"errorCode": 3003, "minimalSupportedVersion": "2.20.0"}}',
    ],
)
def test_client_version_recovery_rejects_invalid_error_envelopes(payload):
    assert halo_api._newer_minimum_client_version(payload, "2.19.0") is None


@pytest.mark.asyncio
async def test_refreshes_expired_token_and_fetches_state():
    session = FakeSession()
    client = HaloApiClient(
        session=session,
        access_token="old",
        refresh_token="refresh",
        expires_at=0,
        client_id="halo.app.android",
        client_secret="secret",
        api_base="https://api.example",
        auth_base="https://auth.example",
    )

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet1"}]
    assert state.collars[0]["id"] == "collar1"
    assert state.subscription["accessLevel"] == "basic"
    assert state.walks == []
    assert session.posts[0][1]["grant_type"] == "refresh_token"
    assert session.gets[0][1]["Authorization"] == "Bearer new-access"
    assert [url for url, _headers in session.gets].count(
        "https://api.example/walk/my?page=1&pageSize=30"
    ) == 1
    assert client.token_snapshot["refresh_token"] == "new-refresh"
    assert client.token_snapshot["expires_at"] > time.time()
    assert session.post_redirects == [False]
    assert session.get_redirects == [False] * 5


@pytest.mark.asyncio
async def test_short_lived_token_refreshes_once_per_five_get_poll(monkeypatch):
    monkeypatch.setattr(halo_api, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    session = FakeSession(expires_in=90)
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet1"}]
    assert len(session.gets) == 5
    assert len(session.posts) == 1
    assert all(headers["Authorization"] == "Bearer new-access" for _, headers in session.gets)


@pytest.mark.asyncio
async def test_token_refresh_boundary_applies_one_skew(monkeypatch):
    issued_at = 1_800_000_000.0
    clock = SimpleNamespace(now=issued_at)
    monkeypatch.setattr(halo_api, "time", SimpleNamespace(time=lambda: clock.now))
    session = FakeSession(expires_in=3600)
    client = _new_client(session)
    await client.async_refresh_token()

    assert client.token_snapshot["expires_at"] == issued_at + 3540
    clock.now = issued_at + 3600 - 60 - 0.001
    assert await client.async_get("/pet/my") == [{"id": "pet1"}]
    assert len(session.posts) == 1

    clock.now = issued_at + 3600 - 60
    assert await client.async_get("/pet/my") == [{"id": "pet1"}]
    assert len(session.posts) == 2


class ConcurrentRefreshSession(FakeSession):
    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        await asyncio.sleep(0)
        return FakeResponse(
            200,
            {
                "access_token": "new-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            },
        )


@pytest.mark.asyncio
async def test_concurrent_expired_reads_share_one_rotating_token_refresh():
    session = ConcurrentRefreshSession()
    client = _new_client(session)
    client._refresh_token = "original-refresh"

    pets, collars = await asyncio.gather(
        client.async_get("/pet/my"),
        client.async_get("/collar/my"),
    )

    assert pets == [{"id": "pet1"}]
    assert collars[0]["id"] == "collar1"
    assert len(session.posts) == 1
    assert client.token_snapshot["refresh_token"] == "rotated-refresh"
    assert all(headers["Authorization"] == "Bearer new-access" for _, headers in session.gets)


class ConcurrentUnauthorizedSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.old_token_gets = 0
        self.old_token_barrier = asyncio.Event()

    async def get(self, url, headers=None, allow_redirects=True):
        assert headers is not None
        self.gets.append((url, headers))
        if headers["Authorization"] == "Bearer old-access":
            self.old_token_gets += 1
            if self.old_token_gets == 2:
                self.old_token_barrier.set()
            await self.old_token_barrier.wait()
            return FakeResponse(401, {"error": "unauthorized"})
        return await super().get(url, headers=headers)


@pytest.mark.asyncio
async def test_concurrent_401_recovery_refreshes_rejected_token_once():
    session = ConcurrentUnauthorizedSession()
    client = _new_client(session)
    client._access_token = "old-access"
    client._refresh_token = "original-refresh"
    client._expires_at = time.time() + 3600

    pets, collars = await asyncio.gather(
        client.async_get("/pet/my"),
        client.async_get("/collar/my"),
    )

    assert pets == [{"id": "pet1"}]
    assert collars[0]["id"] == "collar1"
    assert len(session.posts) == 1
    assert client.token_snapshot["refresh_token"] == "new-refresh"


class FakeWriteTransport:
    def __init__(self, session):
        self.session = session

    @asynccontextmanager
    async def request(self, method, url, *, headers, payload=None, pre_dispatch=None):
        assert method == "PUT"
        if pre_dispatch is not None:
            pre_dispatch()
        response = await self.session.put(url, headers=headers, json=payload, allow_redirects=False)
        try:
            yield response
        finally:
            response.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["find", "fence"])
async def test_missing_write_transport_rejects_before_refresh_or_commitment(operation):
    session = FakeSession()
    client = _new_client(session, write_transport=None)
    committed = Mock()
    with pytest.raises(HaloApiError, match="transport is unavailable"):
        if operation == "find":
            await client.async_find_collar("collar-1", pre_dispatch=committed)
        else:
            await client.async_set_fences_enabled("pet-1", enabled=True, pre_dispatch=committed)
    committed.assert_not_called()
    assert session.posts == []
    assert session.puts == []


@pytest.mark.asyncio
async def test_token_sink_observes_committed_snapshot_and_cannot_mutate_client(monkeypatch):
    monkeypatch.setattr(halo_api, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    snapshots = []

    def commit(snapshot):
        assert client.token_snapshot == snapshot
        snapshots.append(dict(snapshot))
        snapshot["refresh_token"] = "sink-local-change"

    session = FakeSession()
    client = _new_client(session, on_token_update=commit)
    await client.async_refresh_token()

    assert snapshots == [
        {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_at": 1_800_003_540.0,
            "client_id": "halo.app.android",
        }
    ]
    assert client.token_snapshot == snapshots[0]
    assert len(session.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
async def test_token_sink_failure_propagates_without_rollback_or_exchange_replay(error_type):
    failure = error_type("storage update failed")
    committed = Mock(side_effect=failure)
    session = FakeSession()
    client = _new_client(session, on_token_update=committed)

    with pytest.raises(error_type) as caught:
        await client.async_refresh_token()

    assert caught.value is failure
    assert client.token_snapshot["refresh_token"] == "new-refresh"
    committed.assert_called_once_with(client.token_snapshot)
    assert len(session.posts) == 1


@pytest.mark.asyncio
async def test_cancelled_token_response_does_not_commit():
    started = asyncio.Event()

    async def wait_for_cancel():
        started.set()
        await asyncio.Event().wait()

    session = TokenPayloadSession({})
    session.response.text = wait_for_cancel
    committed = Mock()
    client = _new_client(session, on_token_update=committed)
    before = client.token_snapshot
    task = asyncio.create_task(client.async_refresh_token())
    try:
        async with asyncio.timeout(5):
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    committed.assert_not_called()
    assert client.token_snapshot == before
    assert session.response.released
    assert len(session.posts) == 1


def _new_client(session, **kwargs):
    return HaloApiClient(
        session=session,
        write_transport=kwargs.pop("write_transport", FakeWriteTransport(session)),
        access_token="",
        refresh_token="",
        expires_at=0,
        client_id="halo.app.android",
        client_secret="secret",
        api_base="https://api.example",
        auth_base="https://auth.example",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_login_exchanges_credentials_for_tokens():
    session = FakeSession()
    client = _new_client(session)

    await client.async_login("user@example.com", "hunter2", scope="openid offline_access")

    url, data, headers = session.posts[0]
    assert url.endswith("/connect/token")
    assert data["grant_type"] == "password"
    assert data["username"] == "user@example.com"
    assert data["password"] == "hunter2"
    assert headers["Accept"] == "application/json"
    assert "clientId=halo.app.android" in headers["Halo-Client"]
    assert client.token_snapshot["access_token"] == "new-access"
    assert client.token_snapshot["refresh_token"] == "new-refresh"


@pytest.mark.asyncio
async def test_login_raises_auth_error_on_bad_credentials():
    session = FakeSession(token_status=400)
    client = _new_client(session)

    with pytest.raises(HaloAuthError) as excinfo:
        await client.async_login("user@example.com", "wrong", scope="openid")

    assert type(excinfo.value) is HaloAuthError


class CaptchaTokenSession(FakeSession):
    def __init__(self, status: int, payload: object):
        super().__init__(token_status=status)
        self._payload = payload

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.post_redirects.append(allow_redirects)
        self.posts.append((url, data, headers))
        return FakeResponse(self._token_status, self._payload)


@pytest.mark.asyncio
async def test_login_raises_captcha_required_error_and_logs_without_secrets(caplog):
    assert issubclass(HaloCaptchaRequiredError, HaloAuthError)
    session = CaptchaTokenSession(
        400,
        {
            "error": "invalid_grant",
            "error_code": "captcha_token_missing",
            "error_description": "PRIVATE_RESPONSE_BODY_SENTINEL",
        },
    )
    client = _new_client(session)

    with caplog.at_level("WARNING", logger="custom_components.halo_collar.api"):
        with pytest.raises(HaloCaptchaRequiredError, match="CAPTCHA") as excinfo:
            await client.async_login("user@example.com", "hunter2", scope="openid")

    assert "PRIVATE_RESPONSE_BODY_SENTINEL" not in str(excinfo.value)
    assert "hunter2" not in str(excinfo.value)
    assert any(
        "Halo token request requires a CAPTCHA token: HTTP 400" in record.getMessage()
        for record in caplog.records
    )
    for record in caplog.records:
        msg = record.getMessage()
        assert "PRIVATE_RESPONSE_BODY_SENTINEL" not in msg
        assert "hunter2" not in msg
        assert "user@example.com" not in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"error": "invalid_grant"},
        {"error": "invalid_grant", "error_code": "other_error"},
        ["not-a-dict"],
    ],
)
async def test_login_other_400_errors_raise_plain_auth_error(payload):
    session = CaptchaTokenSession(400, payload)
    client = _new_client(session)

    with pytest.raises(HaloAuthError) as excinfo:
        await client.async_login("user@example.com", "wrong", scope="openid")

    assert type(excinfo.value) is HaloAuthError


@pytest.mark.asyncio
async def test_missing_oauth_secret_blocks_login_and_refresh_before_transport():
    session = FakeSession()
    client = _new_client(session)
    client._client_secret = ""

    with pytest.raises(HaloApiError, match="client secret is required"):
        await client.async_login("user@example.com", "password", scope="openid")
    with pytest.raises(HaloApiError, match="client secret is required"):
        await client.async_refresh_token()

    assert session.posts == []


@pytest.mark.asyncio
async def test_empty_fence_target_is_rejected_before_transport():
    session = FakeSession()
    client = _new_client(session)

    with pytest.raises(HaloApiError, match="pet ID is not safe"):
        await client.async_set_fences_enabled("", enabled=True)

    assert session.posts == []
    assert session.puts == []


class MissingAccessTokenSession(FakeSession):
    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        return FakeResponse(200, {"refresh_token": "PRIVATE_TOKEN_PAYLOAD_SENTINEL"})


@pytest.mark.asyncio
async def test_token_success_without_access_token_is_sanitized_auth_error():
    client = _new_client(MissingAccessTokenSession())

    with pytest.raises(HaloAuthError, match="no access_token") as excinfo:
        await client.async_login("user@example.com", "password", scope="openid")

    assert "PRIVATE_TOKEN_PAYLOAD_SENTINEL" not in str(excinfo.value)


class RedirectSession(FakeSession):
    def __init__(self, status: int):
        super().__init__()
        self.status = status

    async def get(self, url, headers=None, allow_redirects=True):
        self.get_redirects.append(allow_redirects)
        self.gets.append((url, headers))
        return FakeResponse(self.status, {"location": "https://redirect.invalid"})

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.post_redirects.append(allow_redirects)
        self.posts.append((url, data, headers))
        return FakeResponse(self.status, {"location": "https://redirect.invalid"})


@pytest.mark.asyncio
async def test_get_and_oauth_redirects_are_rejected_without_following():
    get_session = RedirectSession(307)
    get_client = _new_client(get_session)
    get_client._access_token = "access"
    get_client._expires_at = time.time() + 3600

    with pytest.raises(HaloApiError, match="HTTP 307"):
        await get_client.async_get("/pet/my")

    assert len(get_session.gets) == 1
    assert get_session.get_redirects == [False]

    token_session = RedirectSession(308)
    token_client = _new_client(token_session)
    with pytest.raises(HaloApiError, match="HTTP 308"):
        await token_client.async_login("user@example.com", "password", scope="openid")

    assert len(token_session.posts) == 1
    assert token_session.post_redirects == [False]


class TokenPayloadSession(FakeSession):
    def __init__(self, payload):
        super().__init__()
        self.response = FakeResponse(200, payload)

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.post_redirects.append(allow_redirects)
        self.posts.append((url, data, headers))
        return self.response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": 123, "refresh_token": "new-r", "expires_in": 3600},
        {"access_token": "", "refresh_token": "new-r", "expires_in": 3600},
        {"access_token": "new", "refresh_token": 123, "expires_in": 3600},
        {"access_token": "new", "refresh_token": "", "expires_in": 3600},
        {"access_token": "new", "refresh_token": "new-r"},
        {"access_token": "new", "refresh_token": "new-r", "expires_in": "bad"},
        {"access_token": "new", "refresh_token": "new-r", "expires_in": 0},
        {"access_token": "new", "refresh_token": "new-r", "expires_in": float("inf")},
        {"access_token": "new", "refresh_token": "new-r", "expires_in": 10**1000},
        {"access_token": "new", "refresh_token": "new-r", "expires_in": True},
    ],
)
async def test_malformed_token_success_is_atomic_and_released(payload):
    session = TokenPayloadSession(payload)
    committed = Mock()
    client = _new_client(session, on_token_update=committed)
    client._access_token = "old-access"
    client._refresh_token = "old-refresh"
    client._expires_at = 4_102_444_800.0
    before = client.token_snapshot

    with pytest.raises(HaloApiError):
        await client.async_login("user@example.com", "password", scope="openid")

    assert client.token_snapshot == before
    assert session.response.released is True
    assert session.post_redirects == [False]
    committed.assert_not_called()


class SequencedSession(FakeSession):
    """Session whose GETs walk through a scripted list; the last item repeats."""

    def __init__(self, get_results, token_status=200):
        super().__init__(token_status=token_status)
        self._get_results = list(get_results)

    async def get(self, url, headers=None, allow_redirects=True):
        self.gets.append((url, headers))
        result = self._get_results.pop(0) if len(self._get_results) > 1 else self._get_results[0]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "message"),
    [
        (
            [
                FakeResponse(200, {"id": "not-a-list"}),
                FakeResponse(200, []),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "pet state response was not a list",
        ),
        (
            [
                FakeResponse(200, []),
                FakeResponse(200, {"id": "not-a-list"}),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "collar state response was not a list",
        ),
        (
            [
                FakeResponse(200, [{"id": "pet-1"}, None]),
                FakeResponse(200, []),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "pet state response contained a non-object item",
        ),
        (
            [
                FakeResponse(200, []),
                FakeResponse(200, [{"id": "collar-1"}, "not-an-object"]),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "collar state response contained a non-object item",
        ),
        (
            [
                FakeResponse(200, [{"name": "missing-id"}]),
                FakeResponse(200, []),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "pet state response contained an item without a valid id",
        ),
        (
            [
                FakeResponse(200, []),
                FakeResponse(200, [{"id": 1234}]),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "collar state response contained an item without a valid id",
        ),
        (
            [
                FakeResponse(200, [{"id": "pet-1"}, {"id": "pet-1"}]),
                FakeResponse(200, []),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "pet state response contained duplicate ids",
        ),
        (
            [
                FakeResponse(200, []),
                FakeResponse(200, [{"id": "collar-1"}, {"id": "collar-1"}]),
                FakeResponse(200, {}),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "collar state response contained duplicate ids",
        ),
        (
            [
                FakeResponse(200, []),
                FakeResponse(200, []),
                FakeResponse(200, ["not-an-object"]),
                FakeResponse(200, "2026-07-06T00:32:03Z"),
            ],
            "subscription state response was not an object",
        ),
    ],
)
async def test_fetch_state_rejects_malformed_provider_shapes(responses, message):
    session = SequencedSession(responses)
    client = _new_client(session)

    with pytest.raises(HaloApiError, match=message):
        await client.async_fetch_state()

    assert [url for url, _ in session.gets] == [
        "https://api.example/pet/my",
        "https://api.example/collar/my",
        "https://api.example/subscription/my",
    ]


@pytest.mark.asyncio
async def test_fetch_state_normalizes_malformed_optional_mapping_envelopes():
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1", "collarInfo": "malformed"}]),
            FakeResponse(
                200,
                [
                    {
                        "id": "collar-1",
                        "petInfo": {
                            "id": "pet-1",
                            "location": "malformed",
                            "lastLocation": [],
                            "telemetry": "malformed",
                        },
                        "telemetry": "malformed",
                        "firmware": [],
                        "diagnostics": "malformed",
                        "issues": 123,
                    }
                ],
            ),
            FakeResponse(200, {}),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet-1", "collarInfo": {}}]
    assert state.collars == [
        {
            "id": "collar-1",
            "petInfo": {
                "id": "pet-1",
                "location": {},
                "lastLocation": {},
                "telemetry": {},
            },
            "telemetry": {},
            "firmware": {},
            "diagnostics": {},
            "issues": {},
        }
    ]


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr("custom_components.halo_collar.api.RETRY_BACKOFF_SECONDS", (0.0, 0.0))


@pytest.mark.asyncio
async def test_retries_transient_server_errors_then_succeeds():
    session = SequencedSession(
        [
            FakeResponse(503, {"error": "unavailable"}),
            FakeResponse(429, {"error": "rate limited"}),
            FakeResponse(200, {"ok": True}),
        ]
    )
    client = _new_client(session)

    assert await client.async_get("/pet/my") == {"ok": True}
    assert len(session.gets) == 3


@pytest.mark.asyncio
async def test_raises_api_error_after_exhausting_retries():
    session = SequencedSession([FakeResponse(503, {"error": "unavailable"})])
    client = _new_client(session)

    with pytest.raises(HaloApiError, match="HTTP 503"):
        await client.async_get("/pet/my")
    assert len(session.gets) == 3


@pytest.mark.asyncio
async def test_timeouts_are_wrapped_as_api_errors():
    session = SequencedSession([TimeoutError()])
    client = _new_client(session)

    with pytest.raises(HaloApiError, match=r"^GET /pet/my failed: TimeoutError$"):
        await client.async_get("/pet/my")
    assert len(session.gets) == 3


class StalledGetBodyResponse(FakeResponse):
    async def json(self, content_type=None):
        await asyncio.sleep(60)


@pytest.mark.asyncio
async def test_get_timeout_covers_response_body_and_releases_each_attempt(monkeypatch):
    monkeypatch.setattr(halo_api, "REQUEST_TIMEOUT_SECONDS", 0.01)
    response = StalledGetBodyResponse(200, {})
    session = SequencedSession([response])
    client = _new_client(session)

    with pytest.raises(HaloApiError):
        await client.async_get("/pet/my")

    assert len(session.gets) == 3
    assert response.released is True


@pytest.mark.asyncio
async def test_get_releases_transient_responses_before_retrying():
    first = FakeResponse(503, {"error": "unavailable"})
    second = FakeResponse(429, {"error": "rate limited"})
    third = FakeResponse(200, {"ok": True})
    session = SequencedSession([first, second, third])
    client = _new_client(session)

    assert await client.async_get("/pet/my") == {"ok": True}
    assert first.released is True
    assert second.released is True
    assert third.released is True


@pytest.mark.asyncio
async def test_persistent_401_after_refresh_raises_auth_error():
    session = SequencedSession([FakeResponse(401, {"error": "unauthorized"})])
    client = _new_client(session)

    with pytest.raises(HaloAuthError):
        await client.async_get("/pet/my")


@pytest.mark.asyncio
async def test_token_endpoint_outage_is_not_an_auth_error():
    session = FakeSession(token_status=503)
    client = _new_client(session)

    with pytest.raises(HaloApiError) as excinfo:
        await client.async_login("user@example.com", "hunter2", scope="openid")
    assert not isinstance(excinfo.value, HaloAuthError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    ['{"error": "rate_limited"}', "<html>Too many requests</html>", "", "{", None],
    ids=["json", "non-json", "empty", "malformed", "stalled"],
)
@pytest.mark.parametrize("grant", ["refresh", "login"])
async def test_token_rate_limit_is_transient_without_json_decode(body, grant):
    response = FakeResponse(429, body)
    response.json = AsyncMock(side_effect=lambda **kwargs: json.loads(body))
    response.text = AsyncMock(return_value=body)
    if body is None:
        response.text.side_effect = asyncio.Event().wait
    session = FakeSession()
    session.post = AsyncMock(return_value=response)
    client = _new_client(session)
    before = client.token_snapshot

    with pytest.raises(HaloApiError) as excinfo:
        async with asyncio.timeout(1):
            if grant == "refresh":
                await client.async_refresh_token()
            else:
                await client.async_login("user@example.com", "password", scope="openid")

    assert not isinstance(excinfo.value, HaloAuthError)
    response.json.assert_not_awaited()
    response.text.assert_not_awaited()
    assert response.released is True
    assert client.token_snapshot == before
    session.post.assert_awaited_once()


class SensitiveTokenRejectionSession(FakeSession):
    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        return FakeResponse(
            400,
            {
                "error": "PRIVATE_OAUTH_ERROR_SENTINEL",
                "error_description": "PRIVATE_ACCOUNT_EMAIL_SENTINEL",
            },
        )


@pytest.mark.asyncio
async def test_token_rejection_does_not_echo_provider_payload_to_error_or_log(caplog):
    client = _new_client(SensitiveTokenRejectionSession())

    with pytest.raises(HaloAuthError) as excinfo:
        await client.async_login("user@example.com", "wrong", scope="openid")

    combined = f"{excinfo.value}\n{caplog.text}".lower()
    assert "private_oauth_error_sentinel" not in combined
    assert "private_account_email_sentinel" not in combined
    assert "http 400" in combined


class SensitiveGetFailureSession(FakeSession):
    async def get(self, url, headers=None, allow_redirects=True):
        self.gets.append((url, headers))
        return FakeResponse(418, {"detail": "PRIVATE_GET_BODY_SENTINEL"})


@pytest.mark.asyncio
async def test_get_failure_does_not_echo_provider_payload():
    client = _new_client(SensitiveGetFailureSession())
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloApiError) as excinfo:
        await client.async_get("/pet/my")

    assert "HTTP 418" in str(excinfo.value)
    assert "PRIVATE_GET_BODY_SENTINEL" not in str(excinfo.value)


class StalledTokenBodyResponse(FakeResponse):
    async def text(self):
        await asyncio.sleep(60)
        return ""


class StalledTokenBodySession(FakeSession):
    def __init__(self):
        super().__init__()
        self.response = StalledTokenBodyResponse(200, {})

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        return self.response


@pytest.mark.asyncio
async def test_token_timeout_covers_response_body_and_releases_response(monkeypatch):
    monkeypatch.setattr(halo_api, "REQUEST_TIMEOUT_SECONDS", 0.01)
    session = StalledTokenBodySession()
    client = _new_client(session)

    with pytest.raises(HaloApiError):
        await client.async_login("user@example.com", "hunter2", scope="openid")

    assert session.response.released is True


class InvalidJsonTokenResponse(FakeResponse):
    async def json(self, content_type=None):
        raise ValueError("invalid json")


class InvalidJsonTokenSession(FakeSession):
    def __init__(self, status=200):
        super().__init__()
        self.response = InvalidJsonTokenResponse(status, "not-json")

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, headers))
        return self.response


@pytest.mark.asyncio
async def test_invalid_token_success_body_is_api_error_and_releases_response():
    session = InvalidJsonTokenSession()
    client = _new_client(session)

    with pytest.raises(HaloApiError, match="invalid JSON") as excinfo:
        await client.async_login("user@example.com", "hunter2", scope="openid")

    assert not isinstance(excinfo.value, HaloAuthError)
    assert session.response.released is True


@pytest.mark.asyncio
async def test_invalid_token_rejection_body_is_auth_error_and_releases_response():
    session = InvalidJsonTokenSession(status=400)
    client = _new_client(session)

    with pytest.raises(HaloAuthError, match="rejected with invalid JSON"):
        await client.async_login("user@example.com", "wrong", scope="openid")

    assert session.response.released is True


@pytest.mark.asyncio
async def test_set_fences_enabled_uses_recovered_instant_mode_contract():
    session = FakeSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    response = await client.async_set_fences_enabled("pet-1", enabled=True)

    url, payload, headers = session.puts[0]
    assert url == "https://api.example/pet/pet-1/instant-mode"
    assert payload == {"modePatch": {"fencesOn": True}}
    assert headers["Authorization"] == "Bearer access"
    assert session.put_redirects == [False]
    assert response["desiredMode"]["fencesOn"] is True


class FindCollarSession(FakeSession):
    def __init__(self, status=204, error=None):
        super().__init__()
        self.status = status
        self.error = error
        self.response = FakeResponse(status, None)

    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        if self.error is not None:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_find_collar_uses_bodyless_single_attempt_contract():
    session = FindCollarSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    await client.async_find_collar("collar-1")

    assert len(session.puts) == 1
    url, payload, headers = session.puts[0]
    assert url == "https://api.example/collar/collar-1/find"
    assert payload is None
    assert headers["Authorization"] == "Bearer access"
    assert session.put_redirects == [False]
    assert session.response.released is True


@pytest.mark.asyncio
async def test_find_collar_pre_dispatch_runs_after_refresh_and_can_veto():
    session = FindCollarSession()
    client = _new_client(session)
    client._refresh_token = "refresh"

    def veto():
        assert client.token_snapshot["access_token"] == "new-access"
        raise RuntimeError("find option revoked")

    with pytest.raises(RuntimeError, match="revoked"):
        await client.async_find_collar("collar-1", pre_dispatch=veto)

    assert len(session.posts) == 1
    assert session.puts == []


@pytest.mark.asyncio
async def test_find_collar_404_is_known_not_found_without_retry():
    session = FindCollarSession(status=404)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloCollarNotFound, match="not found"):
        await client.async_find_collar("collar-1")

    assert len(session.puts) == 1
    assert session.response.released is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 307, 429, 500, 503])
async def test_find_collar_non_success_is_unknown_and_never_retried(status):
    session = FindCollarSession(status=status)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match=f"HTTP {status}"):
        await client.async_find_collar("collar-1")

    assert len(session.puts) == 1
    assert session.put_redirects == [False]
    assert session.response.released is True


@pytest.mark.asyncio
async def test_find_collar_transport_failure_is_unknown_and_never_retried():
    session = FindCollarSession(
        error=aiohttp.ClientConnectionError("PRIVATE_COLLAR_ID_IN_TRANSPORT_ERROR_SENTINEL")
    )
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="outcome is unknown") as excinfo:
        await client.async_find_collar("collar-1")

    formatted = "".join(
        traceback.format_exception(type(excinfo.value), excinfo.value, excinfo.value.__traceback__)
    )
    assert "PRIVATE_COLLAR_ID_IN_TRANSPORT_ERROR_SENTINEL" not in formatted
    assert excinfo.value.__cause__ is None
    assert len(session.puts) == 1
    assert session.put_redirects == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("collar_id", ["", 123, [], {}])
async def test_find_collar_rejects_invalid_target_before_transport(collar_id):
    session = FindCollarSession()
    client = _new_client(session)

    with pytest.raises(HaloApiError, match="collar ID is not safe"):
        await client.async_find_collar(collar_id)

    assert session.posts == []
    assert session.puts == []


@pytest.mark.asyncio
async def test_pre_dispatch_check_runs_after_token_refresh_and_can_veto_put():
    session = FakeSession()
    client = _new_client(session)
    client._refresh_token = "refresh"

    def veto_after_refresh():
        assert session.posts[0][1]["grant_type"] == "refresh_token"
        assert client.token_snapshot["access_token"] == "new-access"
        raise RuntimeError("options revoked")

    with pytest.raises(RuntimeError, match="options revoked"):
        await client.async_set_fences_enabled(
            "pet-1",
            enabled=False,
            pre_dispatch=veto_after_refresh,
        )

    assert session.puts == []


class RedirectWriteSession(FakeSession):
    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        return FakeResponse(307, {"location": "https://other.example"})


@pytest.mark.asyncio
async def test_fence_writes_do_not_follow_redirects_or_replay():
    session = RedirectWriteSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="HTTP 307"):
        await client.async_set_fences_enabled("pet-1", enabled=False)

    assert len(session.puts) == 1
    assert session.put_redirects == [False]


class BrokenBodyResponse(FakeResponse):
    async def text(self):
        raise aiohttp.ClientPayloadError("truncated body")


class BrokenBodyWriteSession(FakeSession):
    def __init__(self, status):
        super().__init__()
        self.response = BrokenBodyResponse(status, {})

    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        return self.response


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 503])
async def test_write_status_body_failures_have_unknown_outcome_without_replay(status):
    session = BrokenBodyWriteSession(status)
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="response processing failed"):
        await client.async_set_fences_enabled("pet-1", enabled=False)

    assert len(session.puts) == 1
    assert session.put_redirects == [False]
    assert session.response.released is True


class StalledBodyResponse(FakeResponse):
    async def json(self, content_type=None):
        await asyncio.sleep(60)


class StalledBodyWriteSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.response = StalledBodyResponse(200, {})

    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        return self.response


@pytest.mark.asyncio
async def test_write_timeout_covers_response_body_and_releases_response(monkeypatch):
    monkeypatch.setattr(halo_api, "REQUEST_TIMEOUT_SECONDS", 0.01)
    session = StalledBodyWriteSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="response processing failed"):
        await client.async_set_fences_enabled("pet-1", enabled=True)

    assert len(session.puts) == 1
    assert session.response.released is True


class InvalidWriteResponseSession(FakeSession):
    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.put_redirects.append(allow_redirects)
        self.puts.append((url, json, headers))
        return FakeResponse(200, ["unexpected"])


@pytest.mark.asyncio
async def test_invalid_write_success_body_has_unknown_outcome_without_replay():
    session = InvalidWriteResponseSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="invalid success response"):
        await client.async_set_fences_enabled("pet-1", enabled=True)

    assert len(session.puts) == 1
    assert session.put_redirects == [False]


class UnauthorizedWriteSession(FakeSession):
    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.puts.append((url, json, headers))
        return FakeResponse(401, {"error": "unauthorized"})


@pytest.mark.asyncio
async def test_fence_writes_are_not_retried_or_refreshed_after_401():
    session = UnauthorizedWriteSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="not retried"):
        await client.async_set_fences_enabled("pet-1", enabled=False)

    assert len(session.puts) == 1
    assert session.posts == []


class FailedWriteSession(FakeSession):
    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.puts.append((url, json, headers))
        return FakeResponse(503, {"error": "unavailable"})


@pytest.mark.asyncio
async def test_fence_writes_are_not_retried_on_server_failure():
    session = FailedWriteSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown, match="HTTP 503"):
        await client.async_set_fences_enabled("pet-1", enabled=False)

    assert len(session.puts) == 1


class SensitiveWriteFailureSession(FakeSession):
    async def put(self, url, json=None, headers=None, allow_redirects=True):
        self.puts.append((url, json, headers))
        return FakeResponse(503, {"detail": "PRIVATE_WRITE_BODY_SENTINEL"})


@pytest.mark.asyncio
async def test_write_failures_do_not_echo_target_id_or_provider_payload():
    session = SensitiveWriteFailureSession()
    client = _new_client(session)
    client._access_token = "access"
    client._expires_at = time.time() + 3600

    with pytest.raises(HaloWriteOutcomeUnknown) as excinfo:
        await client.async_set_fences_enabled("PRIVATE_PET_ID_SENTINEL", enabled=False)

    message = str(excinfo.value)
    assert "HTTP 503" in message
    assert "PRIVATE_PET_ID_SENTINEL" not in message
    assert "PRIVATE_WRITE_BODY_SENTINEL" not in message

    find_session = FindCollarSession(status=503)
    find_client = _new_client(find_session)
    find_client._access_token = "access"
    find_client._expires_at = time.time() + 3600
    with pytest.raises(HaloWriteOutcomeUnknown) as find_excinfo:
        await find_client.async_find_collar("PRIVATE_COLLAR_ID_SENTINEL")
    assert "PRIVATE_COLLAR_ID_SENTINEL" not in str(find_excinfo.value)


@pytest.mark.asyncio
async def test_fetch_state_stores_only_walk_results_after_core_state_validation():
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(
                200,
                {
                    "results": [
                        {
                            "endedAt": "2026-07-06T10:30:00Z",
                            "startTrigger": "button",
                            "id": "PRIVATE_WALK_ID",
                            "name": "PRIVATE_NAME_SENTINEL",
                            "locationName": "PRIVATE_LOCATION_SENTINEL",
                            "routeImageUrl": "https://private.invalid/route.png",
                            "user": {"id": "PRIVATE_USER_ID"},
                            "feedback": {"value": "PRIVATE_FEEDBACK_SENTINEL"},
                            "correction": {"value": "PRIVATE_CORRECTION_SENTINEL"},
                            "pets": [
                                "PRIVATE_NON_OBJECT_PET_SENTINEL",
                                {
                                    "id": "pet-1",
                                    "walkedDurationInSeconds": 300,
                                    "walkedDistanceInMeters": "125.5",
                                    "feedbacksCount": 0,
                                    "feedbacks": {"name": "PRIVATE_FEEDBACK_SENTINEL"},
                                    "nestedUnknown": {"route": "PRIVATE_NESTED_SENTINEL"},
                                },
                                {
                                    "id": "pet-2",
                                    "walkedDurationInSeconds": True,
                                    "walkedDistanceInMeters": ["not", "a", "scalar"],
                                },
                                {
                                    "id": "pet-3",
                                    "walkedDurationInSeconds": float("nan"),
                                    "walkedDistanceInMeters": float("inf"),
                                },
                            ],
                        }
                    ],
                    "page": 1,
                },
            ),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.walks == [
        {
            "endedAt": "2026-07-06T10:30:00Z",
            "startTrigger": "button",
            "pets": [
                {
                    "id": "pet-1",
                    "walkedDurationInSeconds": 300,
                    "walkedDistanceInMeters": "125.5",
                    "feedbacksCount": 0,
                },
                {"id": "pet-2"},
                {"id": "pet-3"},
            ],
        }
    ]
    json.dumps(state.walks, allow_nan=False)
    assert [url for url, _headers in session.gets][3] == (
        "https://api.example/walk/my?page=1&pageSize=30"
    )
    serialized_walks = str(state.walks).lower()
    for sentinel in (
        "private_walk_id",
        "private_name_sentinel",
        "private_location_sentinel",
        "private.invalid/route.png",
        "private_user_id",
        "private_feedback_sentinel",
        "private_correction_sentinel",
        "private_nested_sentinel",
    ):
        assert sentinel not in serialized_walks

    def assert_allowlisted_walk(value):
        if isinstance(value, list):
            for item in value:
                assert_allowlisted_walk(item)
        elif isinstance(value, dict):
            assert set(value) <= {
                "endedAt",
                "startedAt",
                "startTrigger",
                "pets",
                "id",
                "walkedDurationInSeconds",
                "walkedDistanceInMeters",
                "feedbacksCount",
            }
            for item in value.values():
                assert_allowlisted_walk(item)
        elif isinstance(value, str):
            assert "private_" not in value.lower()
            assert "private.invalid" not in value.lower()

    assert_allowlisted_walk(state.walks)


@pytest.mark.asyncio
async def test_fetch_state_preserves_activity_without_extra_requests():
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1", "telemetry": {"activityType": 1}}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(200, {"results": [{"pets": [{"id": "pet-1", "feedbacksCount": 2}]}]}),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    state = await _new_client(session).async_fetch_state()
    assert state.pets[0]["telemetry"]["activityType"] == 1
    assert state.walks == [{"pets": [{"id": "pet-1", "feedbacksCount": 2}]}]
    assert [url for url, _headers in session.gets] == [
        f"https://api.example{path}"
        for path in (
            "/pet/my",
            "/collar/my",
            "/subscription/my",
            "/walk/my?page=1&pageSize=30",
            "/system/server-date-time",
        )
    ]
    assert session.puts == []


@pytest.mark.asyncio
async def test_fetch_state_keeps_only_first_thirty_raw_walk_results():
    first_thirty_results = [
        "not-an-object"
        if index == 4
        else {"id": f"walk-{index}", "endedAt": f"2026-07-06T10:{index:02d}:00Z"}
        for index in range(30)
    ]
    beyond_boundary = {
        "id": "PRIVATE_NEWER_WALK_SENTINEL",
        "endedAt": "2026-07-06T12:00:00Z",
        "pets": [{"id": "pet-1", "walkedDurationInSeconds": 999}],
    }
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(200, {"results": [*first_thirty_results, beyond_boundary]}),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert [walk.get("endedAt") for walk in state.walks] == [
        walk["endedAt"] for walk in first_thirty_results if isinstance(walk, dict)
    ]
    assert len(state.walks) == 29
    assert beyond_boundary not in state.walks
    assert "2026-07-06T12:00:00Z" not in [walk.get("endedAt") for walk in state.walks]
    assert "PRIVATE_NEWER_WALK_SENTINEL" not in str(state.walks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("walk_payload", "expected_walks", "expected_status"),
    [
        ("not-an-object", [], "unexpected_response"),
        ({"results": "not-a-list"}, [], "unexpected_response"),
        (
            {
                "results": [
                    {"endedAt": "2026-07-06T10:30:00Z"},
                    "not-an-object",
                    42,
                    {"endedAt": "2026-07-06T11:30:00Z"},
                ]
            },
            [
                {"endedAt": "2026-07-06T10:30:00Z"},
                {"endedAt": "2026-07-06T11:30:00Z"},
            ],
            "ok",
        ),
    ],
)
async def test_malformed_walk_history_payload_preserves_core_state(
    walk_payload, expected_walks, expected_status
):
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {"accessLevel": "basic"}),
            FakeResponse(200, walk_payload),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet-1"}]
    assert state.collars == [{"id": "collar-1"}]
    assert state.subscription == {"accessLevel": "basic"}
    assert state.server_time == "2026-07-06T00:32:03Z"
    assert state.walks == expected_walks
    assert state.walk_history_status == expected_status


@pytest.mark.asyncio
async def test_walk_history_transient_failure_does_not_hide_core_state(caplog):
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(503, {"unavailable": True}),
            FakeResponse(503, {"unavailable": True}),
            FakeResponse(503, {"unavailable": True}),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet-1"}]
    assert state.walks == []
    assert state.walk_history_status == "unavailable"
    assert len(session.gets) == 7
    assert "walk history was unavailable" in caplog.text


@pytest.mark.asyncio
async def test_walk_history_total_budget_preserves_core_state_and_releases_response(
    monkeypatch, caplog
):
    monkeypatch.setattr(halo_api, "OPTIONAL_WALK_HISTORY_TIMEOUT_SECONDS", 0.01)
    stalled_response = StalledGetBodyResponse(200, {"private": "PRIVATE_WALK_SENTINEL"})
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {"accessLevel": "basic"}),
            stalled_response,
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet-1"}]
    assert state.walks == []
    assert state.walk_history_status == "unavailable"
    assert stalled_response.released is True
    assert "walk history was unavailable" in caplog.text
    assert "PRIVATE_WALK_SENTINEL" not in caplog.text


@pytest.mark.asyncio
async def test_walk_history_auth_rejection_preserves_auth_failure_semantics():
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(401, {"unauthorized": True}),
            FakeResponse(401, {"unauthorized": True}),
            FakeResponse(200, "2026-07-06T00:32:03Z"),
        ]
    )
    client = _new_client(session)

    with pytest.raises(HaloAuthError):
        await client.async_fetch_state()


@pytest.mark.asyncio
async def test_server_time_transient_failure_preserves_core_state_and_walks(monkeypatch):
    client = _new_client(FakeSession())
    original_get = client.async_get

    async def get_with_unavailable_server_time(path):
        if path == "/system/server-date-time":
            raise HaloApiError("temporary diagnostic outage")
        if path == "/walk/my?page=1&pageSize=30":
            return {"results": [{"endedAt": "2026-07-06T10:30:00Z"}]}
        return await original_get(path)

    monkeypatch.setattr(
        client, "async_get", AsyncMock(side_effect=get_with_unavailable_server_time)
    )

    state = await client.async_fetch_state()

    assert state.pets == [{"id": "pet1"}]
    assert state.collars == [{"id": "collar1", "telemetry": {}}]
    assert state.subscription == {"accessLevel": "basic"}
    assert state.server_time is None
    assert state.walks == [{"endedAt": "2026-07-06T10:30:00Z"}]


@pytest.mark.asyncio
async def test_slow_walk_history_does_not_age_the_server_clock_sample(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(halo_api, "monotonic", lambda: clock[0])
    client = _new_client(FakeSession())
    original_get = client.async_get
    paths = []

    async def get_with_slow_walk_history(path):
        paths.append(path)
        if path == "/walk/my?page=1&pageSize=30":
            clock[0] += 5
        return await original_get(path)

    monkeypatch.setattr(client, "async_get", get_with_slow_walk_history)

    state = await client.async_fetch_state()

    assert paths.index("/walk/my?page=1&pageSize=30") < paths.index("/system/server-date-time")
    assert state.server_time_monotonic == clock[0] == 105.0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/pet/my", "/collar/my", "/subscription/my"])
async def test_required_core_fetch_failure_propagates(monkeypatch, path):
    client = _new_client(FakeSession())
    original_get = client.async_get
    failure = HaloApiError("temporary core outage")

    async def get_with_failed_core(request_path):
        if request_path == path:
            raise failure
        return await original_get(request_path)

    monkeypatch.setattr(client, "async_get", AsyncMock(side_effect=get_with_failed_core))

    with pytest.raises(HaloApiError) as raised:
        await client.async_fetch_state()

    assert raised.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/system/server-date-time", "/walk/my?page=1&pageSize=30"])
@pytest.mark.parametrize("error_type", [HaloAuthError, asyncio.CancelledError, RuntimeError])
async def test_optional_fetch_auth_failure_and_cancellation_propagate(
    monkeypatch, path, error_type
):
    client = _new_client(FakeSession())
    original_get = client.async_get
    failure = error_type()

    async def get_with_failed_optional(request_path):
        if request_path == path:
            raise failure
        return await original_get(request_path)

    monkeypatch.setattr(client, "async_get", AsyncMock(side_effect=get_with_failed_optional))

    with pytest.raises(error_type) as raised:
        await client.async_fetch_state()

    assert raised.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (FakeResponse(200, "2026-07-06T00:32:03Z"), "2026-07-06T00:32:03Z"),
        (FakeResponse(200, {"server_time": "unexpected-envelope"}), None),
        (FakeResponse(200, None), None),
        (FakeResponse(200, 123), None),
        (FakeResponse(403, "PRIVATE_CLOCK_SENTINEL"), None),
        (FakeResponse(503, "PRIVATE_CLOCK_SENTINEL"), None),
        (InvalidJsonTokenResponse(200, "PRIVATE_CLOCK_SENTINEL"), None),
    ],
    ids=["string", "mapping", "null", "number", "permanent-status", "transient-status", "body"],
)
async def test_server_time_response_is_optional_and_released(
    monkeypatch, caplog, response, expected
):
    monkeypatch.setattr(halo_api, "RETRY_BACKOFF_SECONDS", ())
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {"accessLevel": "basic"}),
            FakeResponse(200, {"results": [{"endedAt": "2026-07-06T10:30:00Z"}]}),
            response,
        ]
    )

    state = await _new_client(session).async_fetch_state()

    assert state.pets == [{"id": "pet-1"}]
    assert state.collars == [{"id": "collar-1"}]
    assert state.subscription == {"accessLevel": "basic"}
    assert state.server_time == expected
    assert state.walks == [{"endedAt": "2026-07-06T10:30:00Z"}]
    assert response.released
    assert "PRIVATE_CLOCK_SENTINEL" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["clock-budget", "outer-deadline", "cancel"])
async def test_server_time_inflight_body_deadlines_release_response(stop):
    entered = asyncio.Event()

    class ClockResponse(FakeResponse):
        async def json(self, content_type=None):
            entered.set()
            await asyncio.Event().wait()

    response = ClockResponse(200, None)
    session = SequencedSession(
        [
            FakeResponse(200, [{"id": "pet-1"}]),
            FakeResponse(200, [{"id": "collar-1"}]),
            FakeResponse(200, {}),
            FakeResponse(200, {"results": [{"endedAt": "2026-07-06T10:30:00Z"}]}),
            response,
        ]
    )
    client = _new_client(session)
    task = asyncio.create_task(client.async_fetch_state())
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            if stop == "clock-budget":
                state = await task
                assert state.pets == [{"id": "pet-1"}]
                assert state.server_time is None
                assert state.walks == [{"endedAt": "2026-07-06T10:30:00Z"}]
            elif stop == "outer-deadline":
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.01):
                        await task
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert response.released
    assert len(session.gets) == 5
    assert session.puts == []
