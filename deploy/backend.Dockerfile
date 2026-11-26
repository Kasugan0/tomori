FROM ghcr.io/astral-sh/uv:0.8.14 AS uv_bin
FROM python:3.12-slim
COPY --from=uv_bin /uv /uvx /usr/local/bin/
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/backend/ src/backend/
RUN uv sync --locked --no-dev --extra vision
COPY alembic.ini ./
COPY migrations/ migrations/
