# One image for everything: the agent jobs (`run <agent>`) and the approvals
# page (`web`). Build for linux/amd64 (Cloud Run); the Agent SDK bundles a
# Claude Code binary that must match the container's architecture.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ISOLATE_CLAUDE_CONFIG=1

RUN useradd --create-home --uid 10001 agent
WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY config ./config
RUN pip install . \
    && mkdir -p /app/data && chown -R agent:agent /app/data

USER agent
ENTRYPOINT ["store-agents"]
CMD ["web"]
