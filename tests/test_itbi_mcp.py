import ast
import asyncio
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

import duckdb
from mcp.client import Client

from scripts.itbi_mcp import (FAIXAS_AREA_SEGMENTO, Limites, criar_servidor, ler_complemento, por_extenso,
                               variantes_logradouro)


class ConsultasITBI(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.pasta = Path(temp.name)
        arquivo = self.pasta / "itbi_2025.parquet"
        with duckdb.connect() as db:
            db.execute("""
                COPY (SELECT * FROM (VALUES
                    ('00100200001', DATE '2024-12-31', 100000, 2000, true, true),
                    ('00100100002', DATE '2025-01-02', 200000, NULL, true, false),
                    (NULL, NULL, 150000, NULL, false, false)
                ) t(sql, data_transacao, valor_transacao, preco_m2, is_compra_venda, mercado_ok)
                CROSS JOIN (SELECT '2025-01' AS ano_mes_pag, 'apt_condominio' AS segmento,
                    '01000000' AS cep, 'R SÉ' AS logradouro, 10 AS numero, 'AP 1 BL 3' AS complemento,
                    50 AS area_m2, 'Exemplo' AS natureza, 100.0 AS proporcao_pct, true AS is_transferencia_total,
                    true AS area_util_ok, NULL::VARCHAR AS tipo_financiamento)) TO ? (FORMAT PARQUET)
            """, [str(arquivo)])
        (self.pasta / "ipca.json").write_text(json.dumps({
            "base": "2025-01", "factors": {"2024-12": 2.0, "2025-01": 1.0},
        }))
        (self.pasta / "manifest.json").write_text(json.dumps({
            "ipca": {"base": "2025-01"}, "generated": "2025-02-10", "max_data_transacao": "2025-01-02", "max_ano_mes_pag": "2025-01",
            "years": [{"year": 2025, "file": arquivo.name, "rows": 3, "bytes": arquivo.stat().st_size}],
        }))
        self.server = criar_servidor(self.pasta)

    async def test_modelo_optativo(self):
        async with Client(self.server) as client:
            args = {"logradouro": "R SÉ", "numero": 10, "area_iptu_m2": 500}
            async def estimar(**kwargs):
                return (await client.call_tool("estimar_valor", {**args, **kwargs})).structured_content
            antigo = await estimar()
            self.assertEqual(antigo, await estimar(modelo="legado"))
            self.assertNotIn("avaliacao", antigo)
            novo = await estimar(modelo="hierarquico_v1")
            self.assertEqual(novo["avaliacao"]["estado"], "particao_ausente")
            self.assertEqual(antigo, {k: novo[k] for k in antigo})
            for extras in [{"segmento": "terreno"}, {"meses": 24}]:
                fora = await estimar(modelo="hierarquico_v1", **extras)
                self.assertEqual(fora["avaliacao"]["estado"], "fora_do_dominio")

    async def test_transacao_antes_do_ano_de_pagamento(self):
        async with Client(self.server) as c:
            args = {"de": "2024-12", "ate": "2024-12", "distrito": "Sé", "logradouro_contem": "se",
                    "somente_mercado": True}
            res = await c.call_tool("resumir_transacoes", args)
            self.assertEqual(res.structured_content["resultados"][0], {
                "transacoes_com_valor": 1, "p25_valor_brl": 100000, "p75_valor_brl": 100000,
                "p25_brl_m2": 2000, "p75_brl_m2": 2000, "amostra_m2_pequena": True, "periodo_recente": True,
                "transacoes": 1, "valor_total_brl": 100000, "valor_mediano_brl": 100000,
                "transacoes_com_preco_m2": 1, "mediana_brl_m2": 2000,
            })
            args["referencia"] = "pagamento"
            vazio = await c.call_tool("resumir_transacoes", args)
            self.assertEqual(vazio.structured_content["resultados"][0]["transacoes"], 0)
            self.assertIsNone(vazio.structured_content["resultados"][0]["mediana_brl_m2"])

    async def test_contagens_e_limites(self):
        async with Client(self.server) as c:
            args = {"agrupar_por": "mes", "referencia": "pagamento", "somente_compra_venda": True}
            res = await c.call_tool("resumir_transacoes", args)
            self.assertEqual(res.structured_content["resultados"], [{
                "transacoes_com_valor": 2, "p25_valor_brl": 125000, "p75_valor_brl": 175000,
                "p25_brl_m2": 2000, "p75_brl_m2": 2000, "amostra_m2_pequena": True, "periodo_recente": True,
                "grupo": "2025-01", "transacoes": 2, "transacoes_com_preco_m2": 1,
                "valor_total_brl": 300000, "valor_mediano_brl": 150000, "mediana_brl_m2": 2000,
            }])
            res = await c.call_tool("listar_transacoes", {"limite": 1})
            self.assertTrue(res.structured_content["ha_mais"])
            self.assertEqual([r["data_transacao"] for r in res.structured_content["registros"]], ["2025-01-02"])
            self.assertTrue((await c.call_tool("listar_transacoes", {"limite": 101})).is_error)
            self.assertTrue((await c.call_tool("resumir_transacoes", {"de": "2025-02", "ate": "2025-01"})).is_error)

    async def test_ipca_cruzamento_e_paginas(self):
        filtros = {"cep": "01000-000", "logradouro": "R Se", "numero": 10,
                   "moeda": "ipca", "referencia": "pagamento", "area_min_m2": 50, "area_max_m2": 50}
        async with Client(self.server) as c:
            res = await c.call_tool("resumir_transacoes", {
                **filtros, "agrupar_por": "trimestre", "segunda_dimensao": "faixa_area",
            })
            linha, = res.structured_content["resultados"]
            self.assertEqual((linha["grupo"], linha["grupo_2"]), ("2025-T1", "40–<60"))
            self.assertEqual((linha["transacoes"], linha["transacoes_com_valor"]), (3, 2))
            self.assertEqual((linha["valor_total_brl"], linha["mediana_brl_m2"]), (400000, 4000))
            registros = []
            inicio = 0
            while inicio is not None:
                page = (await c.call_tool("listar_transacoes", {
                    **filtros, "limite": 1, "deslocamento": inicio,
                })).structured_content
                self.assertEqual(page["base_ipca"], "2025-01")
                registros.extend(page["registros"])
                inicio = page["proximo_deslocamento"]
            self.assertEqual(len(registros), linha["transacoes"])
            self.assertEqual([r["valor_brl"] for r in registros], [200000, 200000, None])

    async def test_centro_independente_do_recorte(self):
        filtros = {"centro_cep": "01000000", "raio_m": 1, "de": "2024-12", "ate": "2024-12"}
        async with Client(self.server) as c:
            for nome in ("listar_transacoes", "resumir_transacoes"):
                res = (await c.call_tool(nome, filtros)).structured_content
                self.assertEqual(res["status"], "centro_ambiguo")
                self.assertEqual(len(res["alternativas"]), 2)
            filtros = {**filtros, "centro_cep": None, "centro_quadra": "001002"}
            res = (await c.call_tool("listar_transacoes", filtros)).structured_content
            registro, = res["registros"]
            self.assertEqual(registro["distancia_quadra_m"], 0)
            filtros["centro_quadra"] = "000000"
            res = (await c.call_tool("resumir_transacoes", filtros)).structured_content
            self.assertEqual(res["status"], "centro_ausente")

    async def test_morador_com_poucos_comparaveis(self):
        async with Client(self.server) as c:
            args = {"logradouro": "R Sé", "numero": "10", "area_iptu_m2": "50"}
            resposta = await c.get_prompt("meu_apartamento", args)
            dados = json.loads(resposta.messages[0].content.text.splitlines()[-1])
            self.assertEqual(len(dados["ultimas_vendas_nominais"]), 2)
            self.assertEqual(dados["estimativa"]["status"], "amostra_insuficiente")
            self.assertNotIn("valor_estimado_brl", dados["estimativa"])

    async def test_transporte_http(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            porta = s.getsockname()[1]
        script = Path(__file__).resolve().parents[1] / "scripts" / "itbi_mcp.py"
        processo = subprocess.Popen([sys.executable, str(script), "--data-dir", str(self.pasta),
                                     "--transport", "http", "--port", str(porta)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(processo.stderr.close)
        self.addCleanup(processo.wait, 10)
        self.addCleanup(processo.terminate)
        base = f"http://127.0.0.1:{porta}"
        for _ in range(100):
            if processo.poll() is not None:
                self.fail(processo.stderr.read().decode())
            try:
                with urlopen(base + "/health", timeout=1) as r:
                    saude = json.load(r)
                break
            except OSError:
                await asyncio.sleep(0.1)
        else:
            self.fail("Servidor HTTP não respondeu.")
        self.assertEqual(saude, {"status": "ok", "edicao": "2025-02-10", "ultimo_mes_pagamento": "2025-01"})
        async with Client(base + "/mcp") as c:
            res = await c.call_tool("resumir_transacoes", {"somente_compra_venda": True})
            self.assertEqual(res.structured_content["resultados"][0]["transacoes"], 2)
            prompt = await c.get_prompt("meu_apartamento", {"logradouro": "R Sé", "numero": "10"})
            self.assertIn("ultimas_vendas_nominais", prompt.messages[0].content.text)

    async def test_limite_de_grupos(self):
        async with Client(criar_servidor(self.pasta, Limites(max_grupos=1)), raise_exceptions=False) as c:
            grande = await c.call_tool("resumir_transacoes", {"agrupar_por": "mes"})
            self.assertEqual(grande.structured_content["status"], "resultado_grande")
            self.assertNotIn("resultados", grande.structured_content)
            cruzamento = await c.call_tool("resumir_transacoes", {"agrupar_por": "mes", "segunda_dimensao": "mes"})
            self.assertTrue(cruzamento.is_error)
            self.assertIn("dimensões distintas", cruzamento.content[0].text)
            total = await c.call_tool("resumir_transacoes", {})
            self.assertEqual(total.structured_content["resultados"][0]["transacoes"], 3)

    async def test_buscar_logradouro(self):
        async with Client(self.server, raise_exceptions=False) as c:
            achado = (await c.call_tool("buscar_logradouro", {"texto": "Rua Sé", "numero": 10})).structured_content
            self.assertEqual(achado["criterio"], "nome_exato")
            self.assertEqual(achado["candidatos"][0]["logradouro"], "R SÉ")
            self.assertEqual(achado["candidatos"][0]["transacoes_no_numero"], 3)
            self.assertEqual(achado["candidatos"][0]["filtro_predio"], {"logradouro": "R SÉ", "numero": 10})
            tipo_trocado = (await c.call_tool("buscar_logradouro", {"texto": "avenida se"})).structured_content
            self.assertEqual(tipo_trocado["criterio"], "palavras_exatas_sem_tipo")
            por_cep = (await c.call_tool("buscar_logradouro", {"cep": "01000-000"})).structured_content
            self.assertEqual([x["logradouro"] for x in por_cep["candidatos"]], ["R SÉ"])
            nada = (await c.call_tool("buscar_logradouro", {"texto": "xyzzy"})).structured_content
            self.assertEqual(nada["status"], "nao_encontrado")
            vazio = await c.call_tool("buscar_logradouro", {})
            self.assertTrue(vazio.is_error)
            dica = await c.call_tool("listar_transacoes", {"logradouro": "R SEE", "numero": 10})
            self.assertIn("buscar_logradouro", dica.structured_content["dica"])

    def test_variantes_logradouro(self):
        self.assertEqual(por_extenso(25), ["VINTE", "CINCO"])
        self.assertEqual(por_extenso(1932), ["MIL", "NOVECENTOS", "TRINTA", "DOIS"])
        self.assertEqual(por_extenso(100), ["CEM"])
        self.assertIn([["VINTE"], ["CINCO"], ["JANEIRO"]], [v[1:] for v in variantes_logradouro("Rua 25 de Janeiro")])
        self.assertEqual(variantes_logradouro("Av. São João", sem_tipo=True), [[["SAO", "S"], ["JOAO"]]])
        self.assertEqual(variantes_logradouro("rua 1º de março")[0][1], ["PRIMEIRO"])

    async def test_arquivos_brutos(self):
        async with Client(criar_servidor(self.pasta, url_publica="https://exemplo.test")) as c:
            brutos = (await c.call_tool("descrever_base", {})).structured_content["arquivos_brutos"]
            self.assertEqual(brutos["anos"], [{"ano_pagamento": 2025, "dtis": 3, "bytes": (self.pasta / "itbi_2025.parquet").stat().st_size,
                                               "url": "https://exemplo.test/parquet/itbi_2025.parquet"}])
            self.assertEqual(brutos["colunas"]["preco_m2"], "INTEGER")

    def test_banco_reconstruido_quando_a_edicao_muda(self):
        banco = self.pasta / "itbi.duckdb"
        self.assertTrue(banco.is_file())
        manifesto = json.loads((self.pasta / "manifest.json").read_text())
        manifesto["generated"] = "2025-03-01"
        (self.pasta / "manifest.json").write_text(json.dumps(manifesto))
        antes = banco.stat().st_mtime_ns
        criar_servidor(self.pasta)
        self.assertNotEqual(banco.stat().st_mtime_ns, antes)

    async def test_painel_area_semestre_e_link(self):
        async with Client(self.server, raise_exceptions=False) as c:
            args = dict(faixas_area=[0, 90], fator_area=0.5, moeda="ipca", somente_mercado=True)
            resumo = (await c.call_tool("resumir_transacoes", {
                **args, "agrupar_por": "semestre", "segunda_dimensao": "faixa_area_painel",
            })).structured_content["resultados"][0]
            self.assertEqual((resumo["grupo"], resumo["grupo_2"]), ("2024-S2", "0–<30"))
            self.assertEqual(resumo["mediana_brl_m2"], 8000)
            linha = (await c.call_tool("listar_transacoes", args)).structured_content["registros"][0]
            self.assertEqual((linha["area_m2"], linha["brl_m2"]), (25, 8000))
            painel = (await c.call_tool("comparar_painel", dict(**args, logradouro="R SÉ"))).structured_content
            self.assertEqual(painel["indicadores"]["mediana_brl_m2"], 8000)
            self.assertEqual(painel["selecao"], [])  # Venda anterior ao primeiro ano de pagamento
            self.assertIn("area=0%7C90", painel["link_painel"])
            self.assertIn("rua=R+S%C3%89", painel["link_painel"])
            for invalido in [dict(faixas_area=[30], area_max_m2=50), dict(anos_pagamento=[1990]),
                             dict(fator_area=0.1), dict(raio_m=300), dict(faixas_area=[80])]:
                self.assertTrue((await c.call_tool("comparar_painel", invalido)).is_error)

    async def test_esquema_plano(self):
        async with Client(self.server) as c:
            for ferramenta in (await c.list_tools()).tools:
                esquema = json.dumps(ferramenta.input_schema)
                self.assertNotIn("$ref", esquema, ferramenta.name)
                self.assertNotIn("$defs", esquema, ferramenta.name)
            listar = next(t for t in (await c.list_tools()).tools if t.name == "listar_transacoes")
            self.assertIn("raio_m", listar.input_schema["properties"])
            self.assertIn("Grafia cadastral", listar.input_schema["properties"]["logradouro"]["description"])

    async def test_argumento_desconhecido(self):
        async with Client(self.server, raise_exceptions=False) as c:
            antigo = await c.call_tool("resumir_transacoes", {"filtros": {"distrito": "Sé"}})
            self.assertTrue(antigo.is_error)
            self.assertIn("filtros", antigo.content[0].text)
            for ferramenta in (await c.list_tools()).tools:
                self.assertIs(ferramenta.input_schema.get("additionalProperties"), False, ferramenta.name)
            self.assertFalse((await c.call_tool("descrever_base", {})).is_error)

    def test_faixas_iguais_ao_pipeline(self):
        arvore = ast.parse((Path(__file__).resolve().parents[1] / "scripts" / "preprocess_itbi.py").read_text())
        faixas = next(ast.literal_eval(n.value) for n in arvore.body if isinstance(n, ast.Assign)
                      and any(getattr(alvo, "id", None) == "AREA_BANDS" for alvo in n.targets))
        self.assertEqual(FAIXAS_AREA_SEGMENTO, faixas)

    async def test_marcas_formato_e_filtros_novos(self):
        pasta = self.pasta / "predio"
        pasta.mkdir()
        arquivo = pasta / "itbi_2025.parquet"
        with duckdb.connect() as db:
            # Six market sales at ~R$ 5.000/m² in block 001002, one at 20x the median (bulk sale),
            # one partial transfer and one non-sale.
            db.execute("""
                COPY (SELECT '00100200' || lpad(i::VARCHAR, 3, '0') AS sql,
                    DATE '2025-01-01' + i::INTEGER AS data_transacao, v AS valor_transacao,
                    v / 50.0 AS preco_m2, cv AS is_compra_venda, m AS mercado_ok,
                    p AS proporcao_pct, p BETWEEN 99 AND 101 AS is_transferencia_total, true AS area_util_ok,
                    '2025-02' AS ano_mes_pag, 'apt_condominio' AS segmento, '01000000' AS cep,
                    'R SÉ' AS logradouro, 10 AS numero, c AS complemento, 50.0 AS area_m2,
                    nat AS natureza, NULL::VARCHAR AS tipo_financiamento
                FROM (VALUES
                    (1, 250000, true, true, 100, 'AP 11 BL 1', '1.Compra e venda'),
                    (2, 245000, true, true, 100, 'AP 12 BL 1', '1.Compra e venda'),
                    (3, 255000, true, true, 100, 'AP 21 BL 3', '1.Compra e venda'),
                    (4, 260000, true, true, 100, 'AP 22 BL 3', '1.Compra e venda'),
                    (5, 240000, true, true, 100, 'AP 31 BL 3', '1.Compra e venda'),
                    (6, 5000000, true, true, 100, 'AP 32 BL 3', '1.Compra e venda'),
                    (7, 120000, true, false, 50, 'AP 41 BL 3', '1.Compra e venda'),
                    (8, 250000, false, false, 100, 'AP 42 BL 3', '4.Arrematação (em leilão ou hasta pública)')
                ) t(i, v, cv, m, p, c, nat)) TO ? (FORMAT PARQUET)
            """, [str(arquivo)])
        (pasta / "manifest.json").write_text(json.dumps({
            "generated": "2025-03-01", "max_data_transacao": "2025-01-09", "max_ano_mes_pag": "2025-02",
            "years": [{"year": 2025, "file": arquivo.name, "rows": 8, "bytes": arquivo.stat().st_size}],
        }))
        async with Client(criar_servidor(pasta), raise_exceptions=False) as c:
            todos = (await c.call_tool("listar_transacoes", {"limite": 100, "ordenar_por": "antigas"})).structured_content
            por_ap = {r["complemento"]: r for r in todos["registros"]}
            self.assertNotIn("filtros", todos)
            self.assertNotIn("anos_pagamento_disponiveis", todos)
            self.assertEqual(por_ap["AP 11 BL 1"]["sql"], "00100200001")
            self.assertIs(por_ap["AP 11 BL 1"]["atipico"], False)
            self.assertEqual((por_ap["AP 32 BL 3"]["atipico"], por_ap["AP 32 BL 3"]["razao_mediana_quadra"]), (True, 19.8))
            self.assertEqual(por_ap["AP 41 BL 3"]["motivos_exclusao"], ["transferencia_parcial"])
            self.assertEqual(por_ap["AP 41 BL 3"]["proporcao_pct"], 50)
            self.assertEqual(por_ap["AP 42 BL 3"]["motivos_exclusao"], ["nao_compra_venda"])
            self.assertEqual(por_ap["AP 42 BL 3"]["base_area"], "area_construida_iptu")

            painel = (await c.call_tool("comparar_painel", {})).structured_content
            self.assertEqual(painel["indicadores"]["atipicas_excluidas"], 1)
            recorte = (await c.call_tool("comparar_painel", {"valor_min_brl": 300000})).structured_content
            self.assertEqual(recorte["indicadores"]["transacoes"], 1)  # Recalcula no recorte de uma venda
            sem_atipicos = (await c.call_tool("resumir_transacoes", {"somente_mercado": True, "excluir_atipicos": True})).structured_content
            self.assertEqual(sem_atipicos["resultados"][0]["transacoes"], 5)
            bloco3 = (await c.call_tool("listar_transacoes", {"complemento_contem": "bl 3", "natureza": ["arremata"],
                                                              "campos": ["complemento"]})).structured_content
            self.assertEqual(bloco3["registros"], [{"complemento": "AP 42 BL 3"}])
            unidade = (await c.call_tool("listar_transacoes", {"sql": "001.002.0000-3", "campos": ["complemento"]})).structured_content
            self.assertEqual(unidade["registros"], [{"complemento": "AP 21 BL 3"}])
            caros = (await c.call_tool("listar_transacoes", {"ordenar_por": "maior_valor", "limite": 2, "formato": "csv",
                                                             "campos": ["complemento", "valor_brl", "atipico", "motivos_exclusao"]})).structured_content
            self.assertEqual(caros["csv"], "complemento,valor_brl,atipico,motivos_exclusao\n"
                                           "AP 32 BL 3,5000000,true,\nAP 22 BL 3,260000,false,\n")
            self.assertNotIn("registros", caros)
            self.assertTrue(caros["ha_mais"])
            proximas = await c.call_tool("listar_transacoes", {"ordenar_por": "mais_proximas"})
            self.assertIn("busca por raio", proximas.content[0].text)
            descricao = (await c.call_tool("descrever_base", {})).structured_content
            self.assertIn("150.000", descricao["mercado_ok"]["regra"])
            self.assertEqual(descricao["limites"]["requisicoes_por_minuto_por_ip"], 60)
            self.assertEqual(descricao["naturezas"]["1.Compra e venda"], 7)

    def test_ler_complemento(self):
        casos = {
            "AP 132 E 3VGS": {"tipo_unidade": "apartamento", "unidade": "132", "vagas": 3, "andar_provavel": 13},
            "APTO 1103 BL C": {"tipo_unidade": "apartamento", "unidade": "1103", "bloco": "C", "andar_provavel": 11},
            "TORRE 02 APT 1414": {"tipo_unidade": "apartamento", "unidade": "1414", "bloco": "2", "andar_provavel": 14},
            "AP 905 E VG": {"tipo_unidade": "apartamento", "unidade": "905", "vagas": 1, "andar_provavel": 9},
            "AP 34 TORRE": {"tipo_unidade": "apartamento", "unidade": "34", "andar_provavel": 3},
            "AP 72 7 AND": {"tipo_unidade": "apartamento", "unidade": "72", "andar_provavel": 7},
            "CJ 608": {"tipo_unidade": "sala", "unidade": "608", "andar_provavel": 6},
            "VG 133": {"tipo_unidade": "vaga", "unidade": "133"},
            "407": {"unidade": "407", "andar_provavel": 4},
            "LT 30 Q 49": {},
        }
        for texto, esperado in casos.items():
            with self.subTest(texto=texto):
                self.assertEqual({k: v for k, v in ler_complemento(texto).items() if v is not None}, esperado)

    async def test_guia_escala_historico_e_estimativa(self):
        pasta = self.pasta / "guia"
        pasta.mkdir()
        arquivo = pasta / "itbi_2025.parquet"
        with duckdb.connect() as db:
            # Unit 11 sold twice (Dec 2024, IPCA factor 2, and Jan 2025); AP 32 declared at 10x
            # (venal 200 mil: suspeita_escala). Guide fields as preprocess_itbi.py writes them.
            db.execute("""
                COPY (SELECT sql, d AS data_transacao, v AS valor_transacao, v / 50.0 AS preco_m2,
                    true AS is_compra_venda, true AS mercado_ok, 100.0 AS proporcao_pct,
                    true AS is_transferencia_total, true AS area_util_ok, strftime(d, '%Y-%m') AS ano_mes_pag,
                    'apt_condominio' AS segmento, '01000000' AS cep, 'R SÉ' AS logradouro, 10 AS numero,
                    c AS complemento, 50.0 AS area_m2, '1.Compra e venda' AS natureza,
                    NULL::VARCHAR AS tipo_financiamento, 200000::BIGINT AS valor_venal,
                    0::BIGINT AS valor_financiado, 0.01::FLOAT AS fracao_ideal, 20::SMALLINT AS uso,
                    22::SMALLINT AS padrao, 'APARTAMENTO EM CONDOMÍNIO' AS desc_uso,
                    'RESIDENCIAL VERTICAL' AS desc_padrao
                FROM (VALUES
                    ('00100200011', DATE '2025-01-02', 250000, 'AP 11 E VG'),
                    ('00100200012', DATE '2025-01-03', 245000, 'APTO 12'),
                    ('00100200021', DATE '2025-01-04', 255000, 'AP 21 BL 3'),
                    ('00100200022', DATE '2025-01-05', 260000, 'AP 22 TORRE 3'),
                    ('00100200031', DATE '2025-01-06', 240000, 'AP 31 E 2VGS'),
                    ('00100200032', DATE '2025-01-07', 2500000, 'AP 32'),
                    ('00100200011', DATE '2024-12-31', 100000, 'AP 11')
                ) t(sql, d, v, c)) TO ? (FORMAT PARQUET)
            """, [str(arquivo)])
        (pasta / "ipca.json").write_text(json.dumps({"base": "2025-01", "factors": {"2024-12": 2.0, "2025-01": 1.0}}))
        (pasta / "manifest.json").write_text(json.dumps({
            "ipca": {"base": "2025-01"}, "generated": "2025-03-01", "max_data_transacao": "2025-01-07",
            "max_ano_mes_pag": "2025-01",
            "years": [{"year": 2025, "file": arquivo.name, "rows": 7, "bytes": arquivo.stat().st_size}],
        }))
        async with Client(criar_servidor(pasta), raise_exceptions=False) as c:
            todos = (await c.call_tool("listar_transacoes", {"limite": 100})).structured_content["registros"]
            por_ap = {r["complemento"]: r for r in todos}
            self.assertEqual((por_ap["AP 32"]["suspeita_escala"], por_ap["AP 11 E VG"]["suspeita_escala"]), (True, False))
            self.assertEqual(por_ap["AP 11 E VG"]["valor_venal_brl"], 200000)
            self.assertEqual(por_ap["AP 11 E VG"]["padrao_iptu"], "22 RESIDENCIAL VERTICAL")
            self.assertEqual((por_ap["AP 11 E VG"]["unidade"], por_ap["AP 11 E VG"]["vagas"]), ("11", 1))
            self.assertEqual((por_ap["AP 22 TORRE 3"]["bloco"], por_ap["AP 31 E 2VGS"]["vagas"]), ("3", 2))
            self.assertNotIn("fracao_ideal", por_ap["AP 32"])
            extra = (await c.call_tool("listar_transacoes", {"sql": "00100200032", "campos": [
                "razao_valor_venal", "fracao_ideal", "uso_iptu"]})).structured_content["registros"]
            self.assertEqual(extra, [{"razao_valor_venal": 12.5, "fracao_ideal": 0.01,
                                      "uso_iptu": "APARTAMENTO EM CONDOMÍNIO"}])
            limpos = (await c.call_tool("resumir_transacoes", {"excluir_atipicos": True})).structured_content
            self.assertEqual(limpos["resultados"][0]["transacoes"], 6)
            bloco = (await c.call_tool("listar_transacoes", {"unidade": "21", "bloco": "03", "campos": ["sql"]}))
            self.assertEqual(bloco.structured_content["registros"], [{"sql": "00100200021"}])

            historico = (await c.call_tool("historico_unidade", {"logradouro": "R SE", "numero": 10,
                                                                 "unidade": "11"})).structured_content
            self.assertEqual(historico["sql"], "00100200011")
            self.assertEqual([r["valor_ipca_brl"] for r in historico["registros"]], [200000, 250000])
            revenda, = historico["revendas"]
            self.assertEqual((revenda["variacao_nominal_pct"], revenda["variacao_real_pct"]), (150.0, 25.0))
            self.assertNotIn("variacao_real_anual_pct", revenda)
            ambigua = (await c.call_tool("historico_unidade", {"logradouro": "R SE", "numero": 10,
                                                               "unidade": "99"})).structured_content
            self.assertEqual(ambigua["status"], "unidade_nao_encontrada")
            self.assertTrue((await c.call_tool("historico_unidade", {"numero": 10})).is_error)

            estimativa = (await c.call_tool("estimar_valor", {"sql": "001.002.0001-1"})).structured_content
            self.assertEqual((estimativa["status"], estimativa["nivel"]), ("ok", "predio_area_parecida"))
            self.assertEqual(estimativa["imovel"]["area_iptu_m2"], 50)
            self.assertEqual(estimativa["brl_m2"], {"p25": 4825, "mediana": 4950, "p75": 5075})
            self.assertEqual(estimativa["valor_estimado_brl"], {"inferior": 241000, "central": 248000,
                                                                "superior": 254000})
            self.assertEqual((estimativa["exclusoes"]["dtis"], estimativa["exclusoes"]["suspeita_escala"]), (7, 1))
            self.assertEqual(len(estimativa["comparaveis"]), 6)
            self.assertEqual(estimativa["tendencia_anual"], [{"ano": "2024", "vendas": 1, "mediana_brl_m2": 4000},
                                                             {"ano": "2025", "vendas": 5, "mediana_brl_m2": 5000}])
            poucos = (await c.call_tool("estimar_valor", {"logradouro": "R SE", "numero": 10, "area_iptu_m2": 500,
                                                          "segmento": "sala_condominio"})).structured_content
            self.assertEqual(poucos["status"], "amostra_insuficiente")
            self.assertEqual(len(poucos["tentativas"]), 4)

    def test_particao_ausente(self):
        (self.pasta / "itbi_2025.parquet").unlink()
        with self.assertRaisesRegex(ValueError, "ausente"):
            criar_servidor(self.pasta)
