# deploy-impact service image. Small: python slim + uv-installed deps, non-root.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY playbooks ./playbooks
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && apt-get clean \
 && useradd -u 10001 -m app
WORKDIR /app
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 DEPLOY_IMPACT_CONFIG=/app/config/tasks.yaml
USER 10001
ENTRYPOINT ["deploy-impact"]
CMD ["serve", "all"]
