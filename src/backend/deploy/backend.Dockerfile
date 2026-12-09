FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv_bin

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder
COPY --from=uv_bin /uv /uvx /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=0
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --extra vision-runtime
COPY pyproject.toml uv.lock alembic.ini ./
COPY tomori/ tomori/
COPY migrations/ migrations/
# Rebuild the local wheel when Docker reruns this step after a source change.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --extra vision-runtime --reinstall-package tomori

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime
RUN groupadd --system --gid 10001 tomori \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --no-create-home --shell /usr/sbin/nologin tomori \
    && mkdir -p /app/uploads /app/vision/weights \
    && chown -R 10001:10001 /app
WORKDIR /app
COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --chmod=0644 --from=builder --chown=10001:10001 /app/alembic.ini /app/alembic.ini
COPY --from=builder --chown=10001:10001 /app/migrations /app/migrations
COPY --from=seed --chmod=0644 seed.sql /app/database/seed.sql
RUN chmod 0755 /app/database
COPY --chown=0:0 assets/demo/ /app/assets/demo/
RUN chown -R 0:0 /app/assets \
    && find /app/assets -type d -exec chmod 0755 {} + \
    && find /app/assets -type f -exec chmod 0644 {} +
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp
USER 10001:10001
EXPOSE 18141
CMD ["uvicorn", "tomori.main:app", "--host", "0.0.0.0", "--port", "18141", "--proxy-headers"]
