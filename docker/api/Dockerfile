# The API the web UI talks to.
#
# Runs uvicorn. Without this service the SPA loads and every /api call 502s,
# which looks exactly like "the UI is broken" and is not — it was the one piece
# of the stack that had to be started by hand.
#
# It does NOT need the Docker socket: runs are dispatched to the `sandbox`
# executor over HTTP (AID_SANDBOX_URL), which is what that service is for.
FROM python:3.12-slim-bookworm

# psycopg[binary] ships its own libpq, so there is no build toolchain here.
WORKDIR /app

COPY pyproject.toml README.md ./
COPY aid ./aid

# `[openai]` is not optional in practice: three of the four providers — openai,
# deepseek, and any local OpenAI-compatible server — go through that SDK.
# Without it the container starts, serves every page, and fails only at the
# first model call, which is the most expensive place to find out.
RUN pip install --no-cache-dir ".[openai]" "fastapi>=0.115" "uvicorn[standard]>=0.30" \
 && find /usr/local -name '__pycache__' -type d -prune -exec rm -rf {} + \
 && rm -rf /root/.cache

# Non-root. It reads and writes the run directory and nothing else.
RUN groupadd --gid 10002 aid \
 && useradd --uid 10002 --gid 10002 --no-create-home --shell /usr/sbin/nologin aid \
 && mkdir -p /data && chown -R aid:aid /data /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AID_WORKSPACE_ROOT=/data

USER aid
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

CMD ["uvicorn", "aid.api:app", "--host", "0.0.0.0", "--port", "8000"]
