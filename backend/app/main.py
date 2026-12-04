from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import observability
from app.api import health, incidents, investigations, recovery
from app.auth import current_user, require
from app.config import AuthUser, Role, get_settings


class Me(BaseModel):
    name: str
    role: Role


@asynccontextmanager
async def _lifespan(app: FastAPI):
    shutdown = observability.setup(get_settings().otlp_endpoint)
    try:
        yield
    finally:
        shutdown()


def create_app() -> FastAPI:
    app = FastAPI(title="OpsPilot", version="0.1.0", lifespan=_lifespan)
    observability.instrument_app(app)
    app.include_router(health.router)  # unauthenticated: used by container health checks
    # Everything else needs a valid token (viewer or above); mutating routes demand more in their own signature.
    viewer = [Depends(require(Role.viewer))]
    app.include_router(incidents.router, dependencies=viewer)
    app.include_router(investigations.router, dependencies=viewer)
    app.include_router(recovery.router, dependencies=viewer)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        observability.log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse({"detail": "internal error"}, status_code=500)  # the cause stays in the server log

    @app.get("/auth/me", response_model=Me, tags=["auth"])
    def me(user: AuthUser = Depends(current_user)) -> AuthUser:
        return user

    return app


app = create_app()
