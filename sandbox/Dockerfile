# The sandbox where Greenlight runs a repository's tests.
# Python 3.12 with pytest, plus Node 24 (it runs TypeScript tests directly).
# Containers from this image run with no network, no host folders,
# no capabilities, as an unprivileged user, and are deleted after each run.
FROM node:24-bookworm-slim AS node

FROM python:3.12-slim
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "pytest==8.4.2" \
 && useradd --uid 1000 --create-home sandbox \
 && mkdir /work && chown sandbox:sandbox /work
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NODE_NO_WARNINGS=1
USER 1000:1000
WORKDIR /work
