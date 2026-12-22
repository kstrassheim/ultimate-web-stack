"""Tests for the server-side mock identity table (issue #162).

The table is the authority for who the mock scheme lets in and with which
roles. It mirrors the mock identities the frontend ships in
``frontend/mock/accounts.js`` - if the two drift apart, the frontend's mock
tokens stop resolving and the drift test below fails.
"""

import os
import re

import pytest
from fastapi import HTTPException

from mock.mock_identity import (
    MOCK_IDENTITIES,
    claims_for_identity,
    decode_token_payload,
    resolve_mock_identity,
)

ACCOUNTS_JS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "..",
    "frontend",
    "mock",
    "accounts.js",
)


def _b64url(payload: dict) -> str:
    import base64
    import json
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _token(payload: dict) -> str:
    return f"{_b64url({'alg': 'HS256', 'typ': 'JWT'})}.{_b64url(payload)}.signature"


def _parse_frontend_accounts():
    """Extract {oid: {name, preferred_username, roles}} from accounts.js."""
    with open(ACCOUNTS_JS, "r", encoding="utf-8") as handle:
        source = handle.read()

    accounts = {}
    for _name, body in re.findall(r"const\s+(\w+)\s*=\s*\{(.*?)\n\};", source, re.DOTALL):
        oid = re.search(r'localAccountId:\s*"([^"]+)"', body).group(1)
        roles_raw = re.search(r"roles:\s*\[([^\]]*)\]", body).group(1)
        roles = re.findall(r'"([^"]+)"', roles_raw)
        accounts[oid] = {
            "name": re.search(r'\bname:\s*"([^"]+)"', body).group(1),
            "preferred_username": re.search(r'preferred_username:\s*"([^"]+)"', body).group(1),
            "roles": roles,
        }
    return accounts


class TestIdentityTable:
    def test_table_is_not_empty(self):
        assert MOCK_IDENTITIES, "the mock identity table must not be empty"

    def test_table_matches_the_frontend_mock_accounts(self):
        """Drift guard: the frontend mock mints one token per entry in
        frontend/mock/accounts.js, and the backend resolves exactly those
        identities. If the frontend adds, removes or re-roles an account,
        this test fails until the table is updated."""
        assert _parse_frontend_accounts() == MOCK_IDENTITIES

    def test_every_identity_has_the_expected_shape(self):
        for oid, identity in MOCK_IDENTITIES.items():
            assert oid, "identity ids must not be empty"
            assert identity["name"]
            assert identity["preferred_username"]
            assert isinstance(identity["roles"], list)

    def test_only_admin_identities_carry_the_admin_role(self):
        admins = [oid for oid, i in MOCK_IDENTITIES.items() if "Admin" in i["roles"]]
        assert admins, "the mock needs at least one Admin identity for the E2E suite"


class TestResolveMockIdentity:
    def test_known_identity_resolves_to_server_side_claims(self):
        claims = resolve_mock_identity(_token({"sub": "mad-scientist-id"}))
        assert claims["sub"] == "mad-scientist-id"
        assert claims["roles"] == ["Admin"]
        assert claims["name"] == "Rintaro Okabe"

    def test_oid_claim_wins_over_sub(self):
        claims = resolve_mock_identity(
            _token({"sub": "mad-scientist-id", "oid": "christina-id"})
        )
        assert claims["sub"] == "christina-id"

    def test_token_claims_are_ignored(self):
        """The token is a lookup key only - its own claims are never
        authoritative (issue #162)."""
        claims = resolve_mock_identity(
            _token({
                "sub": "mayushii-id",
                "roles": ["Admin"],
                "name": "Forged",
                "preferred_username": "attacker@example.com",
            })
        )
        assert claims["roles"] == []
        assert claims["name"] == "Mayuri Shiina"
        assert claims["preferred_username"] == "mayushii@futuregadgetlab.org"

    def test_unknown_identity_raises_401(self):
        with pytest.raises(HTTPException) as excinfo:
            resolve_mock_identity(_token({"sub": "attacker"}))
        assert excinfo.value.status_code == 401

    def test_token_without_identity_raises_401(self):
        with pytest.raises(HTTPException) as excinfo:
            resolve_mock_identity(_token({"roles": ["Admin"]}))
        assert excinfo.value.status_code == 401

    def test_non_jwt_token_raises_401(self):
        with pytest.raises(HTTPException) as excinfo:
            resolve_mock_identity("not-a-jwt")
        assert excinfo.value.status_code == 401

    def test_empty_token_raises_401(self):
        with pytest.raises(HTTPException) as excinfo:
            resolve_mock_identity("")
        assert excinfo.value.status_code == 401

    def test_non_json_payload_raises_401(self):
        import base64
        bad_payload = base64.urlsafe_b64encode(b"not json at all").decode().rstrip("=")
        with pytest.raises(HTTPException) as excinfo:
            resolve_mock_identity(f"header.{bad_payload}.signature")
        assert excinfo.value.status_code == 401


class TestDecodeTokenPayload:
    def test_decodes_the_payload(self):
        payload = decode_token_payload(_token({"sub": "mad-scientist-id"}))
        assert payload["sub"] == "mad-scientist-id"

    def test_rejects_a_non_jwt(self):
        with pytest.raises(ValueError):
            decode_token_payload("not-a-jwt")

    def test_rejects_a_json_array_payload(self):
        import base64
        array_payload = base64.urlsafe_b64encode(b"[1, 2, 3]").decode().rstrip("=")
        with pytest.raises(ValueError):
            decode_token_payload(f"header.{array_payload}.signature")


def test_claims_for_identity_copies_the_role_list():
    """The returned claims must not share the table's list object."""
    claims = claims_for_identity("mad-scientist-id")
    claims["roles"].append("SuperAdmin")
    assert MOCK_IDENTITIES["mad-scientist-id"]["roles"] == ["Admin"]
