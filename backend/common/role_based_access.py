import functools
import inspect  # Add this import
from fastapi import HTTPException
from typing import List, Callable
from common.log import logger  # Make sure logger is imported


def granted_roles(token) -> List[str]:
    """Return the roles the caller was granted, lower-cased.

    This is the single place that answers "which roles does this caller
    hold?". Both the :func:`required_roles` decorator and the handlers
    that need to decide *what* to return (rather than whether to answer
    at all) read the roles through it, so the two can never disagree.

    Two rules apply, both inherited from the decorator:

    * A token without a ``roles`` attribute carries no roles. The
      decorator rejects such a token outright; for a handler that only
      uses the roles to *narrow* its response, "no roles" has to mean
      "no elevated access" - i.e. fail closed.
    * Under the development mock scheme the roles the mock itself
      issued are authoritative: a role attribute on the token can
      never widen them (issue #162). The mock hands those over in
      ``mock_issued_roles``.

    Args:
        token: The request token (or any object carrying the claims).

    Returns:
        The granted roles, lower-cased. Empty when the caller holds none.
    """
    roles = getattr(token, "roles", None)
    if roles is None:
        return []

    issued_roles = getattr(token, "mock_issued_roles", None)
    if isinstance(issued_roles, (list, tuple)):
        roles = issued_roles

    return [str(role).lower() for role in roles]


def required_roles(required_roles: List[str], check_all: bool = False):
    def decorator(func: Callable):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            # Get the token from dependencies
            token = kwargs.get('token')
            
            if not token:
                http_ex = HTTPException(status_code=401, detail="Token is missing or invalid")
                logger.error(http_ex)
                raise http_ex
                
            if getattr(token, "roles", None) is None:
                http_ex = HTTPException(status_code=403, detail="Roles are missing in the token")
                logger.error(http_ex)
                raise http_ex

            # Under the development mock scheme the roles the mock itself
            # issued are authoritative: a role attribute on the token can
            # never widen them. The mock resolves the caller against its
            # server-side identity table and hands the granted roles over
            # in `mock_issued_roles`, so a forged payload claiming "Admin"
            # stops at the token and never reaches this gate (issue #162).
            # `granted_roles` applies that precedence, so the decorator and
            # the handlers that read the roles directly agree by construction.
            normalized_roles = granted_roles(token)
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
                http_ex = HTTPException(status_code=403, detail="You do not have access to this resource")

                logger.error(f"403 - Access denied: {http_ex.detail} (Status: {http_ex.status_code})")  # )
                raise http_ex
                
            logger.info(f"Role check - Role check successful for {required_roles}")
            return await func(*args, **kwargs)
        
        # Correctly set the signature using inspect module
        if hasattr(inspect, 'signature'):
            # Modern Python versions
            wrapper.__signature__ = inspect.signature(func)
        
        return wrapper
    return decorator