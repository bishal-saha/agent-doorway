"""Typed configuration, read from DOORWAY_* environment variables (and an optional .env file).

Provider keys also accept their usual names (ANTHROPIC_API_KEY, OPENAI_API_KEY), so a key that is
already in the environment needs no renaming.
"""

import re
from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TENANT_KEY = re.compile(r"[a-z0-9][a-z0-9-]{1,38}")  # the tenant slug rule (admin/service.py)


class Settings(BaseSettings):
    """Every setting the gateway reads. Invalid values stop the app at startup."""

    # hide_input_in_errors: a bad value (e.g. a DSN missing +asyncpg) must not print its password.
    model_config = SettingsConfigDict(
        env_prefix="DOORWAY_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        validate_by_name=True,  # Settings(anthropic_api_key=...) works in code and tests
    )

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+asyncpg://doorway:doorway@localhost:5432/doorway"
    redis_url: str = "redis://localhost:6379/0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    probe_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # Providers. Each one is enabled by its settings; none is needed to run or test the gateway.
    # SecretStr: printing or logging the settings shows "**********", never the key.
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("DOORWAY_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    )
    anthropic_base_url: str = "https://api.anthropic.com"
    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("DOORWAY_OPENAI_API_KEY", "OPENAI_API_KEY"),
    )
    # Any OpenAI-compatible server, including the /v1 part, e.g. http://localhost:11434/v1.
    openai_base_url: str | None = None
    mock_provider_enabled: bool = True
    # Aliases with ordered fallback chains, as JSON in DOORWAY_MODEL_ROUTES, e.g.
    # {"smart": ["claude-sonnet-5-5", "gpt-5", "mock"]}.
    model_routes: dict[str, list[str]] = Field(default_factory=dict)
    upstream_timeout_seconds: float = Field(default=60.0, gt=0, le=600)

    # Reliability (phase 3). Retries are per target in a fallback chain, first try included.
    retry_max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_seconds: float = Field(default=0.2, ge=0, le=10)
    retry_cap_seconds: float = Field(default=2.0, ge=0, le=60)
    breaker_failure_threshold: int = Field(default=5, ge=1, le=1000)
    breaker_window_seconds: float = Field(default=60.0, gt=0, le=3600)
    breaker_cooldown_seconds: float = Field(default=30.0, gt=0, le=3600)
    breaker_trial_timeout_seconds: float = Field(default=10.0, gt=0, le=600)
    # Token buckets: requests per minute (bursts up to the same number). 0 turns a limit off.
    rate_limit_key_per_minute: int = Field(default=600, ge=0)
    rate_limit_tenant_per_minute: int = Field(default=3000, ge=0)

    # Policies (phase 4): a directory of <tenant-slug>.yaml files (+ optional _default.yaml).
    # Unset: every tenant gets the built-in default (all models, guardrails standard, no redaction).
    policy_dir: Path | None = None
    # How often a policy file is re-checked for changes (hot reload), in seconds.
    policy_reload_seconds: float = Field(default=2.0, gt=0, le=300)

    # Egress (phase 5b): upstream MCP servers come from tenant policies, so the gateway refuses to
    # connect to internal and cloud-metadata addresses. Narrow, explicit exceptions, per tenant
    # slug ("*" = every tenant): host names (optionally "host:port") and CIDRs, as JSON, e.g.
    # DOORWAY_EGRESS_ALLOWED_HOSTS='{"kestrel": ["kestrel-mcp:8000"]}'.
    egress_allowed_hosts: dict[str, list[str]] = Field(default_factory=dict)
    egress_allowed_cidrs: dict[str, list[str]] = Field(default_factory=dict)

    # Metering (phase 6): a price file to use instead of the one shipped with the gateway.
    prices_file: Path | None = None

    # Audit (phase 6b): the Ed25519 key that signs checkpoints of each tenant's chain head, and
    # where the signed lines go (outside Postgres). Unset: no checkpoints, and `doorway audit
    # verify` warns that a full rewrite of the table can't be detected. The public key verifies;
    # it defaults to the signing key's ".pub" file beside it.
    audit_signing_key_file: Path | None = None
    audit_public_key_file: Path | None = None
    checkpoint_dir: Path | None = None
    checkpoint_interval_seconds: float = Field(default=300.0, gt=0, le=86400)
    # How often captured bodies past their tenant's retention are deleted, in seconds.
    body_purge_interval_seconds: float = Field(default=3600.0, gt=0, le=86400)

    # Observability (phase 7): traces go over OTLP/HTTP to this base URL (e.g. http://tempo:4318);
    # unset, spans are not exported. Metrics are served on their own port (0 turns it off), not
    # on the API port: their labels name tenants and teams.
    otel_endpoint: str | None = None
    otel_service_name: str = "agent-doorway"
    metrics_port: int = Field(default=9464, ge=0, le=65535)
    # Loopback by default (like `doorway serve`): the labels name tenants and teams.
    metrics_host: str = "127.0.0.1"

    # Console (phase 8): the key that signs session cookies. Unset: a random key per process, so
    # sessions end when the gateway restarts (set it when running more than one replica).
    console_secret: SecretStr | None = None

    @field_validator("console_secret")
    @classmethod
    def _strong_console_secret(cls, value: SecretStr | None) -> SecretStr | None:
        # It signs admin sessions: a short secret could be guessed and sessions forged.
        if value is not None and len(value.get_secret_value().encode()) < 32:
            raise ValueError("must be at least 32 bytes (e.g. `openssl rand -hex 32`)")
        return value

    # Add the Secure flag to the session cookie (set it when the console is served over HTTPS).
    console_secure_cookie: bool = False

    @field_validator(
        "anthropic_api_key",
        "openai_api_key",
        "openai_base_url",
        "policy_dir",
        "audit_signing_key_file",
        "audit_public_key_file",
        "checkpoint_dir",
        "otel_endpoint",
        "console_secret",
        mode="before",
    )
    @classmethod
    def _empty_means_unset(cls, value: object) -> object:
        # "ANTHROPIC_API_KEY=" in a .env file means "not set", not "a key that is empty".
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("egress_allowed_hosts", "egress_allowed_cidrs")
    @classmethod
    def _tenant_keys(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for tenant in value:
            if tenant != "*" and not TENANT_KEY.fullmatch(tenant):
                raise ValueError("keys must be tenant slugs or '*'")
        return value

    @field_validator("egress_allowed_cidrs")
    @classmethod
    def _narrow_cidrs(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for cidrs in value.values():
            for cidr in cidrs:
                network = ip_network(cidr, strict=False)  # ValueError -> a clear startup error
                widest = 24 if network.version == 4 else 64
                if network.prefixlen < widest:
                    raise ValueError(f"egress_allowed_cidrs entries must be /{widest} or narrower")
        return value

    @field_validator("database_url")
    @classmethod
    def _async_postgres_only(cls, value: str) -> str:
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("database_url must start with postgresql+asyncpg://")
        return value

    @field_validator("redis_url")
    @classmethod
    def _redis_scheme(cls, value: str) -> str:
        if not value.startswith(("redis://", "rediss://")):
            raise ValueError("redis_url must start with redis:// or rediss://")
        return value


@lru_cache
def get_settings() -> Settings:
    """The process-wide settings, read once."""
    return Settings()
