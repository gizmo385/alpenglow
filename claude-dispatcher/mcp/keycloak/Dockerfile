# Keycloak's admin API as an MCP server (https://github.com/shigechika/keycloak-mcp),
# behind the stdio bridge, for the brokers to relay (../../compose.yaml,
# keycloak-mcp; app/dispatcher/brokers/upstream.py). Built with ../ as its
# context, for the bridge. It holds the Keycloak
# service account's secret; nothing else in the dispatcher does.
FROM python:3.13-slim

ARG KEYCLOAK_MCP_VERSION=1.6.1
RUN pip install --no-cache-dir "keycloak-mcp==${KEYCLOAK_MCP_VERSION}" \
    && useradd --system --uid 7320 --no-create-home keycloak-mcp

COPY stdio_bridge.py /bridge/stdio_bridge.py
USER keycloak-mcp
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
CMD ["python", "/bridge/stdio_bridge.py", "--port", "8000", "--", "keycloak-mcp"]
