# Dockerfile

FROM python:3.14-alpine

# Python runtime tweaks
ENV PYTHONDONTWRITEBYTECODE=1 \
  PYTHONUNBUFFERED=1 \
  PATH="/app/.venv/bin:${PATH}" \
  PYTHONPATH="/app" \
  UV_NO_DEV=1

WORKDIR /app

# Install uv once, no pip cache left behind
RUN pip install --no-cache-dir uv

# Copy project metadata first to leverage layer caching
COPY pyproject.toml uv.lock* ./

# Install only prod deps into a local .venv
RUN uv sync --no-dev --group prod && \
  rm -rf /root/.cache

# Copy the rest of your app
COPY . .


# Non root user
RUN addgroup -S app && adduser -S -G app app && \
  mkdir -p /app/themes /app/staticfiles && \
  chown -R app:app /app
USER app

EXPOSE 8000

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
# uvicorn serves config.asgi:application: Django plus the MCP server at /mcp
# (mcp_server/), the same setup as vJournal and vPages. Django's sync views
# run on per-request threads, so an outbound call that triggers an inbound
# callback to this same app (e.g. Strava's webhook verification handshake:
# POST /push_subscriptions waits while Strava GETs /strava/webhook/ back)
# still gets answered. One worker process by default: this host is
# memory-constrained and shares 2 vCPUs with several other services.
CMD ["sh", "-c", "uvicorn config.asgi:application --host 0.0.0.0 --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-1} --proxy-headers --forwarded-allow-ips '*'"]
