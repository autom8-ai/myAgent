# Builder: resolves the locked dependencies into /app/.venv. uv does not reach the runtime image.
FROM python:3.13.13-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Runtime: same base image, so the venv's interpreter path matches. The deployment runs a read-only root;
# /tmp is the only writable location (compose tmpfs). HOME=/tmp covers libraries that cache under $HOME.
FROM python:3.13.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp PATH="/app/.venv/bin:$PATH"
RUN groupadd --gid 10001 agent && useradd --uid 10001 --gid agent --no-create-home agent
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY app ./app
COPY skills ./skills
COPY prompts ./prompts
COPY integrations.yaml ./integrations.yaml
USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
