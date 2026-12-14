FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    FASTEMBED_CACHE_PATH=/app/.model_cache

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Pre-bake the L2-cache embedding model so a fresh container never needs
# network access to a model hub at runtime.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5')"

COPY packages ./packages
COPY portals ./portals
COPY services/cache ./services/cache
COPY services/ticket ./services/ticket
COPY services/account ./services/account
COPY services/customer_module/__init__.py services/customer_module/tool.py ./services/customer_module/
COPY services/workflow/__init__.py services/workflow/tool.py ./services/workflow/
COPY services/kiotel_dashboard_step_guide/__init__.py services/kiotel_dashboard_step_guide/tool.py ./services/kiotel_dashboard_step_guide/

# Run as an unprivileged user; only logs/ (tickets) is writable.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/logs \
    && chown -R appuser:appuser /app/logs /app/.model_cache
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=4).status == 200 else 1)"

# Single worker on purpose: sessions and rate limits are in-process state.
# --proxy-headers trusts X-Forwarded-For ONLY from FORWARDED_ALLOW_IPS (the
# reverse proxy), so per-client rate limits see real client addresses.
CMD ["sh", "-c", "exec uvicorn portals.kiotel_chatbot.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --no-server-header"]
