# Servidor MCP do ITBI São Paulo, com a edição dos dados embutida na imagem.
# Antes do build, parquet/ precisa conter uma edição completa: scripts/download_explorer.py localmente,
# ou a cópia de site/parquet feita pelo workflow de atualização.
# Docker Hub's official image through AWS's public mirror: Docker Hub refuses GitHub runners at times
# (429 / 401 on anonymous pulls).
FROM --platform=linux/amd64 public.ecr.aws/docker/library/python:3.13-slim

# glibc gives each worker thread its own malloc arena, and they are never returned: 24 heavy calls
# reached 1.3 GB without this cap and ~760 MB with it, which fits the 1 GiB instance.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
WORKDIR /app
COPY requirements-mcp.txt .
RUN pip install --no-cache-dir -r requirements-mcp.txt && useradd --system --uid 10001 itbi

COPY scripts/itbi_mcp.py scripts/
COPY ref/modelo_avaliacao.json ref/
COPY ref/avaliacao/*.sql ref/avaliacao/
COPY geo/quadras_geo.parquet geo/
COPY parquet/ parquet/
# The query database (geo join + street tables) is built once here, so the container starts at once.
RUN python scripts/itbi_mcp.py --preparar

USER itbi
EXPOSE 8080
# Tuned for a basic instance (1/4 vCPU, 1 GiB).
CMD ["python", "scripts/itbi_mcp.py", "--transport", "http", "--host", "0.0.0.0", "--port", "8080", \
     "--consultas-simultaneas", "2", "--threads", "1", "--memoria", "600MB"]
