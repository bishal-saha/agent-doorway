# syntax=docker/dockerfile:1
# Demo upstream MCP servers (Kestrel Outfitters orders and refunds) for the Agent Doorway stack.
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
# git is needed once, to fetch the pinned kestrel-outfitters commit.
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10002 --create-home --shell /usr/sbin/nologin kestrel
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev && chown -R kestrel:kestrel /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER kestrel
EXPOSE 8000
CMD ["python", "-m", "kestrel_mcp.app"]
