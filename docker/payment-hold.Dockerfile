# syntax=docker/dockerfile:1
# The payment-hold analyst (agents/payment_hold), the first real agent (ADR 0007).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --group payment-hold --no-install-project

FROM python:3.12-slim
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home agent
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY agents/agent_context /app/agent_context
COPY agents/agent_models /app/agent_models
COPY agents/payment_hold /app/payment_hold
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 OTEL_INSTRUMENTATION_A2A_SDK_ENABLED=false
USER 10001
EXPOSE 8080
CMD ["python", "-m", "payment_hold.server", "--host", "0.0.0.0", "--port", "8080"]
