ARG COMMANDER_BASE_IMAGE
FROM ${COMMANDER_BASE_IMAGE}
USER 0:0
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/commander-http-requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/commander-http-requirements.txt \
    && rm -f /tmp/commander-http-requirements.txt
COPY start.py /usr/local/lib/commander-http.py
RUN chmod 0644 /usr/local/lib/commander-http.py
USER 10001:10001
RUN command -v ssh && command -v ssh-keyscan && command -v ssh-keygen
ENTRYPOINT ["python", "/usr/local/lib/commander-http.py"]
