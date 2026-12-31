# plan-bridge: serves plan_visualizer_v4.html with a Query Store plan pre-loaded.
# pymssql publishes manylinux wheels for CPython 3.12 (it bundles FreeTDS), so no
# compiler or ODBC driver is needed in the image.
FROM python:3.12.16-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAN_BRIDGE_LISTEN_PORT=8080 \
    PLAN_BRIDGE_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py targets_config.py alerts_config.py ./
COPY static/ ./static/

# /data holds failovers.json (Always On failover events and acknowledgements) and alerts.json
# (Grafana alert notification history). It is the
# mount point of the plan_bridge_data named volume; Docker copies this ownership into a
# new, empty volume, so the non-root user can write to it.
RUN useradd --system --no-create-home --uid 10001 planbridge \
    && mkdir -p /data \
    && chown planbridge:planbridge /data
USER planbridge

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status == 200 else 1)"]

CMD ["python", "app.py"]
