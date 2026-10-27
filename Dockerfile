# syntax=docker/dockerfile:1

# Single image for both the API and the worker. They share all their dependencies and
# differ only in entrypoint, so two images would mean two things to keep in sync.
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# psycopg2 needs libpq at build time; curl is used by the compose health check.
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential libpq-dev curl \
    && rm -rf /var/lib/apt/lists/*

# Dependency metadata is copied first so that editing source code does not invalidate the
# dependency layer on every rebuild. README.md is required because pyproject references it.
COPY pyproject.toml README.md ./
RUN python -m pip install --upgrade pip \
    && python -m pip install "psycopg2-binary~=2.9.10" \
    && python -m pip install -e . 2>/dev/null || true

COPY nettrace ./nettrace
COPY alembic.ini ./

# Reinstalled now that the package source is present, so console scripts resolve.
RUN python -m pip install -e .

# Runs as a non-root user: a container that only reads incident files and talks to
# Postgres has no need for root.
RUN useradd --create-home --uid 1000 nettrace \
    && chown -R nettrace:nettrace /app
USER nettrace

EXPOSE 8000

CMD ["uvicorn", "nettrace.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
