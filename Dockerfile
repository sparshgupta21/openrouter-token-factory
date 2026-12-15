FROM python:3.11-slim AS builder

WORKDIR /build

COPY requirements.txt ./
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

COPY pyproject.toml VERSION README.md LICENSE ./
COPY config ./config
COPY ortf ./ortf

RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    ORTF_HOME=/data/.ortf \
    ORTF_USE_FILE_VAULT=1

WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --no-index --find-links=/wheels /wheels/*.whl && rm -rf /wheels

COPY config /app/config

RUN mkdir -p /data/.ortf && useradd -m -u 10001 ortf && chown -R ortf:ortf /data /app
USER ortf

EXPOSE 8787
VOLUME ["/data/.ortf"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health')" || exit 1

CMD ["ortf", "serve", "--host", "0.0.0.0", "--port", "8787"]
