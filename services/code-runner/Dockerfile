FROM python:3.13.13-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.9.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project && rm /usr/local/bin/uv && \
    groupadd --gid 10002 runner && useradd --uid 10002 --gid runner --no-create-home runner && \
    MPLCONFIGDIR=/opt/mpl MPLBACKEND=Agg python -c "import matplotlib.pyplot" && chmod -R a+rX,go-w /opt/mpl
COPY runner /runner
USER 10002:10002
EXPOSE 8080
# Exec form: the server is PID 1, so it adopts and kills anything a run leaves behind.
CMD ["python", "-I", "/runner/server.py"]
