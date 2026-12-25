ARG RECOVERY_BASE
FROM ${RECOVERY_BASE}
COPY --chmod=0644 fixture.py /usr/local/lib/recovery_drill_fixture.py
ENTRYPOINT ["python3", "/usr/local/lib/recovery_drill_fixture.py"]
