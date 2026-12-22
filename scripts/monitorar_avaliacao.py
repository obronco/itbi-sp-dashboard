"""Verificação agregada de novas previsões contra o modelo congelado, sem recalibração."""
import argparse
import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]


def monitorar(pasta, modelo):
    config = json.loads(modelo.read_text())
    with duckdb.connect() as db:
        db.execute("CREATE TABLE previsoes AS FROM read_parquet(?)", [str(pasta/'previsoes.parquet')])
        db.execute("CREATE TABLE limites(modalidade VARCHAR, grupo VARCHAR, lo DOUBLE, q1 DOUBLE, q3 DOUBLE, hi DOUBLE)")
        for modo, grupos in config['grupos'].items():
            for grupo, v in grupos.items():
                db.execute("INSERT INTO limites VALUES (?,?,?,?,?,?)", [modo,grupo,*v['quantis']])
        db.execute("""
          COPY (
            WITH base AS (
              SELECT strftime(corte,'%Y-%m') mes, modalidade, preco_total/(estimativa*area) r,
                CASE WHEN n=0 THEN '0' WHEN n<=2 THEN n::VARCHAR WHEN n<=4 THEN '3-4'
                WHEN n<=9 THEN '5-9' WHEN n<=19 THEN '10-19' ELSE '20+' END || '/' || nivel grupo
              FROM previsoes
            )
            SELECT mes, modalidade, count(*) alvos, count(r) estimados, median(abs(1/r-1)) erro_mediano,
              count(lo) com_faixa, avg((r BETWEEN q1 AND q3)::INT) cobertura50,
              avg((r BETWEEN lo AND hi)::INT) cobertura80
            FROM base LEFT JOIN limites USING(modalidade,grupo)
            GROUP BY 1,2 ORDER BY 1,2
          ) TO ? (HEADER, FORMAT CSV)
        """,[str(pasta/f"monitoramento-{config['calibracao']}.csv")])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pasta',type=Path)
    parser.add_argument('--modelo',type=Path,default=ROOT/'ref/modelo_avaliacao.json')
    args=parser.parse_args()
    monitorar(args.pasta,args.modelo)
