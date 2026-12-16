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

from scripts.itbi_mcp import Limites, criar_servidor, por_extenso, variantes_logradouro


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
                    '01000000' AS cep, 'R SÉ' AS logradouro, 10 AS numero, NULL AS complemento,
                    50 AS area_m2, 'Exemplo' AS natureza)) TO ? (FORMAT PARQUET)
            """, [str(arquivo)])
        (self.pasta / "ipca.json").write_text(json.dumps({
            "base": "2025-01", "factors": {"2024-12": 2.0, "2025-01": 1.0},
        }))
        (self.pasta / "manifest.json").write_text(json.dumps({
            "ipca": {"base": "2025-01"}, "generated": "2025-02-10", "max_data_transacao": "2025-01-02", "max_ano_mes_pag": "2025-01",
            "years": [{"year": 2025, "file": arquivo.name, "rows": 3, "bytes": arquivo.stat().st_size}],
        }))
        self.server = criar_servidor(self.pasta)

    async def test_transacao_antes_do_ano_de_pagamento(self):
        async with Client(self.server) as c:
            args = {"filtros": {"de": "2024-12", "ate": "2024-12", "distrito": "Sé",
                                "logradouro": "se", "somente_mercado": True}}
            res = await c.call_tool("resumir_transacoes", args)
            self.assertEqual(res.structured_content["resultados"][0], {
                "transacoes_com_valor": 1, "p25_valor_brl": 100000, "p75_valor_brl": 100000,
                "p25_brl_m2": 2000, "p75_brl_m2": 2000, "amostra_m2_pequena": True, "periodo_recente": True,
                "transacoes": 1, "valor_total_brl": 100000, "valor_mediano_brl": 100000,
                "transacoes_com_preco_m2": 1, "mediana_brl_m2": 2000,
            })
            args["filtros"]["referencia"] = "pagamento"
            vazio = await c.call_tool("resumir_transacoes", args)
            self.assertEqual(vazio.structured_content["resultados"][0]["transacoes"], 0)
            self.assertIsNone(vazio.structured_content["resultados"][0]["mediana_brl_m2"])

    async def test_contagens_e_limites(self):
        async with Client(self.server) as c:
            args = {"agrupar_por": "mes", "filtros": {"referencia": "pagamento", "somente_compra_venda": True}}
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
            self.assertTrue((await c.call_tool("resumir_transacoes", {
                "filtros": {"de": "2025-02", "ate": "2025-01"},
            })).is_error)

    async def test_ipca_cruzamento_e_paginas(self):
        filtros = {"cep": "01000-000", "predio": {"logradouro": "R Se", "numero": 10},
                   "moeda": "ipca", "referencia": "pagamento", "area_min_m2": 50, "area_max_m2": 50}
        async with Client(self.server) as c:
            res = await c.call_tool("resumir_transacoes", {
                "filtros": filtros, "agrupar_por": "trimestre", "segunda_dimensao": "faixa_area",
            })
            linha, = res.structured_content["resultados"]
            self.assertEqual((linha["grupo"], linha["grupo_2"]), ("2025-T1", "40–<60"))
            self.assertEqual((linha["transacoes"], linha["transacoes_com_valor"]), (3, 2))
            self.assertEqual((linha["valor_total_brl"], linha["mediana_brl_m2"]), (400000, 4000))
            registros = []
            inicio = 0
            while inicio is not None:
                page = (await c.call_tool("listar_transacoes", {
                    "filtros": filtros, "limite": 1, "deslocamento": inicio,
                })).structured_content
                self.assertEqual(page["base_ipca"], "2025-01")
                registros.extend(page["registros"])
                inicio = page["proximo_deslocamento"]
            self.assertEqual(len(registros), linha["transacoes"])
            self.assertEqual([r["valor_brl"] for r in registros], [200000, 200000, None])

    async def test_centro_independente_do_recorte(self):
        filtros = {"centro": {"cep": "01000000"}, "raio_m": 1, "de": "2024-12", "ate": "2024-12"}
        async with Client(self.server) as c:
            for nome in ("listar_transacoes", "resumir_transacoes"):
                res = (await c.call_tool(nome, {"filtros": filtros})).structured_content
                self.assertEqual(res["status"], "centro_ambiguo")
                self.assertEqual(len(res["alternativas"]), 2)
            filtros["centro"] = {"quadra": "001002"}
            res = (await c.call_tool("listar_transacoes", {"filtros": filtros})).structured_content
            registro, = res["registros"]
            self.assertEqual(registro["distancia_quadra_m"], 0)
            filtros["centro"] = {"quadra": "000000"}
            res = (await c.call_tool("resumir_transacoes", {"filtros": filtros})).structured_content
            self.assertEqual(res["status"], "centro_ausente")

    async def test_morador_com_poucos_comparaveis(self):
        async with Client(self.server) as c:
            args = {"logradouro": "R Sé", "numero": "10", "area_iptu_m2": "50"}
            resposta = await c.get_prompt("meu_apartamento", args)
            dados = json.loads(resposta.messages[0].content.text.splitlines()[-1])
            self.assertEqual(len(dados["ultimas_vendas_nominais"]), 2)
            self.assertEqual(dados["comparaveis"]["resultados"][0]["transacoes_com_preco_m2"], 1)
            self.assertNotIn("referencia_brl", dados)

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
            res = await c.call_tool("resumir_transacoes", {"filtros": {"somente_compra_venda": True}})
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
            dica = await c.call_tool("listar_transacoes", {"filtros": {"predio": {"logradouro": "R SE", "numero": 11}}})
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

    def test_particao_ausente(self):
        (self.pasta / "itbi_2025.parquet").unlink()
        with self.assertRaisesRegex(ValueError, "ausente"):
            criar_servidor(self.pasta)
