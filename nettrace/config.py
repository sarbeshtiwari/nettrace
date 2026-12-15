"""Application settings, loaded from the environment.

One settings object rather than scattered ``os.environ`` reads, so that every configurable
value is discoverable in one place and mistyped variables fail at startup instead of at the
first request.

Defaults target local development against a containerised database. Compose overrides the
host, which is the only value that differs between running on the host and running in a
container.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- database ---------------------------------------------------------------
    #: Async driver, used by the application.
    database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://nettrace:nettrace@localhost:5432/nettrace"),
    )
    #: Sync driver, used by Alembic. Alembic's migration runner is synchronous, so it needs
    #: its own URL rather than reusing the asyncpg one.
    alembic_database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+psycopg://nettrace:nettrace@localhost:5432/nettrace"),
    )

    # --- api --------------------------------------------------------------------
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    log_level: str = "INFO"

    # --- simulator ----------------------------------------------------------------
    incident_data_root: Path = Path("nettrace/simulator/data/incidents")

    # --- llm (used from milestone 3) -------------------------------------------------
    #: ``fake`` selects the deterministic provider used by every automated test.
    llm_provider: str = "fake"
    anthropic_api_key: str = ""

    # --- observability ---------------------------------------------------------------
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "nettrace"
    #: JSON logs by default, because that is what a log shipper can query. Set false at a
    #: terminal: a developer who cannot read their own logs writes fewer of them.
    log_json: bool = True
    #: Port the worker exposes its own metrics on. The worker does most of the work, so most
    #: of the interesting metrics are in its process and nowhere else - a single scrape of
    #: the API would leave every agent panel on the dashboard permanently empty.
    worker_metrics_port: int = 9100

    @field_validator("log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        level = value.upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        if level not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}, got {value!r}")
        return level


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read from the environment once.

    Cached because settings are immutable for the life of a process; tests that need
    different values clear the cache explicitly rather than mutating a global.
    """
    return Settings()
