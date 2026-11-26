FROM python:3.12-alpine
WORKDIR /app
COPY app.py /app/app.py
COPY static /app/static
USER nobody
ENV PYTHONUNBUFFERED=1 OPSDASH_CONFIG=/app/config.json
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD wget -qO- http://127.0.0.1:21095/healthz || exit 1
CMD ["python", "/app/app.py"]
