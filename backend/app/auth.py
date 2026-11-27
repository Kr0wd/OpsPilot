"""Bearer-token authentication and role-based authorization.

The authenticated user's name, not anything in the request body, is the actor recorded in the audit log."""

import hmac

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import observability as obs
from app.config import AuthUser, Role, get_settings

_bearer = HTTPBearer(auto_error=False)
_RANK = {Role.viewer: 0, Role.operator: 1, Role.approver: 2}


def _deny(code: int, detail: str, reason: str) -> HTTPException:
    obs.count_auth_failure(reason)
    obs.log.warning("request denied: %s", reason)
    headers = {"WWW-Authenticate": "Bearer"} if code == status.HTTP_401_UNAUTHORIZED else None
    return HTTPException(code, detail, headers=headers)


def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> AuthUser:
    """Resolve the bearer token to a configured user (constant-time comparison)."""
    if creds is not None:
        presented = creds.credentials.encode()
        match = None
        for user in get_settings().auth_users:  # no early exit: timing does not reveal which user matched
            if hmac.compare_digest(user.token.encode(), presented):
                match = user
        if match is not None:
            return match
    raise _deny(status.HTTP_401_UNAUTHORIZED, "missing or invalid token", "unauthenticated")


def require(role: Role):
    """Dependency factory: the caller must hold at least `role`."""

    def check(user: AuthUser = Depends(current_user)) -> AuthUser:
        if _RANK[user.role] < _RANK[role]:
            raise _deny(status.HTTP_403_FORBIDDEN, f"this action requires the {role.value} role", "forbidden")
        return user

    return check
