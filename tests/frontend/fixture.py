"""Build a temporary static site with deterministic transactions, without touching production data."""
import json
import shutil
import sys
from pathlib import Path

import duckdb

root = Path(sys.argv[1])
root.mkdir(exist_ok=False)
shutil.copy("index.html", root)
shutil.copytree("assets", root / "assets")
shutil.copytree("ref", root / "ref")
(root / "geo").mkdir()
data = root / "parquet"
data.mkdir()
db = duckdb.connect()
db.execute("""
    CREATE TABLE blocks AS SELECT sq,lat::DOUBLE lat,lon::DOUBLE lon,distrito,subpref FROM (VALUES
        ('009063', -23.56, -46.65, 'CENTRO', 'SE'),
        ('009064', -23.564, -46.65, 'CENTRO', 'SE'),
        ('009065', -23.58, -46.65, 'SUL', 'SUL')
    ) t(sq,lat,lon,distrito,subpref)
""")
db.execute("COPY blocks TO ? (FORMAT PARQUET)", [str(root / "geo/quadras_geo.parquet")])
years = []
for year in (2026, 2025):
    file = data / f"itbi_{year}.parquet"
    db.execute(f"""
      COPY (SELECT sq || lpad(i::VARCHAR,5,'0') AS sql,
        'AV PAULISTA' AS logradouro, IF(sq='009063',671,700) AS numero,
        'AP '||i AS complemento, distrito AS bairro, '01310100' AS cep,
        'Compra e venda' AS natureza, IF(sq='009063',500000,600000) AS valor_transacao,
        DATE '{year}-01-10' AS data_transacao, 100 AS proporcao, 100 AS proporcao_pct,
        NULL::VARCHAR AS tipo_financiamento, {year} AS ano_pag, 1 AS mes_pag,
        '{year}-01' AS ano_mes_pag, 'apt_condominio' AS segmento, 100 AS area_m2,
        valor_transacao / 100 AS preco_m2, true AS mercado_ok
      FROM blocks CROSS JOIN range(60) seq(i)) TO ? (FORMAT PARQUET)
    """, [str(file)])
    years.append(dict(year=year, file=file.name, bytes=file.stat().st_size, rows=180, default=year==2026))
(data / "manifest.json").write_text(json.dumps(dict(
    years=years, max_data_transacao="2026-01-10", max_ano_mes_pag="2026-01"
)))
