# plan-bridge: serves plan_visualizer_v4.html with a Query Store plan pre-loaded.
# pymssql publishes manylinux wheels for CPython 3.12 (it bundles FreeTDS), so no
# compiler or ODBC driver is needed in the image.
FROM python:3.12.16-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAN_BRIDGE_PORT=8080

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY static/ ./static/

RUN useradd --system --no-create-home --uid 10001 planbridge
USER planbridge

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status == 200 else 1)"]

CMD ["python", "app.py"]
