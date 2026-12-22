"""Contratos numéricos da consulta compartilhada por DuckDB nativo e WASM."""
import json
import math
from pathlib import Path
import unittest

import duckdb

REF = Path(__file__).resolve().parents[1] / 'ref'
STATS = (REF / 'avaliacao/estatisticas.sql').read_text()
QUERY = (REF / 'avaliacao/consulta.sql').read_text().replace(
    '/*estatisticas*/', STATS).replace('/*escala*/', 't.suspeita_escala')


class Avaliacao(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""
            CREATE TABLE geo AS SELECT '001002' sq, -23.::DOUBLE lat, -46.::DOUBLE lon;
            CREATE TABLE ipca AS SELECT '2023-01' ym, 2.::DOUBLE f UNION ALL SELECT '2025-12',1.;
            CREATE TABLE itbi AS SELECT '00100200000' AS sql,'R SÉ' logradouro,10 numero,
                -23.::DOUBLE lat,-46.::DOUBLE lon,100.::DOUBLE area_m2,'apt_condominio' segmento,
                DATE '2025-12-31' data_transacao,'2025-12' ano_mes_pag,true mercado_ok,
                9000.::DOUBLE preco_m2, false suspeita_escala;
            INSERT INTO itbi SELECT '0010020001'||i,'R OUTRA',20,-23,-46,100,'apt_condominio',
                '2025-12-31','2025-12',true,11650,false FROM range(5) a(i)
        """)

    def consultar(self, unidade='00100200000', quadra=None):
        return json.loads(self.db.execute(QUERY,[unidade,'r se',10,100,quadra,'2026-01-01',1]).fetchone()[0])

    def inserir(self,n):
        self.db.execute("""INSERT INTO itbi SELECT '001002'||lpad((i+20)::VARCHAR,5,'0'),'R SÉ',10,-23,-46,
            if(i%2=0,75,125),'apt_condominio','2023-01-01','2023-01',true,6500,false FROM range(?) a(i)""",[n])

    def test_pesos(self):
        for n in (0,1,2,4,5,20):
            self.db.execute("DELETE FROM itbi WHERE ano_mes_pag='2023-01'")
            self.inserir(n)
            r=self.consultar()
            self.assertEqual((r['n'],r['fora300']),(n,5))
            if n:
                self.assertAlmostEqual(r['peso'], n/(n+.25))
                self.assertEqual(r['ultimo']['vendas'],n)
            else:
                self.assertIsNone(r['peso'])
                self.assertEqual(r['nivel'],'raio')
            if n==2:
                self.assertAlmostEqual(r['valor_brl'],1285000)

    def test_limites(self):
        self.inserir(2)
        for change in ("ano_mes_pag='2026-01'","data_transacao='2026-01-01'",
                       "data_transacao='2022-12-31'","area_m2=125.01","area_m2=74.99",
                       "suspeita_escala=true","preco_m2=1","mercado_ok=false"):
            self.db.execute('BEGIN')
            self.db.execute("UPDATE itbi SET "+change+" WHERE numero=10 AND sql<>'00100200000'")
            self.assertEqual(self.consultar()['n'],0,change)
            self.db.execute('ROLLBACK')
        self.db.execute("DELETE FROM ipca WHERE ym='2023-01'")
        self.assertEqual(self.consultar()['estado'],'ipca_incompleto')

    def test_endereco(self):
        self.assertEqual(self.consultar(None)['n'],1)
        self.db.execute("INSERT INTO itbi SELECT * REPLACE ('00100300000' AS sql) FROM itbi WHERE numero=10")
        self.assertEqual(self.consultar(None)['estado'],'escolha_quadra')
        self.assertEqual(self.consultar(None,'001002')['n'],1)
        self.db.execute('DELETE FROM itbi WHERE numero=20')
        self.assertEqual(self.consultar()['estado'],'amostra_insuficiente')

    def test_mediana_so_a_partir_de_cinco(self):
        self.db.execute("DELETE FROM itbi WHERE numero=20")
        self.inserir(3)
        self.db.execute("UPDATE itbi SET preco_m2=1 WHERE sql='00100200020'")
        self.assertEqual(self.consultar()['n'],3)
        self.db.execute("INSERT INTO itbi SELECT * REPLACE ('00100200033' AS sql) FROM itbi WHERE sql='00100200022'")
        self.assertEqual(self.consultar()['n'],3)

    def test_raios_inclusivos(self):
        self.db.execute("CREATE TABLE alvos AS SELECT 1 id,'A' predio,1 q,100 area,'00000' unidade")
        self.db.execute("CREATE TABLE historico AS SELECT 'B' predio,2 q,100 area,i::VARCHAR unidade,10 valor FROM range(5) t(i)")
        for d, esperado in [(300,300),(300.001,700),(700,700),(700.001,None)]:
            self.db.execute("CREATE OR REPLACE TABLE viz AS SELECT 1 origem,2 destino,? d2 WHERE ?<=700",[d*d,d])
            self.assertEqual(self.db.sql('SELECT raio FROM ('+STATS+')').fetchone()[0], esperado)

    def test_modelo(self):
        m=json.loads((REF/'modelo_avaliacao.json').read_text())
        self.assertEqual((m['modelo'],m['moeda'],m['k'],m['meses']),('hierarquico_v1','BRL',.25,36))
        for modo in ('sql','endereco'):
            for grupo in m['grupos'][modo].values():
                self.assertTrue(grupo['aprovado'])
                self.assertGreaterEqual(grupo['n'],200)
                self.assertGreaterEqual(grupo['enderecos'],30)
                q=grupo['quantis']
                self.assertEqual(len(q),4)
                self.assertTrue(all(math.isfinite(x) and x>0 for x in q))
                self.assertEqual(q,sorted(q))
