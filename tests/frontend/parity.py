"""Build a browser fixture and save real in-process MCP responses for its dashboard links."""
import asyncio
import json
import shutil
import sys
from pathlib import Path

import duckdb
from mcp.client import Client
from scripts.itbi_mcp import criar_servidor


async def main(root):
    data = root / "parquet"
    data.mkdir(parents=True)
    shutil.copytree("assets", root / "assets")
    shutil.copytree("ref", root / "ref")
    shutil.copy("index.html", root)
    (root / "geo").mkdir()
    shutil.copy("geo/quadras_geo.parquet", root / "geo")
    years = []
    factors = {f"{y}-{m:02}":1.0 for y in range(2023,2027) for m in range(1,13)}
    with duckdb.connect() as db:
        for year in (2025, 2026, 2024, 2023):
            file = data / f"itbi_{year}.parquet"
            db.execute(f"""
                COPY (SELECT sq || lpad(i::VARCHAR,5,'0') AS sql,
                    'R TESTE' AS logradouro, numero::DOUBLE AS numero, 'AP '||i AS complemento, 'CENTRO' AS bairro,
                    '01310100' AS cep, 'Compra e venda' AS natureza, area AS area_m2,
                    IF(i=7, 40000, 4000 + i*100 + numero) AS preco_m2, area * preco_m2 AS valor_transacao,
                    make_date({year}, mes, 10) AS data_transacao, 100 AS proporcao, 100 AS proporcao_pct,
                    true AS is_transferencia_total, true AS is_compra_venda, true AS area_util_ok,
                    NULL::VARCHAR AS tipo_financiamento, {year} AS ano_pag, mes AS mes_pag,
                    strftime(data_transacao, '%Y-%m') AS ano_mes_pag, 'apt_condominio' AS segmento,
                    i <> 0 AS mercado_ok
                FROM (VALUES ('009063', 10), ('009064', 20)) blocos(sq, numero)
                CROSS JOIN (VALUES (40), (60), (120), (180)) areas(area)
                CROSS JOIN (VALUES (1), (7)) meses(mes)
                CROSS JOIN range(8) seq(i) WHERE {year}>=2025
                UNION ALL BY NAME
                SELECT sq||lpad((numero*10+i)::VARCHAR,5,'0') AS sql,'R SÉ' logradouro,numero,
                    60 area_m2,4500 preco_m2,270000 valor_transacao,DATE '2025-01-10' data_transacao,
                    '2025-01' ano_mes_pag,2025 ano_pag,1 mes_pag,'apt_condominio' segmento,
                    i<n mercado_ok, true is_transferencia_total,true is_compra_venda,true area_util_ok,
                    100 proporcao,100 proporcao_pct,'Compra e venda' natureza
                FROM (VALUES ('009063',31,1),('009063',32,2),('009063',33,0),('009034',34,0)) a(sq,numero,n)
                CROSS JOIN range(2) b(i) WHERE {year}=2025) TO ? (FORMAT PARQUET)
            """, [str(file)])
            years.append(dict(year=year, file=file.name, rows=136 if year==2025 else 128 if year==2026 else 0, bytes=file.stat().st_size, default=year>=2025))
            factors.update({f"{year}-01": 1.2, f"{year}-07": 1.0})
    (data / "ipca.json").write_text(json.dumps(dict(base="2026-07", factors=factors)))
    (data / "manifest.json").write_text(json.dumps(dict(
        years=years, generated="2026-08-01", max_data_transacao="2026-07-10", max_ano_mes_pag="2026-07",
        ipca=dict(file="ipca.json", base="2026-07"))))
    cases = [
        {},
        dict(distrito="JARDIM PAULISTA", segmento="apt_condominio", moeda="ipca", fator_area=0.5,
             faixas_area=[0, 60]),
        dict(anos_pagamento=[2025], logradouro="R TESTE", numero=10, area_min_m2=60, area_max_m2=60,
             somente_mercado=False, excluir_atipicos=False),
        dict(anos_pagamento=[2026], mes_pagamento=1, valor_min_brl=100000, valor_max_brl=500000,
             centro_quadra="009063", raio_m=300),
    ]
    async with Client(criar_servidor(data)) as client:
        results = [(await client.call_tool("comparar_painel", case)).structured_content for case in cases]
        avaliacoes = []
        for args in [dict(logradouro="R TESTE",numero=10,area_iptu_m2=60),dict(sql="00906300001"),
                     *(dict(logradouro="r se",numero=n,area_iptu_m2=60) for n in range(31,35)),
                     dict(logradouro="R SÉ",numero=33,area_iptu_m2=1000)]:
            r = (await client.call_tool("estimar_valor",dict(modelo="hierarquico_v1",**args))).structured_content
            av = r["avaliacao"]
            if "numero" in args:
                assert f"num={args['numero']}&" in av["link_painel"]
            assert av["estado"]==("amostra_insuficiente" if args.get("area_iptu_m2")==1000 else "ok"),av
            if args.get("numero")==34:
                assert av["raio"]==700
            avaliacoes.append(av)
        (root/"avaliacoes.json").write_text(json.dumps(avaliacoes))
    assert results[0]["indicadores"]["atipicas_excluidas"] == 32
    assert len(results[0]["selecao"]) == 3
    assert results[1]["selecao"] != results[1]["cidade"]
    (root / "cases.json").write_text(json.dumps(results))


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
