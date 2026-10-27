"""Settings validation.

Mistyped configuration should fail at startup with a clear message, not at the first
request with a confusing one.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from nettrace.config import Settings, get_settings


def test_defaults_target_a_local_database() -> None:
    settings = Settings(_env_file=None)
    assert "asyncpg" in str(settings.database_url)
    assert "psycopg2" in str(settings.alembic_database_url)
    assert settings.llm_provider == "fake", "tests must never default to a real provider"


def test_log_level_is_normalised_to_upper_case() -> None:
    assert Settings(_env_file=None, log_level="debug").log_level == "DEBUG"


def test_an_invalid_log_level_is_rejected() -> None:
    with pytest.raises(ValidationError, match="log_level must be one of"):
        Settings(_env_file=None, log_level="chatty")


def test_a_malformed_database_url_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="not-a-url")


def test_settings_are_cached_per_process() -> None:
    get_settings.cache_clear()
    assert get_settings() is get_settings()
    get_settings.cache_clear()


def test_unknown_environment_variables_are_ignored() -> None:
    """Compose and CI inject variables NetTrace does not read; those must not break startup."""
    settings = Settings(_env_file=None, SOME_UNRELATED_VARIABLE="x")
    assert settings.api_port == 8000
