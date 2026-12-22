FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web ./
RUN npm run build

FROM python:3.13-slim
WORKDIR /app
RUN useradd --create-home tomato && mkdir -p .runtime/data .runtime/logs && chown -R tomato .runtime
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY scripts/encoder.py scripts/
RUN TOMATO_ENCODER_DIR=/opt/encoder python scripts/encoder.py
COPY . .
COPY --from=web /web/dist web/dist
ENV TOMATO_ENCODER_DIR=/opt/encoder PYTHONUNBUFFERED=1
USER tomato
EXPOSE 8731
HEALTHCHECK --interval=15s --start-period=40s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8731/healthz', timeout=3)"
CMD ["python", "scripts/up.py", "--no-models", "--host", "0.0.0.0"]
