"""Bearer-token authentication and role-based authorization.

The authenticated user's name, not anything in the request body, is the actor recorded in the audit log."""

import hmac
import math
import uuid
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app import observability as obs
from app.config import AuthUser, Role, get_settings
from app.db import get_session
from app.models import AuditLog
from app.ratelimit import RateLimiter

_bearer = HTTPBearer(auto_error=False)
_RANK = {Role.viewer: 0, Role.operator: 1, Role.approver: 2}


def _deny(code: int, detail: str, reason: str) -> HTTPException:
    obs.count_auth_failure(reason)
    obs.log.warning("request denied: %s", reason)
    headers = {"WWW-Authenticate": "Bearer"} if code == status.HTTP_401_UNAUTHORIZED else None
    return HTTPException(code, detail, headers=headers)


def _now() -> datetime:  # a seam so tests can move the clock
    return datetime.now(UTC)


def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> AuthUser:
    """Resolve the bearer token to a configured user (constant-time comparison)."""
    if creds is not None:
        presented = creds.credentials.encode()
        match = None
        for user in get_settings().auth_users:  # no early exit: timing does not reveal which user matched
            if hmac.compare_digest(user.token.encode(), presented):
                match = user
        if match is not None:
            if match.expires_at is not None and _now() >= match.expires_at:
                raise _deny(status.HTTP_401_UNAUTHORIZED, "token expired", "expired")
            return match
    raise _deny(status.HTTP_401_UNAUTHORIZED, "missing or invalid token", "unauthenticated")


def require(role: Role):
    """Dependency factory: the caller must hold at least `role`."""

    def check(user: AuthUser = Depends(current_user)) -> AuthUser:
        if _RANK[user.role] < _RANK[role]:
            raise _deny(status.HTTP_403_FORBIDDEN, f"this action requires the {role.value} role", "forbidden")
        return user

    return check


def guard(role: Role, *, bucket: str = "sensitive", limit: str = "rate_limit_per_min"):
    """Dependency for consequential operations: the caller must hold `role` AND be within their request budget.
    A role refusal on a proposal route is written to the audit trail (actor, operation, required and actual role);
    unauthenticated requests are only logged and counted (an audit row per anonymous request would be a flood)."""

    def check(request: Request, session: Session = Depends(get_session), user: AuthUser = Depends(current_user)) -> AuthUser:
        if _RANK[user.role] < _RANK[role]:
            try:
                target = uuid.UUID(str(request.path_params.get("proposal_id")))
            except ValueError:
                target = None
            if target is not None:
                route = request.scope.get("route")
                session.add(AuditLog(actor=user.name, event="access.denied", entity_type="action_proposal", entity_id=target,
                                     details={"operation": f"{request.method} {getattr(route, 'path', request.url.path)}",
                                              "required_role": role.value, "role": user.role.value}))
                session.commit()
            raise _deny(status.HTTP_403_FORBIDDEN, f"this action requires the {role.value} role", "forbidden")
        if not hasattr(request.app.state, "limiter"):
            request.app.state.limiter = RateLimiter()
        wait = request.app.state.limiter.hit((bucket, user.name), getattr(get_settings(), limit))
        if wait:
            obs.count_auth_failure("rate_limited")
            obs.log.warning("request denied: rate_limited user=%s bucket=%s", user.name, bucket)
            seconds = math.ceil(wait)
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"rate limit exceeded: retry in {seconds}s",
                                headers={"Retry-After": str(seconds)})
        return user

    return check
