# Servidor MCP do ITBI São Paulo, com a edição dos dados embutida na imagem.
# Antes do build, parquet/ precisa conter uma edição completa: scripts/download_explorer.py localmente,
# ou a cópia de site/parquet feita pelo workflow de atualização.
FROM --platform=linux/amd64 python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-mcp.txt .
RUN pip install --no-cache-dir -r requirements-mcp.txt && useradd --system --uid 10001 itbi

COPY scripts/itbi_mcp.py scripts/
COPY geo/quadras_geo.parquet geo/
COPY parquet/ parquet/

USER itbi
EXPOSE 8080
# Tuned for a basic instance (1/4 vCPU, 1 GiB): ~120 MB idle, ~515 MB peak with two heavy queries.
CMD ["python", "scripts/itbi_mcp.py", "--transport", "http", "--host", "0.0.0.0", "--port", "8080", \
     "--consultas-simultaneas", "2", "--threads-consulta", "1", "--memoria-consulta", "300MB"]
