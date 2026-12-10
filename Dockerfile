ARG PYTHON_IMAGE=python:3.13.5-slim-bookworm
FROM ${PYTHON_IMAGE}

ARG BOOK_BUILD_COMMIT=unknown

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    BOOK_BUILD_COMMIT=${BOOK_BUILD_COMMIT} \
    TZ=UTC

LABEL org.opencontainers.image.revision=${BOOK_BUILD_COMMIT}

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock.txt ./requirements.lock.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check \
    -r requirements.lock.txt

RUN groupadd --gid 10001 book \
    && useradd --uid 10001 --gid 10001 --no-create-home \
       --home-dir /app --shell /usr/sbin/nologin book
COPY --chown=10001:10001 book /app/book
COPY --chown=10001:10001 universe /app/universe
COPY --chown=10001:10001 config.yaml /app/config.yaml
RUN mkdir -p /app/runtime/outbox /app/analyst \
    && chown -R 10001:10001 /app/runtime /app/analyst

USER 10001:10001
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "book", "serve"]
