from os import environ as os_environ, path as os_path
from fastapi_azure_auth.auth import SingleTenantAzureAuthorizationCodeBearer
from common.config import tfconfig, mock_enabled, mock_mode_active
from common.log import logger
import jwt
from jwt import InvalidTokenError  # base class for all PyJWT decode errors
from fastapi import HTTPException, status
import requests
from typing import List, Optional

# Before the verify_token function, initialize the JWKS client

# define scope to use in the API   
scopes = [tfconfig["oauth2_permission_scope"]["value"]]

azure_scheme = None

# Print mock settings
from rich import print as rprint
from rich.console import Console
from rich.panel import Panel

# The mock scheme is an authentication bypass by design: it authenticates
# development identities without ever talking to Entra. It is installed only
# when BOTH opt-ins are present and never outside the dev environment:
#
#   MOCK=true                     -> "run in mock mode"
#   ALLOW_INSECURE_MOCK_AUTH=true -> "I know this accepts mock identities"
#
# A stray MOCK=true application setting on the public dev deployment is
# therefore *not* enough to disable authentication there: the real Entra
# scheme stays in place and the request is rejected (issue #162).
mock_auth_active = tfconfig["env"]["value"] == "dev" and mock_mode_active

# dont apply mock on other environment than dev and only if mock_enabled is set to true
if not mock_auth_active:
    console = Console()
    if mock_enabled:
        console.print(
            Panel(
                "MOCK requested but [bold]ALLOW_INSECURE_MOCK_AUTH[/bold] is not set - "
                "refusing to install the insecure mock auth scheme",
                style="bold red",
            )
        )
        logger.error(
            "MOCK=true but ALLOW_INSECURE_MOCK_AUTH is not set - the insecure mock "
            "auth scheme was NOT installed, real Azure authentication is used"
        )
    console.print(Panel(f"MOCK [bold]DISABLED[/bold] passing real Azure Scheme", style="green"))
    azure_scheme = SingleTenantAzureAuthorizationCodeBearer(
        app_client_id=tfconfig["client_id"]["value"],  
        tenant_id=tfconfig["tenant_id"]["value"], 
        scopes={tfconfig["oauth2_permission_scope_uri"]["value"]: tfconfig["oauth2_permission_scope"]["value"]},
        allow_guest_users=True
    )
else:
    from mock.MockAzureAuthScheme import MockAzureAuthScheme
    console = Console()
    console.print(Panel(f"MOCK: [bold]ENABLED[/bold] passing Mock azure scheme", style="yellow"))
    logger.info("MOCK environment is enabled")
    # Define mock authentication scheme
    # Assign the mock scheme
 

    azure_scheme = MockAzureAuthScheme(logger)


def verify_token(
    token: str,
    required_roles: Optional[List[str]] = None,
    check_all: bool = False,
):
    """Verify a JWT token and return its claims

    Args:
        token: The JWT token string
        required_roles: Optional list of roles to check against token claims
        check_all: If True, user must have ALL roles; if False, ANY role is sufficient

    Returns:
        The token claims dictionary if validation succeeds

    Raises:
        HTTPException: If token validation fails or roles check fails
    """
    # Normalize the default away from `None` so the body always operates on
    # a list. ``None`` is the function-signature default (avoids the mutable-
    # default trap where one shared list leaks across calls), but every
    # ``if required_roles`` / ``for role in required_roles`` site below
    # expects a list.
    if required_roles is None:
        required_roles = []
    try:
        # Use the same condition pattern for consistency
        if not mock_auth_active:
            # For real Azure auth, manually verify the token
            # Get the JWKS URL for your tenant
            jwks_url = f"https://login.microsoftonline.com/{tfconfig['tenant_id']['value']}/discovery/v2.0/keys"

            # PyJWKClient handles the kid lookup + JWKS fetch + caching for us.
            # cache_jwk_set=True (default) keeps the JWKS in-memory between calls
            # so we don't re-fetch on every request.
            jwks_client = jwt.PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=3600)

            try:
                # Resolves the token's `kid` header against the JWKS and returns
                # a PyJWK with the constructed public key.
                signing_key = jwks_client.get_signing_key_from_jwt(token)
            except jwt.exceptions.PyJWKClientError as exc:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Unable to find appropriate key for token validation",
                    headers={"WWW-Authenticate": "Bearer"},
                ) from exc

            # Verify the token
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=tfconfig["client_id"]["value"]
            )

            # Check roles if required_roles is not empty
            if required_roles:
                _verify_roles(claims, required_roles, check_all)

            return claims
        else:
            # Mock implementation (issue #162).
            #
            # The caller has to present one of the mock identities the app
            # knows about. The token is NOT trusted for authorization: it is
            # only a lookup key into the server-side identity table, and the
            # roles that come back are the ones the mock itself issues. A
            # forged token can therefore not claim the Admin role, and an
            # unknown token is rejected instead of falling back to a default
            # user.
            logger.info(
                "MOCK TOKEN VERIFICATION: resolving the caller against the "
                "server-side mock identity table"
            )
            from mock.mock_identity import resolve_mock_identity

            # Raises HTTPException(401) for a missing, malformed or unknown
            # token - there is no "accept anything" fallback any more.
            claims = resolve_mock_identity(token)

            logger.info(f"Mock identity resolved with claims: {claims}")

            # Check roles if required_roles is not empty
            if required_roles:
                _verify_roles(claims, required_roles, check_all)

            return claims

    except InvalidTokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication credentials: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except HTTPException:
        # Re-raise HTTPExceptions raised by role checks (403) or kid lookup (401)
        # so the original status code and detail reach the caller instead of
        # being swallowed by the catch-all below.
        raise
    except Exception as e:
        logger.error(f"Token verification error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Failed to validate token",
            headers={"WWW-Authenticate": "Bearer"},
        )

# Add helper function for role verification
def _verify_roles(claims, required_roles, check_all=False):
    """Verify that the claims contain the required roles"""
    # Get roles from claims
    roles = claims.get("roles", [])
    
    # Normalize roles for case-insensitive comparison
    normalized_roles = [role.lower() for role in roles]
    normalized_required_roles = [role.lower() for role in required_roles]
    
    # Check if user has required roles
    has_access = False
    if check_all:
        # User must have ALL required roles
        has_access = all(role in normalized_roles for role in normalized_required_roles)
    else:
        # User must have ANY of the required roles
        has_access = any(role in normalized_roles for role in normalized_required_roles)
    
    if not has_access:
        logger.warning(f"Role check failed - User roles: {roles}, Required roles: {required_roles}")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, 
            detail="Insufficient permissions",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    logger.info(f"Role check successful for {required_roles}")
    return True
