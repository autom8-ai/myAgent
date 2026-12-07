FROM python:3.13.13-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.13.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN groupadd --gid 10001 bridge && useradd --uid 10001 --gid bridge --no-create-home bridge && \
    mkdir /data && chown 10001:10001 /data
COPY --from=builder /app/.venv ./.venv
COPY bridges ./bridges
USER 10001:10001
# Pick the platform at run time: `docker run <image> telegram` or `slack`.
ENTRYPOINT ["python", "-m", "bridges"]
