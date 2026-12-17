FROM python:3.13-slim@sha256:70729b46c69b4f1e97c4822c1af3df53a1476cf5ddc6c087c0c10bc3a5678c2f
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONHASHSEED=random MULTIDICT_NO_EXTENSIONS=1 OMP_NUM_THREADS=2
# LightGBM's native library requires the OpenMP runtime shared library at runtime.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app
COPY requirements.lock ./
COPY scripts/ccxt_optional_json_policy.py ./scripts/ccxt_optional_json_policy.py
RUN python -m pip install --no-cache-dir --no-deps --no-binary=multidict --require-hashes -r requirements.lock \
    && python scripts/ccxt_optional_json_policy.py --patch-installed-metadata \
    && python -m pip check
# Fail the image build if the native LightGBM runtime cannot be loaded.
RUN python -c "from lightgbm import LGBMClassifier; print('LightGBM native runtime import OK')"
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
RUN find /app -type d -name __pycache__ -prune -exec rm -rf {} + && rm -rf /root/.cache && mkdir -p /app/data /app/models /app/model-staging && chown -R appuser:appuser /app
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
CMD ["sh","-c","exec uvicorn ${ATLAS_ASGI_APP:-app.main:app} --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1} --no-server-header"]
