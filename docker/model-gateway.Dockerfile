# syntax=docker/dockerfile:1
# The Model Gateway (src/modelgw, ADR 0018). Same source as the A2A Gateway, own image and own
# registry. The lab's model registry is baked in: a merged pull request is the approval (ADR 0019).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --group model-gateway --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --group model-gateway
# The service never downloads anything itself. tiktoken checks each file's hash.
RUN .venv/bin/modelgw tokenizers --to /app/tokenizers

FROM python:3.12-slim
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home modelgw
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/src /app/src
COPY --from=build /app/tokenizers /app/tokenizers
COPY deploy/lab/model-registry /app/model-registry
# Commit time of the source: an older image never rolls the registry back (ADR 0008).
ARG REGISTRY_RELEASE=0
ENV MODELGW_REGISTRY_RELEASE=$REGISTRY_RELEASE
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 MODELGW_REGISTRY_DIR=/app/model-registry MODELGW_TOKENIZER_DIR=/app/tokenizers
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"
CMD ["modelgw", "serve", "--host", "0.0.0.0", "--port", "8080"]
