"""JWT behaviour pinned across the python-jose -> PyJWT swap."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest

from aegisforge.auth.security import create_access_token, decode_token
from aegisforge.config import Settings


def _settings(secret: str = "unit-test-secret-0123456789abcdef", minutes: int = 30) -> Settings:
    return Settings(_env_file=None, database_url="sqlite:///:memory:", secret_key=secret, access_token_expire_minutes=minutes)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forge(header: dict, payload: dict, secret: str | None) -> str:
    h, p = _b64(json.dumps(header).encode()), _b64(json.dumps(payload).encode())
    sig = b"" if secret is None else hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{_b64(sig)}"


def test_roundtrip():
    s = _settings()
    assert decode_token(create_access_token("user-1", s), s)["sub"] == "user-1"


def test_expired_token_rejected():
    s = _settings(minutes=-1)
    with pytest.raises(ValueError):
        decode_token(create_access_token("u", s), s)


def test_wrong_secret_rejected():
    with pytest.raises(ValueError):
        decode_token(create_access_token("u", _settings()), _settings("another-secret-0123456789abcdefgh"))


def test_tampered_payload_rejected():
    s = _settings()
    h, _, sig = create_access_token("u", s).split(".")
    forged = f"{h}.{_b64(json.dumps({'sub': 'admin', 'exp': int(time.time()) + 999}).encode())}.{sig}"
    with pytest.raises(ValueError):
        decode_token(forged, s)


def test_alg_none_rejected():
    s = _settings()
    token = _forge({"alg": "none", "typ": "JWT"}, {"sub": "admin", "exp": int(time.time()) + 999}, None)
    with pytest.raises(ValueError):
        decode_token(token, s)


@pytest.mark.parametrize("alg", ["RS256", "ES256", "HS512", "HS384"])
def test_other_algorithms_rejected_even_with_valid_hmac(alg):
    s = _settings()
    token = _forge({"alg": alg, "typ": "JWT"}, {"sub": "admin", "exp": int(time.time()) + 999}, s.secret_key)
    with pytest.raises(ValueError):
        decode_token(token, s)


def test_token_from_previous_library_format_still_valid():
    """A standard HS256 token (what python-jose issued) must keep working across the swap."""
    s = _settings()
    token = _forge({"alg": "HS256", "typ": "JWT"}, {"sub": "legacy-user", "exp": int(time.time()) + 600}, s.secret_key)
    assert decode_token(token, s)["sub"] == "legacy-user"


def test_asymmetric_public_key_cannot_be_used_as_hmac_secret():
    """The advisory class (key confusion): a PEM public key as the 'secret' is rejected, not accepted."""
    import jwt

    pem = b"-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE\n-----END PUBLIC KEY-----\n"
    with pytest.raises(Exception):  # noqa: B017 - any refusal is acceptable; silently signing is not
        jwt.encode({"sub": "x"}, pem, algorithm="HS256")


@pytest.mark.parametrize("garbage", ["", "abc", "a.b", "a.b.c", "....", "Bearer x"])
def test_garbage_rejected(garbage):
    with pytest.raises(ValueError):
        decode_token(garbage, _settings())
