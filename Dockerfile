# Ignite Autopilot headless engine for Azure Container Apps and Google Cloud Run.
# Linux image WITHOUT the desktop window (pywebview/pythonnet) or Windows-only connectors:
# the cloud registry (app/config/mcp_servers.cloud.json) runs Gmail, memory (Neon) and documents (Ignite API).
# It is the heavy half of remote mode: the payment-flow intake runs here 24/7 (ClamAV scans attachments) and
# desktops call it through the MCP gateway at /mcp/documents (engine token).
FROM python:3.11-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build
COPY requirements-server.txt .
RUN python -m pip install --upgrade "pip>=26.2" "setuptools>=84.1" && python -m pip install --prefix=/install -r requirements-server.txt "pyodbc>=5.1"

RUN python -m venv /opt/dbt && /opt/dbt/bin/python -m pip install --upgrade "pip>=26.2" "setuptools>=84.1" \
    && /opt/dbt/bin/pip install "dbt-core>=1.12,<1.13" "dbt-postgres>=1.11,<1.12" "dbt-sqlserver>=1.12,<1.13" "pyodbc>=5.1" "sqlparse>=0.6,<0.7"

FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AUTOPILOT_HOST=0.0.0.0 \
    AUTOPILOT_PORT=8765 \
    AUTOPILOT_DATA_DIR=/data \
    AUTOPILOT_MCP_REGISTRY=mcp_servers.cloud.json \
    AUTOPILOT_DISABLE_VAULT=1 \
    AUTOPILOT_WORKSPACE_ROOTS=/data/workspace \
    AUTOPILOT_WATCH_FOLDERS=/data/workspace/inbox \
    AUTOPILOT_IGNITE_WATCH_ENABLED=false \
    AUTOPILOT_NOTIFY_WATCHERS=false \
    AUTOPILOT_RUNTIME_MODE=local \
    AUTOPILOT_EXPOSE_MCP_SERVERS=documents;agent

# ClamAV replaces Microsoft Defender for the payment-flow attachments; signatures are refreshed on every image build.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates clamav \
    && python -c "from urllib.request import urlretrieve; urlretrieve('https://packages.microsoft.com/config/debian/12/packages-microsoft-prod.deb', '/tmp/packages-microsoft-prod.deb')" \
    && dpkg -i /tmp/packages-microsoft-prod.deb \
    && rm /tmp/packages-microsoft-prod.deb \
    && apt-get update && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 libgssapi-krb5-2 \
    && freshclam --stdout \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash autopilot

COPY --from=builder /install /usr/local
COPY --from=builder /opt/dbt /opt/dbt
RUN python -m pip install --upgrade "pip>=26.2" "setuptools>=84.1"
RUN ln -s /opt/dbt/bin/dbt /usr/local/bin/dbt
WORKDIR /app
COPY app/ /app

RUN mkdir -p /data/workspace/inbox && chown -R autopilot:autopilot /app /data

USER autopilot
# Check the isolated dbt interpreter and the runtime driver, independently of the engine.
RUN python -m pip check && /opt/dbt/bin/python -m pip check \
    && python -c "import mcp, httpx2, openai, azure.ai.projects, azure.storage.blob, psycopg, pyodbc, PIL, openpyxl, pypdf" \
    && /opt/dbt/bin/python -c "import pyodbc, sys, dbt.adapters.sqlserver, dbt.adapters.postgres; sys.exit(0 if 'ODBC Driver 18 for SQL Server' in pyodbc.drivers() else 'Missing SQL Server ODBC driver')"
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', os.environ.get('AUTOPILOT_PORT', '8765')) + '/health')" || exit 1

# Cloud Run injects PORT; Container Apps uses AUTOPILOT_PORT (8765).
CMD ["sh", "-c", "AUTOPILOT_PORT=${PORT:-${AUTOPILOT_PORT}} exec python -m server.main"]
