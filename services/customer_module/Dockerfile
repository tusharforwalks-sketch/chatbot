FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-bake the fastembed model at build time instead of downloading it lazily
# on first request (see src/hybrid_vectorstore.py) -- otherwise a fresh
# deploy or a wiped customer_module_model_cache volume needs live network
# access to Hugging Face Hub before this service can answer anything.
# FASTEMBED_CACHE_PATH must match docker-compose.yml's runtime value
# (/model_cache) -- Docker seeds a fresh named volume mounted there from
# whatever's already on disk in the image, so the baked-in model carries over.
ENV FASTEMBED_CACHE_PATH=/model_cache
RUN python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5')"

COPY . .

# Unprivileged runtime user (the model cache is only read at runtime).
RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /model_cache
USER appuser

# Keep the container alive by default so you can `docker compose exec` into it
# and run one-off commands (train, ask, eval). Override with `command:` in
# docker-compose.yml or `docker compose run` for a one-shot invocation.
CMD ["tail", "-f", "/dev/null"]
