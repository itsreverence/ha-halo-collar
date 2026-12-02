"""Browser sign-in for Halo accounts that have no password, such as Sign in with Apple.

Halo's IdentityServer only redirects its mobile client to ``haloapp://callback``, so
the user copies that address back by hand. PKCE, ``state``, and ``nonce`` bind the
pasted code and the returned ID token to the one sign-in page this flow created.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import jwt

REDIRECT_URI = "haloapp://callback"
_ALGORITHM = "RS256"
_CLOCK_SKEW_SECONDS = 300
_MAX_CALLBACK_LENGTH = 8192
_MAX_CALLBACK_FIELDS = 16
_MAX_SUBJECT_LENGTH = 255


class HaloOidcError(Exception):
    """A sign-in step failed. The message is only ``reason``, a translation key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizationRequest:
    authorize_url: str
    state: str
    nonce: str
    code_verifier: str

    def __repr__(self) -> str:
        return "AuthorizationRequest(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedOidcIdentity:
    issuer: str
    client_id: str
    subject: str
    email: str | None
    email_verified: bool

    @property
    def unique_id(self) -> str:
        return sso_unique_id(self.issuer, self.client_id, self.subject)

    @property
    def verified_email(self) -> str | None:
        return self.email.lower() if self.email is not None and self.email_verified else None

    def __repr__(self) -> str:
        return (
            f"VerifiedOidcIdentity(issuer={self.issuer!r}, email_verified={self.email_verified!r})"
        )


def sso_unique_id(issuer: str, client_id: str, subject: str) -> str:
    digest = hashlib.sha256(f"{issuer}\0{client_id}\0{subject}".encode()).hexdigest()
    return f"oidc:{digest}"


def pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def create_authorization_request(
    *, auth_base: str, client_id: str, scope: str
) -> AuthorizationRequest:
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "scope": scope,
            "state": state,
            "nonce": nonce,
            "code_challenge": pkce_challenge(code_verifier),
            "code_challenge_method": "S256",
        },
        quote_via=quote,
    )
    return AuthorizationRequest(
        authorize_url=f"{auth_base.rstrip('/')}/connect/authorize?{query}",
        state=state,
        nonce=nonce,
        code_verifier=code_verifier,
    )


def parse_callback_url(callback_url: Any, request: AuthorizationRequest) -> str:
    """Return the authorization code from a pasted ``haloapp://callback`` address."""
    text = callback_url.strip() if isinstance(callback_url, str) else ""
    if not text or len(text) > _MAX_CALLBACK_LENGTH or "#" in text:
        raise HaloOidcError("invalid_callback")
    try:
        parts = urlsplit(text)
        fields = parse_qsl(
            parts.query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=_MAX_CALLBACK_FIELDS,
        )
    except ValueError:
        raise HaloOidcError("invalid_callback") from None
    if (parts.scheme, parts.netloc, parts.path) != ("haloapp", "callback", ""):
        raise HaloOidcError("invalid_callback")
    params = dict(fields)
    if len(params) != len(fields):
        raise HaloOidcError("invalid_callback")
    if not hmac.compare_digest(params.get("state", "").encode(), request.state.encode()):
        raise HaloOidcError("callback_state_mismatch")
    if "error" in params:
        raise HaloOidcError("sso_denied")
    if not (code := params.get("code")):
        raise HaloOidcError("invalid_callback")
    return code


def verify_id_token(
    id_token: Any,
    *,
    jwks: Mapping[str, Any],
    client_id: str,
    expected_nonce: str,
    issuer: str,
) -> VerifiedOidcIdentity:
    """Check an ID token's RS256 signature and claims, failing closed on anything else."""
    try:
        key = _signing_key(jwks, jwt.get_unverified_header(id_token).get("kid"))
        claims = jwt.decode(
            id_token,
            key,
            algorithms=[_ALGORITHM],
            audience=client_id,
            issuer=issuer,
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
        )
    except (jwt.PyJWTError, ValueError, TypeError):
        raise HaloOidcError("sso_identity_invalid") from None

    subject = claims["sub"]
    nonce = claims["nonce"]
    audience = claims["aud"]
    if (
        not isinstance(subject, str)
        or not 0 < len(subject) <= _MAX_SUBJECT_LENGTH
        or not isinstance(nonce, str)
        or not hmac.compare_digest(nonce.encode(), expected_nonce.encode())
        or (
            ("azp" in claims or (isinstance(audience, list) and len(audience) > 1))
            and claims.get("azp") != client_id
        )
    ):
        raise HaloOidcError("sso_identity_invalid")

    email = claims.get("email")
    return VerifiedOidcIdentity(
        issuer=issuer,
        client_id=client_id,
        subject=subject,
        email=email.strip() if isinstance(email, str) and email.strip() else None,
        email_verified=claims.get("email_verified") is True,
    )


def _signing_key(jwks: Mapping[str, Any], kid: Any) -> Any:
    keys = jwks.get("keys") if isinstance(jwks, Mapping) else None
    if not isinstance(kid, str) or not kid or not isinstance(keys, list):
        raise HaloOidcError("sso_identity_invalid")
    matches = [key for key in keys if isinstance(key, Mapping) and key.get("kid") == kid]
    if len(matches) != 1:
        raise HaloOidcError("sso_identity_invalid")
    jwk = dict(matches[0])
    if jwk.get("use", "sig") != "sig" or jwk.get("alg", _ALGORITHM) != _ALGORITHM:
        raise HaloOidcError("sso_identity_invalid")
    # Forcing RS256 makes PyJWK reject any key that is not RSA.
    return jwt.PyJWK(jwk, algorithm=_ALGORITHM).key
