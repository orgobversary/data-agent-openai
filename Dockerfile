FROM node:24-bookworm-slim AS frontend
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --ignore-scripts
COPY web/index.html web/tsconfig.json ./
COPY web/src ./src
RUN npm run build

FROM python:3.13-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /usr/local/bin/uv
RUN useradd --system --create-home --uid 10001 analyst \
    && install -d -o analyst -g analyst /app/state
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY src ./src
RUN uv sync --locked --no-dev --extra web
COPY --from=frontend /app/web/dist ./web/dist
ENV DATA_AGENT_PROFILE=hosted DATA_AGENT_MODE=live DATA_AGENT_STATE_DIR=/app/state PATH="/app/.venv/bin:${PATH}"
USER analyst
EXPOSE 8000
CMD ["uvicorn", "data_agent.web:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
