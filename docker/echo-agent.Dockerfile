# syntax=docker/dockerfile:1
# Fixture echo agent for the lab (not a product agent). Same image for the A2A 1.0 + 0.3
# agent and the 0.3-only one; the container command picks (--legacy) and sets --url.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.12-slim
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home echo
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY examples/echo_agent.py /app/echo_agent.py
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false
USER 10001
EXPOSE 8080
CMD ["python", "/app/echo_agent.py", "--host", "0.0.0.0", "--port", "8080"]
