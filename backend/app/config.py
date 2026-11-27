import enum
from functools import lru_cache

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Role(enum.StrEnum):
    viewer = "viewer"  # read incidents, investigations, proposals, audit history
    operator = "operator"  # + create incidents, run investigations, generate proposals
    approver = "approver"  # + approve, reject and execute recovery actions


class AuthUser(BaseModel):
    """A principal that may call the API with `Authorization: Bearer <token>`."""

    name: str = Field(min_length=1, max_length=100)
    role: Role
    token: str

    @field_validator("token")
    @classmethod
    def _strong_token(cls, v: str) -> str:
        if len(v) < 20 or "change-me" in v.lower():
            raise ValueError("token must be at least 20 characters and not a placeholder (generate a random one)")
        return v


class Settings(BaseSettings):
    """Runtime configuration, overridable via OPSPILOT_* environment variables."""

    model_config = SettingsConfigDict(env_prefix="OPSPILOT_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://opspilot:opspilot@localhost:5432/opspilot"
    # Telemetry backends; consumed by the real adapters in a later phase.
    prometheus_url: str = "http://localhost:9090"
    loki_url: str = "http://localhost:3100"
    tempo_url: str = "http://localhost:3200"
    telemetry_timeout_s: float = 5.0
    # The only services recovery actions may touch (the executor's sandbox), and where to reach them.
    simulator_urls: dict[str, str] = {
        "gateway": "http://localhost:8001",
        "orders": "http://localhost:8002",
        "payments": "http://localhost:8003",
    }
    # Investigation LLM: "stub" (deterministic, offline) or "anthropic".
    llm_provider: str = "stub"
    llm_model: str = "claude-sonnet-5-5"
    anthropic_api_key: str | None = None
    # API users as JSON: [{"name": "...", "role": "viewer|operator|approver", "token": "..."}].
    # Empty means nobody can authenticate, so every protected endpoint answers 401 (fail closed).
    auth_users: list[AuthUser] = []
    # OTLP/HTTP endpoint for OpsPilot's own telemetry (e.g. http://otel-collector:4318). Unset = disabled.
    otlp_endpoint: str | None = None

    @field_validator("auth_users")
    @classmethod
    def _unique_users(cls, users: list[AuthUser]) -> list[AuthUser]:
        if len({u.name for u in users}) != len(users) or len({u.token for u in users}) != len(users):
            raise ValueError("auth_users must have unique names and unique tokens")
        return users


@lru_cache
def get_settings() -> Settings:
    return Settings()
