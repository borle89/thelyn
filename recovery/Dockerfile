FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssl && rm -rf /var/lib/apt/lists/*
COPY --chmod=0644 rootine_recovery.py /usr/local/lib/rootine_recovery.py
COPY --chmod=0644 encrypted_recovery.py /usr/local/lib/encrypted_recovery.py
COPY --chmod=0644 recovery_web.py /usr/local/lib/recovery_web.py
COPY --chmod=0644 backup_delivery.py /usr/local/lib/backup_delivery.py
COPY --chmod=0644 turnback_events.py /usr/local/lib/turnback_events.py
ENTRYPOINT ["python3", "/usr/local/lib/rootine_recovery.py"]
