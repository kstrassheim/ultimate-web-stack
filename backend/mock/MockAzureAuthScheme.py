from fastapi import HTTPException, Request, status

from common.local_client import client_host, is_loopback_host
from mock.mock_identity import resolve_mock_identity


class MockAzureAuthScheme:
    """Development-only authentication scheme.

    This scheme exists so the stack can run locally without an Entra tenant.
    It is *not* an authentication implementation - it is a stand-in for one -
    and it is kept behind two guards so it can never become the reason a
    deployment is open (issue #162):

    1. **Loopback only.** A request is only served when it arrives from the
       machine the backend runs on. The public dev deployment therefore
       never authenticates anybody through this scheme, even if the mock
       gets switched on there.
    2. **Server-issued roles.** The token is not trusted for authorization:
       it is only a lookup key into the mock identity table
       (:mod:`mock.mock_identity`), and the roles that come back are the
       ones the mock itself issues. A payload cannot invent a role - it can
       only name one of the mock identities the app knows.

    The scheme is only installed when the backend runs in the dev
    environment *and* both ``MOCK=true`` and ``ALLOW_INSECURE_MOCK_AUTH=true``
    are set - see :mod:`common.auth`.
    """

    def __init__(self, logger):
        self.logger = logger
        logger.info(
            "Initializing MockAzureAuthScheme (loopback-only, server-issued roles)"
        )

    async def __call__(self, request: Request, security_scopes=None):
        self.logger.info("MockAzureAuthScheme called - resolving the caller")

        # Guard 1: only the local machine may use the mock scheme.
        host = client_host(getattr(request, "client", None))
        if not is_loopback_host(host):
            self.logger.warning(
                f"MockAzureAuthScheme: rejecting request from non-local client {host!r}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Mock authentication is only available to local clients",
            )

        # Grab the raw Authorization header
        auth_header = request.headers.get("Authorization", "")
        raw_token = ""

        # If there's a Bearer token, extract it
        if auth_header.startswith("Bearer "):
            raw_token = auth_header[len("Bearer ") :].strip()
            self.logger.info(
                f"MockAzureAuthScheme: Found Bearer token of length {len(raw_token)}"
            )
        else:
            self.logger.info("MockAzureAuthScheme: No Bearer token found in headers")

        if not raw_token:
            self.logger.warning(
                "MockAzureAuthScheme: no token presented - refusing to authenticate"
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Guard 2: the token is only a lookup key. The claims - and above all
        # the roles - are the ones the mock issues itself. An unknown or
        # malformed token is rejected instead of falling back to a default
        # user.
        claims = resolve_mock_identity(raw_token)
        self.logger.info(
            f"MockAzureAuthScheme: resolved mock identity {claims.get('mock_identity')!r}"
        )

        # Build a token object from the claims
        class DecodedToken:
            def __init__(self, claims: dict):
                # Copy all claims as attributes
                for key, value in claims.items():
                    setattr(self, key, value)
                # Provide a default if "roles" not present
                if not hasattr(self, "roles"):
                    self.roles = []
                # The roles the mock itself issued. The role gate prefers
                # these over the ``roles`` attribute, so a token attribute
                # can never widen the granted roles.
                self.mock_issued_roles = list(self.roles)

        return DecodedToken(claims)
