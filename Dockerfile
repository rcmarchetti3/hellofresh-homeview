FROM python:3.12-slim

# tzdata gives zoneinfo the IANA database for America/New_York
RUN pip install --no-cache-dir tzdata==2025.2

WORKDIR /app
COPY app.py ./
COPY static ./static

ENV PORT=8086
EXPOSE 8086

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8086/healthz',timeout=4).read()==b'ok' else 1)"

CMD ["python", "app.py"]
