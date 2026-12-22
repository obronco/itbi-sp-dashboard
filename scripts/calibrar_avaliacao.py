"""Retrospectiva mensal. A saída individual fica em data/analises."""
import json
from pathlib import Path
import duckdb
import pandas as pd
import testar_hierarquia as t

REF = Path(__file__).resolve().parents[1]/'ref'
SQL = (REF/'avaliacao/estatisticas.sql').read_text()


def gerar():
    fatores = json.loads((t.PASTA/'ipca.json').read_text())['factors']
    manifesto = json.loads((t.PASTA/'manifest.json').read_text())
    anos = {p['year'] for p in manifesto['years'] if (t.PASTA/p['file']).is_file()}
    for mes in pd.date_range(t.INICIO-pd.DateOffset(months=36),t.FIM,inclusive='left',freq='MS'):
        if mes.year not in anos or not fatores.get(mes.strftime('%Y-%m'),0)>0:
            raise ValueError(f"Histórico incompleto em {mes}")
    partes = []
    with duckdb.connect(config={'threads':4}) as db:
        t.preparar(db, fatores, True)
        db.execute("""CREATE TEMP TABLE cadastro AS
          SELECT lpad(sql,11,'0') unidade, strip_accents(upper(logradouro)) rua, numero,
          data_transacao::date dia, (ano_mes_pag||'-01')::date pago, area_m2 area, segmento
          FROM read_parquet(?,union_by_name=true) WHERE sql IS NOT NULL""",
          [str(t.PASTA/'itbi_*.parquet')])
        for c in pd.date_range(t.INICIO,t.FIM,inclusive='left',freq='MS'):
            args = {'c':c.date(),'f':fatores[(c-pd.DateOffset(months=1)).strftime('%Y-%m')]}
            db.execute("""CREATE OR REPLACE TEMP TABLE historico AS
              WITH base AS (
                SELECT *,corrigido/$f valor FROM vendas WHERE dia<$c AND pago<$c
                AND dia >= $c - INTERVAL 36 MONTH AND area>0 AND NOT suspeita
              )
              SELECT * FROM base WINDOW w AS (PARTITION BY q)
              QUALIFY count(*) OVER w<5 OR valor/median(valor) OVER w BETWEEN 1./3 AND 3""",args)
            db.execute("""CREATE OR REPLACE TEMP TABLE alvos AS
              WITH alvo AS (SELECT * FROM vendas WHERE endereco AND dia >= $c AND dia<$c+INTERVAL 1 MONTH),
              passado AS (SELECT * FROM cadastro WHERE dia<$c AND pago<$c AND dia >= $c-INTERVAL 36 MONTH),
              enderecos AS (SELECT hash(rua,numero) predio,min(left(unidade,6)::int) q FROM passado
                GROUP BY predio HAVING count(distinct left(unidade,6))=1),
              ultimo AS (SELECT * FROM passado WHERE area>0 AND numero>0 AND rua IS NOT NULL
                QUALIFY row_number() OVER(PARTITION BY unidade ORDER BY dia DESC,pago DESC,rua,numero,area,segmento)=1)
              SELECT a.id*2+if(mod='sql',1,0) id, mod modalidade,a.dia,a.pago,$c corte,
                a.unidade alvo_sql,if(mod='sql',a.unidade,NULL) unidade,
                if(mod<>'endereco',hash(u.rua,u.numero),a.predio) predio,if(mod<>'endereco' AND u.segmento='apt_condominio',a.q,
                if(mod='endereco',e.q,NULL)) q,if(mod<>'endereco',u.area,a.area) area,
                a.corrigido*a.area/$f preco_total
              FROM alvo a CROSS JOIN (VALUES ('sql'),('endereco')) modos(mod)
              LEFT JOIN ultimo u ON a.unidade=u.unidade
              LEFT JOIN enderecos e ON e.predio=a.predio""",args)
            db.execute("""ALTER TABLE alvos ADD COLUMN sem_geo BOOLEAN""")
            db.execute("""UPDATE alvos SET sem_geo=(q IS NOT NULL AND q NOT IN (SELECT origem FROM viz))""")
            db.execute("UPDATE alvos SET q=NULL WHERE sem_geo")
            db.execute("SET disabled_optimizers='join_order,build_side_probe_side'")
            previsoes = db.sql(SQL).df()
            db.execute("SET disabled_optimizers=''")
            # Replay the legacy hierarchy as of the cutoff, including own sales.
            db.execute("""CREATE OR REPLACE TEMP TABLE historico AS
                WITH refs AS (SELECT q,median(referencia) med FROM vendas WHERE dia<$c AND pago<$c
                    AND NOT suspeita GROUP BY q HAVING count(*)>=5)
                SELECT v.*,corrigido/$f valor FROM vendas v LEFT JOIN refs USING(q)
                WHERE dia<$c AND pago<$c AND dia >= $c-INTERVAL 36 MONTH AND NOT suspeita
                AND (med IS NULL OR referencia/med BETWEEN 1./3 AND 3)""",args)
            db.execute("""CREATE OR REPLACE TEMP TABLE legado AS
                WITH quadras AS (SELECT hash(rua,numero) predio,left(unidade,6)::int q,count(*) n
                  FROM cadastro WHERE dia<$c AND pago<$c GROUP BY 1,2
                  QUALIFY row_number() OVER(PARTITION BY predio ORDER BY count(*) DESC,q)=1)
                SELECT a.* REPLACE(NULL::VARCHAR AS unidade,b.q AS q)
                FROM alvos a LEFT JOIN quadras b USING(predio) WHERE a.q IS NOT NULL""",{'c':c.date()})
            db.execute("SET disabled_optimizers='join_order,build_side_probe_side'")
            replay = SQL.replace('FROM alvos','FROM legado').replace('AND a.q=b.q','')
            antigo = db.sql("SELECT id,round(atual) legado FROM ("+replay+")").df()
            partes.append(previsoes.merge(antigo,on='id',how='left',validate='one_to_one'))
            db.execute("SET disabled_optimizers=''")
            if c.month==1: print(c,flush=True)
    return pd.concat(partes,ignore_index=True)


if __name__=='__main__':
    df=t.executar(gerar,'v1')
