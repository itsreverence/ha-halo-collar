from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs, urlsplit

import aiohttp
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from custom_components.halo_collar.api import (
    OIDC_DOCUMENT_MAX_BYTES,
    HaloApiClient,
    HaloApiError,
    HaloAuthError,
)
from custom_components.halo_collar.helpers import REDACTED, redact
from custom_components.halo_collar.oidc import (
    REDIRECT_URI,
    AuthorizationRequest,
    HaloOidcError,
    create_authorization_request,
    parse_callback_url,
    pkce_challenge,
    sso_unique_id,
    verify_id_token,
)

ISSUER = "https://auth.halocollar.com"
CLIENT_ID = "halo.app.android"
SCOPE = "openid email offline_access api.dogpark"
NONCE = "synthetic-nonce"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private_key, kid="k1", **extra):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    return {**jwk, "kid": kid, "use": "sig", "alg": "RS256", **extra}


def _claims(**overrides):
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "synthetic-subject",
        "aud": CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": NONCE,
        "email": "Owner@Example.com",
        "email_verified": True,
    }
    claims.update(overrides)
    return {key: value for key, value in claims.items() if value is not None}


def _token(private_key, claims=None, *, kid="k1", algorithm="RS256"):
    headers = {} if kid is None else {"kid": kid}
    return jwt.encode(
        _claims() if claims is None else claims, private_key, algorithm=algorithm, headers=headers
    )


def _verify(token, keys):
    return verify_id_token(
        token,
        jwks={"keys": keys},
        client_id=CLIENT_ID,
        expected_nonce=NONCE,
        issuer=ISSUER,
    )


def _request(state="expected-state"):
    return AuthorizationRequest(
        authorize_url="https://auth.halocollar.com/connect/authorize",
        state=state,
        nonce=NONCE,
        code_verifier="v" * 64,
    )


def test_pkce_challenge_matches_rfc_7636_example():
    assert (
        pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_authorization_request_binds_fresh_pkce_state_and_nonce():
    first = create_authorization_request(auth_base=ISSUER + "/", client_id=CLIENT_ID, scope=SCOPE)
    second = create_authorization_request(auth_base=ISSUER, client_id=CLIENT_ID, scope=SCOPE)

    url = urlsplit(first.authorize_url)
    query = parse_qs(url.query, strict_parsing=True)
    assert (url.scheme, url.netloc, url.path) == (
        "https",
        "auth.halocollar.com",
        "/connect/authorize",
    )
    assert query == {
        "client_id": [CLIENT_ID],
        "response_type": ["code"],
        "redirect_uri": [REDIRECT_URI],
        "scope": [SCOPE],
        "state": [first.state],
        "nonce": [first.nonce],
        "code_challenge": [pkce_challenge(first.code_verifier)],
        "code_challenge_method": ["S256"],
    }
    assert len(first.state) >= 43 and len(first.nonce) >= 43
    assert 43 <= len(first.code_verifier) <= 128
    assert {first.state, first.nonce, first.code_verifier}.isdisjoint(
        {second.state, second.nonce, second.code_verifier}
    )
    shown = f"{first!r} {first!s}"
    for secret in (first.state, first.nonce, first.code_verifier, first.authorize_url):
        assert secret not in shown


def test_callback_returns_code_for_matching_state():
    callback = f"  {REDIRECT_URI}?code=one-time-code&scope=openid&state=expected-state  "

    assert parse_callback_url(callback, _request()) == "one-time-code"


@pytest.mark.parametrize(
    "callback",
    [
        None,
        "",
        "https://callback?code=c&state=expected-state",
        "haloapp://other?code=c&state=expected-state",
        "haloapp://callback/?code=c&state=expected-state",
        "haloapp://callback/path?code=c&state=expected-state",
        "haloapp://user@callback?code=c&state=expected-state",
        "haloapp://callback?code=c&state=expected-state#fragment",
        "haloapp://callback?code=c&state=expected-state#",
        "haloapp://callback?code=c&code=d&state=expected-state",
        "haloapp://callback?code=c&state=expected-state&state=expected-state",
        "haloapp://callback?code&state=expected-state",
        "haloapp://callback?code=&state=expected-state",
        "haloapp://callback?state=expected-state",
        "haloapp://callback?code=c&state=expected-state&" + "&".join(f"x{i}=1" for i in range(20)),
        "haloapp://callback?state=expected-state&code=" + "c" * 9000,
    ],
)
def test_malformed_callback_is_rejected(callback):
    with pytest.raises(HaloOidcError) as caught:
        parse_callback_url(callback, _request())

    assert caught.value.reason == "invalid_callback"


@pytest.mark.parametrize(
    "callback",
    [
        "haloapp://callback?code=c",
        "haloapp://callback?code=c&state=",
        "haloapp://callback?code=c&state=expected-statf",
        "haloapp://callback?code=c&state=other",
        "haloapp://callback?error=access_denied&state=other",
    ],
)
def test_callback_from_another_sign_in_is_rejected(callback):
    with pytest.raises(HaloOidcError) as caught:
        parse_callback_url(callback, _request())

    assert caught.value.reason == "callback_state_mismatch"


def test_provider_error_is_reported_without_provider_text():
    callback = (
        "haloapp://callback?error=access_denied"
        "&error_description=PROVIDER-SECRET-TEXT&state=expected-state&code=leaked"
    )

    with pytest.raises(HaloOidcError) as caught:
        parse_callback_url(callback, _request())

    assert caught.value.reason == "sso_denied"
    assert str(caught.value) == "sso_denied"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_valid_id_token_returns_identity_without_exposing_it(signing_key):
    identity = _verify(_token(signing_key), [_jwk(signing_key)])

    assert (identity.issuer, identity.client_id, identity.subject) == (
        ISSUER,
        CLIENT_ID,
        "synthetic-subject",
    )
    assert identity.email == "Owner@Example.com"
    assert identity.verified_email == "owner@example.com"
    expected = hashlib.sha256(f"{ISSUER}\0{CLIENT_ID}\0synthetic-subject".encode()).hexdigest()
    assert identity.unique_id == sso_unique_id(ISSUER, CLIENT_ID, "synthetic-subject")
    assert identity.unique_id == f"oidc:{expected}"
    shown = f"{identity!r} {identity!s}"
    assert "synthetic-subject" not in shown
    assert "Owner@Example.com" not in shown


@pytest.mark.parametrize(
    ("claims", "email", "verified_email"),
    [
        ({"email_verified": False}, "Owner@Example.com", None),
        ({"email_verified": "true"}, "Owner@Example.com", None),
        ({"email_verified": None}, "Owner@Example.com", None),
        ({"email": "  "}, None, None),
        ({"email": 7}, None, None),
        ({"email": None}, None, None),
    ],
)
def test_unverified_or_malformed_email_is_never_a_verified_email(
    signing_key, claims, email, verified_email
):
    identity = _verify(_token(signing_key, _claims(**claims)), [_jwk(signing_key)])

    assert identity.email == email
    assert identity.verified_email == verified_email


def test_audience_list_requires_matching_authorized_party(signing_key):
    keys = [_jwk(signing_key)]
    claims = _claims(aud=[CLIENT_ID, "api.dogpark"], azp=CLIENT_ID)

    assert _verify(_token(signing_key, claims), keys).subject == "synthetic-subject"
    for bad in (_claims(aud=[CLIENT_ID, "api.dogpark"]), _claims(azp="another-client")):
        with pytest.raises(HaloOidcError):
            _verify(_token(signing_key, bad), keys)


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "another-nonce"},
        {"nonce": None},
        {"aud": "another-client"},
        {"aud": None},
        {"iss": "https://evil.example"},
        {"iss": "https://auth.halocollar.com.evil.example"},
        {"iss": "https://auth.halocollar.com/"},
        {"iss": "https://auth.halocollar"},
        {"iss": ""},
        {"iss": None},
        {"sub": None},
        {"sub": ""},
        {"sub": "s" * 256},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
        {"iat": None},
        {"iat": int(time.time()) + 3600},
        {"nbf": int(time.time()) + 3600},
    ],
)
def test_id_token_with_wrong_claims_is_rejected(signing_key, claims):
    with pytest.raises(HaloOidcError) as caught:
        _verify(_token(signing_key, _claims(**claims)), [_jwk(signing_key)])

    assert caught.value.reason == "sso_identity_invalid"


def test_tampered_or_foreign_signature_is_rejected(signing_key, other_key):
    keys = [_jwk(signing_key)]
    header, payload, signature = _token(signing_key).split(".")

    for token in (
        f"{header}.{_b64(_claims(sub='attacker'))}.{signature}",
        f"{header}.{payload}.{signature[:-4]}AAAA",
        _token(other_key),
    ):
        with pytest.raises(HaloOidcError):
            _verify(token, keys)


def _hand_signed(algorithm: str, sign) -> str:
    header = _b64({"alg": algorithm, "kid": "k1"})
    signing_input = f"{header}.{_b64(_claims())}"
    return f"{signing_input}.{jwt.utils.base64url_encode(sign(signing_input.encode())).decode()}"


def _b64(value) -> str:
    return jwt.utils.base64url_encode(json.dumps(value).encode()).decode()


def test_algorithm_confusion_and_unsigned_tokens_are_rejected(signing_key):
    public_pem = signing_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    for token in (
        _hand_signed("HS256", lambda data: hmac.new(public_pem, data, hashlib.sha256).digest()),
        _hand_signed("none", lambda data: b""),
        _token(signing_key, algorithm="RS512"),
        _token(signing_key, algorithm="PS256"),
    ):
        with pytest.raises(HaloOidcError):
            _verify(token, [_jwk(signing_key)])


@pytest.mark.parametrize(
    ("kid", "keys"),
    [
        (None, "match"),
        ("", "match"),
        ("unknown", "match"),
        ("k1", "duplicate"),
        ("k1", "encryption"),
        ("k1", "other_alg"),
        ("k1", "ec"),
        ("k1", "broken"),
        ("k1", "missing"),
        (None, "kidless"),
    ],
)
def test_signing_key_must_match_one_rsa_signature_key(signing_key, kid, keys):
    key_sets = {
        "match": [_jwk(signing_key)],
        "duplicate": [_jwk(signing_key), _jwk(signing_key)],
        "encryption": [_jwk(signing_key, use="enc")],
        "other_alg": [_jwk(signing_key, alg="RS512")],
        "ec": [
            {
                **json.loads(
                    jwt.algorithms.ECAlgorithm.to_jwk(
                        ec.generate_private_key(ec.SECP256R1()).public_key()
                    )
                ),
                "kid": "k1",
            }
        ],
        "broken": [{"kty": "RSA", "kid": "k1", "n": "!!", "e": "AQAB"}],
        "missing": None,
        "kidless": [{k: v for k, v in _jwk(signing_key).items() if k != "kid"}],
    }
    token = _token(signing_key, kid=kid)

    with pytest.raises(HaloOidcError) as caught:
        verify_id_token(
            token,
            jwks={"keys": key_sets[keys]},
            client_id=CLIENT_ID,
            expected_nonce=NONCE,
            issuer=ISSUER,
        )

    assert caught.value.reason == "sso_identity_invalid"


@pytest.mark.parametrize("token", [None, 7, "", "not-a-jwt", "a.b.c"])
def test_malformed_id_token_is_rejected(signing_key, token):
    with pytest.raises(HaloOidcError):
        _verify(token, [_jwk(signing_key)])


def test_rejection_never_echoes_token_material(signing_key):
    token = _token(signing_key, _claims(nonce="another-nonce"))

    with pytest.raises(HaloOidcError) as caught:
        _verify(token, [_jwk(signing_key)])

    assert str(caught.value) == "sso_identity_invalid"
    assert caught.value.__cause__ is None
    assert token not in repr(caught.value)


def test_diagnostics_redact_sso_identity_and_sign_in_material():
    data = {
        "auth_method": "sso_pkce",
        "sso_issuer": ISSUER,
        "sso_subject": "synthetic-subject",
        "id_token": "synthetic-id-token",
        "code_verifier": "synthetic-verifier",
        "callback_url": "haloapp://callback?code=c",
        "authorization_code": "c",
        "refresh_token": "synthetic-refresh",
    }

    assert redact(data) == {
        "auth_method": "sso_pkce",
        "sso_issuer": ISSUER,
        **{key: REDACTED for key in data if key not in ("auth_method", "sso_issuer")},
    }


class _Content:
    def __init__(self, body: bytes, chunk: int = 1024) -> None:
        self._chunks = [body[i : i + chunk] for i in range(0, len(body), chunk)]

    async def iter_chunked(self, size):
        for chunk in self._chunks:
            yield chunk


class _Response:
    def __init__(self, status, body=b"", payload=None):
        self.status = status
        self.content = _Content(body)
        self._payload = payload
        self.released = False

    async def text(self):
        return json.dumps(self._payload)

    async def json(self, content_type=None):
        return self._payload

    def release(self):
        self.released = True


class _OidcSession:
    def __init__(self, documents=None, token_payload=None, token_status=200):
        self.documents = documents or {}
        self.token_payload = token_payload
        self.token_status = token_status
        self.gets = []
        self.posts = []
        self.responses = []

    async def get(self, url, headers=None, allow_redirects=True):
        self.gets.append((url, allow_redirects))
        document = self.documents.get(url, (404, b""))
        status, body = document if isinstance(document, tuple) else (200, document)
        if isinstance(body, Exception):
            raise body
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        response = _Response(status, body)
        self.responses.append(response)
        return response

    async def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posts.append((url, data, allow_redirects))
        response = _Response(self.token_status, payload=self.token_payload)
        self.responses.append(response)
        return response


def _client(session, **kwargs):
    return HaloApiClient(
        session=session,
        access_token="",
        refresh_token="",
        expires_at=0,
        client_id=CLIENT_ID,
        client_secret="synthetic-secret",
        api_base="https://api.halocollar.com",
        auth_base=ISSUER,
        **kwargs,
    )


DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
JWKS_URL = f"{ISSUER}/.well-known/openid-configuration/jwks"


async def test_code_exchange_commits_tokens_and_returns_id_token():
    updates = []
    session = _OidcSession(
        token_payload={
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "id_token": "header.payload.signature",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    client = _client(session, on_token_update=updates.append)

    id_token = await client.async_exchange_authorization_code(
        "one-time-code", redirect_uri=REDIRECT_URI, code_verifier="v" * 64
    )

    assert id_token == "header.payload.signature"
    assert session.posts == [
        (
            f"{ISSUER}/connect/token",
            {
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "client_secret": "synthetic-secret",
                "code": "one-time-code",
                "redirect_uri": REDIRECT_URI,
                "code_verifier": "v" * 64,
            },
            False,
        )
    ]
    assert client.token_snapshot["access_token"] == "new-access"
    assert client.token_snapshot["refresh_token"] == "new-refresh"
    assert updates == [client.token_snapshot]
    assert all(response.released for response in session.responses)


@pytest.mark.parametrize(
    ("status", "payload", "error"),
    [
        (400, {"error": "invalid_grant"}, HaloAuthError),
        (302, {}, HaloApiError),
        (503, {}, HaloApiError),
        (200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}, HaloAuthError),
        (
            200,
            {"access_token": "a", "refresh_token": "r", "expires_in": 3600, "id_token": 7},
            HaloAuthError,
        ),
        (200, {"refresh_token": "r", "expires_in": 3600, "id_token": "t"}, HaloAuthError),
    ],
)
async def test_failed_code_exchange_returns_no_id_token(status, payload, error):
    client = _client(_OidcSession(token_payload=payload, token_status=status))

    with pytest.raises(error):
        await client.async_exchange_authorization_code(
            "one-time-code", redirect_uri=REDIRECT_URI, code_verifier="v" * 64
        )


async def test_code_exchange_requires_client_secret_before_transport():
    session = _OidcSession()
    client = _client(session)
    client._client_secret = ""

    with pytest.raises(HaloApiError, match="client secret is required"):
        await client.async_exchange_authorization_code(
            "one-time-code", redirect_uri=REDIRECT_URI, code_verifier="v" * 64
        )
    assert session.posts == []


async def test_jwks_comes_from_the_issuers_own_discovery_document():
    jwks = {"keys": [{"kid": "k1"}]}
    session = _OidcSession(
        {DISCOVERY_URL: {"issuer": ISSUER, "jwks_uri": JWKS_URL}, JWKS_URL: jwks}
    )

    assert await _client(session).async_fetch_oidc_jwks() == jwks
    assert session.gets == [(DISCOVERY_URL, False), (JWKS_URL, False)]
    assert all(response.released for response in session.responses)


@pytest.mark.parametrize(
    "discovery",
    [
        {"issuer": "https://evil.example", "jwks_uri": JWKS_URL},
        {"issuer": ISSUER + "/", "jwks_uri": JWKS_URL},
        {"jwks_uri": JWKS_URL},
        {"issuer": ISSUER},
        {"issuer": ISSUER, "jwks_uri": 7},
        {"issuer": ISSUER, "jwks_uri": "http://auth.halocollar.com/jwks"},
        {"issuer": ISSUER, "jwks_uri": "https://evil.example/jwks"},
        {"issuer": ISSUER, "jwks_uri": "https://auth.halocollar.com.evil.example/jwks"},
        {"issuer": ISSUER, "jwks_uri": "https://user@auth.halocollar.com/jwks"},
        {"issuer": ISSUER, "jwks_uri": "https://auth.halocollar.com:8443/jwks"},
        {"issuer": ISSUER, "jwks_uri": "https://auth.halocollar.com\\@evil.example/jwks"},
        {"issuer": ISSUER, "jwks_uri": f"{JWKS_URL}#fragment"},
        {"issuer": ISSUER, "jwks_uri": "//evil.example/jwks"},
    ],
)
async def test_untrusted_discovery_never_fetches_keys(discovery):
    session = _OidcSession({DISCOVERY_URL: discovery})

    with pytest.raises(HaloApiError):
        await _client(session).async_fetch_oidc_jwks()
    assert session.gets == [(DISCOVERY_URL, False)]


@pytest.mark.parametrize(
    "document",
    [
        (302, b""),
        (404, b"{}"),
        (500, b"{}"),
        (200, b"not json"),
        (200, b"[]"),
        (200, b"\xff"),
        (200, b"[" * 100_000),
        (200, b" " * OIDC_DOCUMENT_MAX_BYTES + b"{}"),
        (200, aiohttp.ClientConnectionError("connection reset")),
        (200, TimeoutError()),
    ],
)
async def test_failed_discovery_raises_api_error(document):
    session = _OidcSession({DISCOVERY_URL: document})

    with pytest.raises(HaloApiError):
        await _client(session).async_fetch_oidc_jwks()
    assert all(response.released for response in session.responses)


@pytest.mark.parametrize("jwks", [{"keys": {}}, {}, (200, b"[]"), (404, b"{}")])
async def test_malformed_key_set_raises_api_error(jwks):
    session = _OidcSession(
        {DISCOVERY_URL: {"issuer": ISSUER, "jwks_uri": JWKS_URL}, JWKS_URL: jwks}
    )

    with pytest.raises(HaloApiError):
        await _client(session).async_fetch_oidc_jwks()
