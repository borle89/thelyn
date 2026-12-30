FROM docker:29.9.2-cli AS docker_cli
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
RUN docker compose version \
    && apt-get update \
    && apt-get install -y --no-install-recommends openssl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/homelab-commander
RUN install -d -o 10001 -g 10001 /var/lib/commander
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir '.[agent-link,web-push]' && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin commander
COPY --chmod=0644 recovery/backup_delivery.py recovery/encrypted_recovery.py recovery/thelyn_recovery.py recovery/rootine_recovery.py /usr/local/lib/turnback/
RUN chmod 0755 /usr/local/lib/turnback
USER 10001:10001
ENTRYPOINT ["homelab-commander-mcp"]
