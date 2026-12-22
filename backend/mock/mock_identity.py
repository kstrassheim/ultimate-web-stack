"""Server-side authority for the development-only mock identities.

Issue #162: the mock authentication scheme used to decode *any* bearer
token as a JWT and copy its claims - including ``roles`` - onto the request
token. Nothing was signed, nothing was checked, so a forged, self-signed
token could claim the ``Admin`` role. On the publicly reachable dev
deployment that was one stray application setting away from a complete
authentication bypass.

The mock no longer takes authorization input from the token:

* the token payload is decoded **without** signature verification and is
  used only as a lookup key into the table below, and
* the roles the request is granted come from this table, so a payload
  cannot invent a role - it can only name one of the mock identities the
  app already knows.

What that does and does not buy: the identities below are the development
identities the frontend mock ships, so their names are not secret. The
security boundary of the mock is therefore *locality*, not token secrecy -
the scheme only serves clients on the machine the backend runs on, and it
is only installed when the developer opted in explicitly (see
:mod:`common.auth`). A remote caller can neither reach the scheme nor
mint a role in it; a caller that already runs code on the machine could
name an identity, but it could equally well read the source.

The table mirrors the mock identities the frontend ships in
``frontend/mock/accounts.js`` (the mock MSAL mints one token per entry).
``backend/mock/mock_identity_test.py`` fails if the two drift apart.
"""

import base64
import json

from fastapi import HTTPException, status

# The issuer claim the mock stamps on the identities it resolves.
MOCK_ISSUER = "mock://ultimate-web-stack"

# The mock identities, keyed by the ``oid``/``sub`` the frontend mock puts in
# its tokens. Keep in sync with ``frontend/mock/accounts.js``.
MOCK_IDENTITIES = {
    "mayushii-id": {
        "name": "Mayuri Shiina",
        "preferred_username": "mayushii@futuregadgetlab.org",
        "roles": [],
    },
    "mad-scientist-id": {
        "name": "Rintaro Okabe",
        "preferred_username": "hououin.kyouma@futuregadgetlab.org",
        "roles": ["Admin"],
    },
    "christina-id": {
        "name": "Kurisu Makise",
        "preferred_username": "christina@futuregadgetlab.org",
        "roles": ["Admin"],
    },
    "john-titor-id": {
        "name": "Suzuha Amane",
        "preferred_username": "john.titor@futuregadgetlab.org",
        "roles": [],
    },
    "super-hacker-id": {
        "name": "Itaru Hashida",
        "preferred_username": "daru@futuregadgetlab.org",
        "roles": ["Admin"],
    },
}


def _b64url_decode(segment: str) -> bytes:
    """Decode a base64url segment, restoring the stripped padding."""
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def decode_token_payload(token: str) -> dict:
    """Return the payload of a JWT-shaped token **without** verifying it.

    This is deliberately not a verification step: the returned claims are
    only ever used as a lookup key for :func:`resolve_mock_identity`. No
    authorization decision is taken from the token's contents, which is why
    the mock can safely run without a signing key.
    """
    if not token or not isinstance(token, str):
        raise ValueError("empty token")

    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("token is not a JWT")

    try:
        payload = json.loads(_b64url_decode(parts[1]))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"token payload is not valid base64url JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError("token payload is not a JSON object")

    return payload


def claims_for_identity(identity_id: str) -> dict:
    """Return the claims the mock issues for ``identity_id``."""
    identity = MOCK_IDENTITIES[identity_id]
    return {
        "sub": identity_id,
        "name": identity["name"],
        "preferred_username": identity["preferred_username"],
        "roles": list(identity["roles"]),
        "mock_identity": identity_id,
        "iss": MOCK_ISSUER,
    }


def resolve_mock_identity(token: str) -> dict:
    """Resolve ``token`` to one of the mock identities.

    Returns the claims the mock issues for that identity. Raises
    ``HTTPException`` 401 when the token is missing, malformed, or does not
    belong to a known mock identity - the mock never falls back to a
    "default user", because that would turn an unknown token into an
    authenticated one.
    """
    try:
        payload = decode_token_payload(token)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication credentials: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    identity_id = payload.get("oid") or payload.get("sub")
    if not identity_id or identity_id not in MOCK_IDENTITIES:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials: unknown mock identity",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return claims_for_identity(identity_id)
