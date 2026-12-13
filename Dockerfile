FROM node:22-bookworm-slim AS node

FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates build-essential bubblewrap \
    && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && for package in @openai/codex@0.177.3 @anthropic-ai/claude-code@2.1.328 @opencode/cli@2.3.2; do \
        npm install --global --no-audit --no-fund "$package" \
            || printf 'Optional CLI unavailable: %s\n' "$package" >&2; \
    done \
    && npm cache clean --force \
    && git --version && curl --version && bwrap --version \
    && node --version && npm --version \
    && for cli in codex claude opencode qwen gh rg docker; do \
        if command -v "$cli" >/dev/null && "$cli" --version; then continue; fi; \
        printf 'Optional CLI unavailable: %s\n' "$cli" >&2; \
    done

WORKDIR /app
COPY requirements.txt ./
RUN python --version && python -m pip --version \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -m pip list --format=freeze \
    && printf 'PyInstaller: excluded from runtime image\n'

COPY backend ./backend
COPY relay_server ./relay_server
COPY worker ./worker
COPY desktop/ui ./desktop/ui
RUN useradd --create-home --uid 10001 loomis \
    && install -d -o loomis -g loomis /app/data /app/workspaces

ENV LOOMIS_DATA_DIR=/app/data \
    DATABASE_URL=sqlite+aiosqlite:////app/data/loomis.db \
    API_HOST=0.0.0.0 \
    LOOMIS_HOST=0.0.0.0 \
    LOOMIS_PORT=8000
USER loomis
EXPOSE 8000 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD curl --fail --silent --show-error --max-time 4 http://127.0.0.1:8000/health || exit 1
CMD ["python", "-m", "backend.main"]
