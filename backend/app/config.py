import enum
from datetime import UTC, datetime
from typing import Literal
from functools import lru_cache

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Role(enum.StrEnum):
    viewer = "viewer"  # read incidents, investigations, proposals, audit history
    operator = "operator"  # + create incidents, run investigations, generate proposals
    approver = "approver"  # + approve, reject and execute recovery actions


# Names the system itself writes into the audit log. No token may claim one: an action "decided by agent" or "by
# system" must never be something a person (or a stolen token) could have done.
RESERVED_ACTORS = frozenset({"agent", "system", "anonymous"})


class AuthUser(BaseModel):
    """A principal that may call the API with `Authorization: Bearer <token>`.
    `expires_at` (timezone-aware, optional) makes the credential stop working at that instant."""

    name: str = Field(min_length=1, max_length=100)
    role: Role
    token: str
    expires_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        if v.strip().lower() in RESERVED_ACTORS:
            raise ValueError(f"user name {v!r} is reserved for system actors")
        return v

    @field_validator("expires_at")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("expires_at must include a timezone (for example 2027-01-01T00:00:00Z)")
        return v.astimezone(UTC) if v else v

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
    # Investigation LLM: "stub" (deterministic, offline), "anthropic" or "nvidia" (NIM, OpenAI-compatible).
    llm_provider: str = "stub"
    llm_model: str = "claude-sonnet-5-5"
    anthropic_api_key: SecretStr | None = None  # SecretStr: never printed by repr, logs or settings dumps
    nvidia_api_key: SecretStr | None = None
    nvidia_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    llm_timeout_s: float = Field(default=60.0, gt=0)  # per HTTP attempt
    llm_max_attempts: int = Field(default=3, ge=1, le=6)  # HTTP attempts per model call (retries are bounded)
    llm_max_output_tokens: int = Field(default=2000, ge=256, le=8000)
    llm_max_input_chars: int = Field(default=60_000, ge=2_000)  # evidence beyond this is not sent, and is reported
    llm_backoff_s: float = Field(default=1.0, ge=0)
    # Durable investigation runs. "inline": the request that created a run also claims and executes it (same lease
    # and recovery rules as a worker). "worker": the request only enqueues and waits up to investigation_wait_s for
    # the separate worker process (`python -m app.worker`) to finish it; a longer run answers 202 and is polled.
    investigation_execution: Literal["inline", "worker"] = "inline"
    investigation_wait_s: float = Field(default=30.0, ge=0, le=60)
    investigation_lease_s: float = Field(default=120.0, gt=0)  # a run not heard from for this long is presumed dead
    investigation_max_attempts: int = Field(default=3, ge=1)
    investigation_retry_backoff_s: float = Field(default=5.0, ge=0)  # doubles with every failed attempt
    worker_poll_s: float = Field(default=2.0, gt=0)
    # Post-action verification (phase E). Windows and intervals are seconds of telemetry time.
    verify_baseline_s: float = Field(default=300.0, gt=0)  # pre-action window the baseline is read from
    verify_poll_interval_s: float = Field(default=10.0, gt=0)  # between verification attempts
    verify_deadline_s: float = Field(default=120.0, gt=0)  # after this the verification ends, whatever it saw
    verify_min_requests: int = Field(default=3, ge=1)  # post-action requests needed before a service counts as measured
    verify_error_rate_max: float = Field(default=0.0, ge=0, le=1)  # highest error rate still called healthy
    verify_required_healthy_polls: int = Field(default=2, ge=1)  # consecutive healthy attempts to call it recovered
    verify_stale_after_s: float = Field(default=60.0, gt=0)  # newest post-action request older than this is stale
    verify_max_attempts: int = Field(default=50, ge=1)
    verify_window_s: float = Field(default=30.0, gt=0)  # each attempt judges the requests of this recent window
    # Control token the executor presents to the simulator's /actions (and the one the simulators are started with).
    # Unset: the simulators disable their control endpoints and recovery actions fail closed.
    sim_control_token: SecretStr | None = None
    # Per-user request budgets per minute (in-process sliding window, one API process): consequential operations
    # (investigate, propose, approve, reject, execute) and the verification poll the incident page repeats.
    rate_limit_per_min: int = Field(default=30, ge=1)
    rate_limit_poll_per_min: int = Field(default=120, ge=1)
    action_stale_s: float = Field(default=300.0, gt=0)  # an `executing` action older than this is marked interrupted
    # API users as JSON: [{"name": "...", "role": "viewer|operator|approver", "token": "..."}].
    # Empty means nobody can authenticate, so every protected endpoint answers 401 (fail closed).
    auth_users: list[AuthUser] = []
    # OTLP/HTTP endpoint for OpsPilot's own telemetry (e.g. http://otel-collector:4318). Unset = disabled.
    otlp_endpoint: str | None = None

    @field_validator("sim_control_token")
    @classmethod
    def _strong_control_token(cls, v: SecretStr | None) -> SecretStr | None:
        if v is not None and (len(v.get_secret_value()) < 20 or "change-me" in v.get_secret_value().lower()):
            raise ValueError("sim_control_token must be at least 20 characters and not a placeholder")
        return v

    @field_validator("auth_users")
    @classmethod
    def _unique_users(cls, users: list[AuthUser]) -> list[AuthUser]:
        if len({u.name for u in users}) != len(users) or len({u.token for u in users}) != len(users):
            raise ValueError("auth_users must have unique names and unique tokens")
        return users


@lru_cache
def get_settings() -> Settings:
    return Settings()
