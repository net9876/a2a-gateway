# syntax=docker/dockerfile:1
# The gateway image (pattern from MCP Gateway docker/Dockerfile). The lab registry is baked
# in: a merged pull request is the approval (ADR 0002), applied at start-up.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

FROM python:3.12-slim
# Pick up Debian security fixes newer than the base image.
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home a2agw
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
COPY deploy/lab/registry /app/registry
# Commit time of the source: an older image never rolls the registry back (ADR 0008).
ARG REGISTRY_RELEASE=0
ENV A2AGW_REGISTRY_RELEASE=$REGISTRY_RELEASE
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 A2AGW_REGISTRY_DIR=/app/registry
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"
CMD ["a2agw", "serve", "--host", "0.0.0.0", "--port", "8080"]
