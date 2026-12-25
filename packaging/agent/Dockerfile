FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 systemd \
    && rm -rf /var/lib/apt/lists/*
RUN install -d -m 0755 /app
COPY --chmod=0644 src/homelab_commander/host_agent.py /app/host_agent.py
ENTRYPOINT ["python3", "-I", "-B", "/app/host_agent.py"]
