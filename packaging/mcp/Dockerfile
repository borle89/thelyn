FROM python:3.12-slim AS build
WORKDIR /build
COPY pyproject.toml LICENSE ./
COPY src/ ./src/
RUN python -m pip wheel --wheel-dir /wheel '.[agent-link,web-push]'

FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client openssl \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheel/ /wheel/
RUN python -m pip install --no-index --find-links=/wheel /wheel/*.whl \
    && rm -rf /wheel \
    && groupadd --gid 10001 commander \
    && useradd --uid 10001 --gid 10001 --no-create-home --system commander \
    && install -d -o 10001 -g 10001 /var/lib/commander
COPY --chmod=0644 recovery/backup_delivery.py recovery/encrypted_recovery.py recovery/thelyn_recovery.py recovery/rootine_recovery.py recovery/turnback_events.py /usr/local/lib/turnback/
RUN chmod 0755 /usr/local/lib/turnback
USER 10001:10001
ENTRYPOINT ["homelab-commander-mcp"]
