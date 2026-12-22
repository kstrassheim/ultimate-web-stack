"""Tests for the development-only mock authentication scheme (issue #162).

The scheme is the seam that lets the stack run without an Entra tenant, so
it is also the seam that could turn a reachable deployment into an open
API. These tests pin down the two guards that make it safe:

1. it only serves loopback clients, and
2. it grants only the roles the mock itself issues.
"""

import base64
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from mock.MockAzureAuthScheme import MockAzureAuthScheme


class _CapturingLogger:
    """Minimal logger stub - the scheme only logs."""

    def __init__(self):
        self.messages = []

    def _record(self, level, message):
        self.messages.append((level, str(message)))

    def debug(self, message):
        self._record("debug", message)

    def info(self, message):
        self._record("info", message)

    def warning(self, message):
        self._record("warning", message)

    def error(self, message):
        self._record("error", message)

    def critical(self, message):
        self._record("critical", message)


def _b64url(payload: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _token(payload: dict) -> str:
    """Build a JWT-shaped token. The signature is irrelevant: the mock never
    trusts the token, it only looks the identity up in its own table."""
    return f"{_b64url({'alg': 'HS256', 'typ': 'JWT'})}.{_b64url(payload)}.signature"


def _request(token: str | None, client_host: str = "127.0.0.1") -> Request:
    headers = []
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/user-data",
        "raw_path": b"/api/user-data",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": (client_host, 54321),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope)


@pytest.fixture
def scheme():
    return MockAzureAuthScheme(_CapturingLogger())


@pytest.mark.asyncio
async def test_local_client_with_a_known_identity_is_authenticated(scheme):
    token = _token({"sub": "mad-scientist-id", "oid": "mad-scientist-id"})
    decoded = await scheme(_request(token))

    assert decoded.sub == "mad-scientist-id"
    assert decoded.roles == ["Admin"]
    assert decoded.name == "Rintaro Okabe"


@pytest.mark.asyncio
async def test_roles_come_from_the_server_side_table_not_the_token(scheme):
    """A forged payload must not be able to mint the Admin role."""
    token = _token({
        "sub": "mayushii-id",
        "oid": "mayushii-id",
        "roles": ["Admin"],
        "name": "Forged Name",
    })
    decoded = await scheme(_request(token))

    assert decoded.roles == []
    assert decoded.name == "Mayuri Shiina"
    # The roles the mock issued are handed over explicitly, so the role gate
    # can prefer them over anything the token claims.
    assert decoded.mock_issued_roles == []


@pytest.mark.asyncio
async def test_unknown_identity_is_rejected(scheme):
    token = _token({"sub": "attacker", "roles": ["Admin"]})
    with pytest.raises(HTTPException) as excinfo:
        await scheme(_request(token))
    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
async def test_missing_token_is_rejected(scheme):
    """No token means no authentication - the mock never invents a user."""
    with pytest.raises(HTTPException) as excinfo:
        await scheme(_request(None))
    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
async def test_malformed_token_is_rejected(scheme):
    with pytest.raises(HTTPException) as excinfo:
        await scheme(_request("not-a-jwt"))
    assert excinfo.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("client_host", [
    "203.0.113.7",      # a public address
    "10.0.0.5",        # a private LAN address
    "169.254.169.254",  # a link-local metadata address
])
async def test_non_local_client_is_rejected(scheme, client_host):
    """The public dev deployment must never authenticate through the mock.

    This is the guard that keeps a stray MOCK=true application setting from
    turning the reachable dev host into an open API (issue #162).
    """
    token = _token({"sub": "mad-scientist-id", "oid": "mad-scientist-id"})
    with pytest.raises(HTTPException) as excinfo:
        await scheme(_request(token, client_host=client_host))
    assert excinfo.value.status_code == 403
    assert "local clients" in str(excinfo.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_host", ["127.0.0.1", "127.0.0.53", "::1"])
async def test_loopback_clients_are_served(scheme, client_host):
    token = _token({"sub": "mad-scientist-id", "oid": "mad-scientist-id"})
    decoded = await scheme(_request(token, client_host=client_host))
    assert decoded.sub == "mad-scientist-id"
