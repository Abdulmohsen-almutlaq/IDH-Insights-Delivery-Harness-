# The executor. Serves the remote-sandbox protocol and spawns real sandbox
# containers; it never runs model-written code in this image.
#
# It mounts the host's Docker socket, which means this container can start
# containers on the host. Do not expose it to a network you do not control —
# put a token on it (AID_SANDBOX_TOKEN) and keep the port private.
FROM python:3.12-slim-bookworm

# The docker CLI only — not the daemon. It talks to the socket the compose file
# mounts in.
RUN apt-get update \
 && apt-get install -y --no-install-recommends docker.io curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Only what the server imports. `aid.sandbox` pulls in `aid.contracts` and
# `aid.notebook`, so the package goes in whole; nothing here needs polars,
# psycopg or an LLM client.
COPY pyproject.toml README.md ./
COPY aid ./aid
# The sandbox image's build context, so `POST /v1/build` has something to build.
# Without it that endpoint exists and immediately fails, which is worse than not
# offering it — so `_run_build` checks for this directory and names this file.
COPY docker/sandbox ./docker/sandbox
RUN pip install --no-cache-dir pydantic pyyaml \
 && rm -rf /root/.cache

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AID_EXECUTOR_HOST=0.0.0.0 \
    AID_EXECUTOR_PORT=8091

EXPOSE 8091

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8091/v1/health || exit 1

CMD ["python", "-m", "aid.sandbox.server"]
