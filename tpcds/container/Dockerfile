# syntax=docker/dockerfile:1.6
# OCI-compliant image for the TPC-DS benchmark runner.
# Builds with docker, podman, buildah, or buildkit.

ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim AS base

ARG IMAGE_VERSION=1.0.0
ARG IMAGE_REVISION=local
ARG IMAGE_CREATED
LABEL org.opencontainers.image.title="cluster-tests-tpcds" \
      org.opencontainers.image.description="Consumes a launcher handoff JSON, ships a TPC-DS probe to the EC2 runner via SSM, generates data, runs a configurable subset of queries against Hive/Impala on the Cloudera cluster, writes Nagios/CSV/JSON/HTML reports, and tears the runner down." \
      org.opencontainers.image.version="${IMAGE_VERSION}" \
      org.opencontainers.image.revision="${IMAGE_REVISION}" \
      org.opencontainers.image.created="${IMAGE_CREATED}" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://example.invalid/cluster-tests-tpcds" \
      org.opencontainers.image.vendor="smoke-runner" \
      org.opencontainers.image.base.name="docker.io/library/python:${PYTHON_VERSION}-slim"

FROM base AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates dumb-init \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY tpcds_runner.py entrypoint.sh ./
RUN chmod 0755 entrypoint.sh tpcds_runner.py

ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd -g "${APP_GID}" tpcds \
    && useradd -u "${APP_UID}" -g "${APP_GID}" -m -s /usr/sbin/nologin tpcds \
    && mkdir -p /output \
    && chown -R tpcds:tpcds /app /output

USER tpcds:tpcds
ENV OUTPUT_DIR=/output \
    HOME=/home/tpcds \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

VOLUME ["/output"]

ENTRYPOINT ["/usr/bin/dumb-init", "--", "/app/entrypoint.sh"]
CMD []
