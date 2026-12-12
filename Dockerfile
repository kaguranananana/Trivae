FROM node:22-slim AS ui
WORKDIR /ui
COPY web/package.json web/pnpm-lock.yaml ./
RUN npm install -g pnpm@10.32.1 && pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

FROM python:3.12-slim
WORKDIR /app
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" TRIVAE_MODELS_CONFIG=/app/data/models.yaml HOME=/app/data
COPY pyproject.toml uv.lock ./
ARG SEMANTIC=false
RUN pip install --no-cache-dir uv==0.11.16 && \
    case "$SEMANTIC" in true) set -- --extra semantic ;; false) set -- ;; *) exit 2 ;; esac && \
    uv sync --frozen --no-dev --no-install-project --no-cache "$@" && \
    mkdir data && chown 10001:10001 data
COPY --chown=10001:10001 config/models.yaml config/models.yaml
COPY --chown=10001:10001 src/ src/
COPY --chown=10001:10001 deploy/container.py ./
COPY --from=ui /ui/dist web/dist
USER 10001:10001
EXPOSE 8710
CMD ["python", "container.py"]
