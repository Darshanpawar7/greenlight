# The agent's own image (only for `docker compose --profile agent up`).
FROM docker:28-cli AS dockercli

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /app
COPY pyproject.toml README.md ./
COPY greenlight ./greenlight
RUN pip install --no-cache-dir .
COPY sandbox ./sandbox
COPY examples ./examples
ENV GREENLIGHT_HOME=/app PYTHONUNBUFFERED=1
CMD ["greenlight", "watch"]
