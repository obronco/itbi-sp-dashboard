"""Validação mensal de comparáveis de apartamentos em São Paulo, sem alterar o MCP."""
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PASTA = ROOT / "parquet"
OUT = ROOT / "data/analises"
JANELAS = (6, 12, 18, 36)
PESOS = (0, 0.25, 0.5, 1, 2, 4, 8, 16)


def preparar(db, fatores, versao=False):
    arquivos = sorted(str(p) for p in PASTA.glob("itbi_*.parquet"))
    escala = "false"
    if versao and "valor_venal" in db.read_parquet(arquivos, union_by_name=True).columns:
        escala = """is_transferencia_total AND valor_venal>0 AND proporcao_pct>0
            AND valor_transacao/(valor_venal*proporcao_pct/100) NOT BETWEEN 0.1 AND 10"""
    predio = ("hash(strip_accents(upper(logradouro)),numero)" if versao else
              "dense_rank() OVER (ORDER BY strip_accents(upper(logradouro)),numero)")
    db.execute(f"""
        CREATE TEMP TABLE vendas AS
        SELECT row_number() OVER () id, {predio} predio,
            lpad(sql,11,'0') unidade, substr(lpad(sql,11,'0'),1,6)::INT q,
            data_transacao::DATE dia, (ano_mes_pag||'-01')::DATE pago,
            area_m2 area, preco_m2 preco, preco_m2*fator corrigido, valor_transacao*fator/area_m2 referencia,
            ({escala}) IS TRUE AS suspeita, numero > 0 AND numero<>99999 AND logradouro IS NOT NULL AS endereco
        FROM read_parquet($arquivos, union_by_name=true)
        JOIN (SELECT unnest($meses) mes, unnest($indices) fator) i ON strftime(data_transacao,'%Y-%m')=i.mes
        WHERE mercado_ok AND segmento='apt_condominio' AND preco_m2>0 AND sql IS NOT NULL
          AND data_transacao < $fim
    """, {"fim": FIM.date(), "arquivos": arquivos,
          "meses": list(fatores), "indices": list(fatores.values())})
    # Same distance approximation as the server. Grid limits the candidate block pairs.
    db.execute("""
        CREATE TEMP TABLE viz AS
        WITH g AS (
          SELECT sq::INT q, lat::DOUBLE y, lon::DOUBLE x,
              floor(lat*100) gy, floor(lon*100) gx
          FROM read_parquet(?) WHERE sq::INT IN (SELECT q FROM vendas) AND lat IS NOT NULL
        ), offsets AS (
          SELECT g.*, gx+i ix, gy+j iy FROM g CROSS JOIN range(-1,2) a(i) CROSS JOIN range(-1,2) b(j)
        )
        SELECT a.q origem, b.q destino,
            pow((a.y-b.y)*110574,2)+pow((a.x-b.x)*111320*cos(radians(a.y)),2) d2
        FROM offsets a JOIN g b ON a.ix=b.gx AND a.iy=b.gy WHERE d2<=490000
    """, [str(ROOT / "geo/quadras_geo.parquet")])


def mes(db, corte, fator):
    db.execute("CREATE OR REPLACE TEMP TABLE alvos AS SELECT * FROM vendas WHERE endereco AND dia>=? AND dia<?",
               [corte.date(), (corte + pd.DateOffset(months=1)).date()])
    # Recalculate the fiscal-block reference using only transactions and payments before the cutoff.
    db.execute("""
        CREATE OR REPLACE TEMP TABLE historico AS
        WITH refs AS (
            SELECT q, median(referencia) med FROM vendas
            WHERE pago<$c AND dia<$c GROUP BY q HAVING count(*)>=5
        )
        SELECT v.*, date_diff('month', dia, $c) idade, corrigido/$f valor
        FROM vendas v LEFT JOIN refs USING(q)
        WHERE pago<$c AND dia<$c AND dia >= $c - INTERVAL 36 MONTH
          AND (med IS NULL OR referencia/med BETWEEN 1.0/3 AND 3)
    """, {"c": corte.date(), "f": fator})
    recursos = []
    for j in JANELAS:
        for tol in (10, 25):
            cond = f"idade<={j} AND abs(b.area-a.area)<=a.area*{tol}/100 AND a.q=b.q"
            for campo, prefixo in [("count(*)", "n"), ("median(b.preco)", "p"), ("median(b.valor)", "r")]:
                recursos.append(f"{campo} FILTER ({cond}) AS {prefixo}{j}_{tol}")
    return db.sql(f"""
        WITH predios AS (
          SELECT a.id, count(b.valor) FILTER (abs(b.area-a.area)<=a.area*.25) n_sim,
            median(b.valor) FILTER (abs(b.area-a.area)<=a.area*.25) sim,
            count(b.valor) n_predio, median(b.valor) geral, {','.join(recursos)}
          FROM alvos a LEFT JOIN historico b ON a.predio=b.predio AND a.unidade<>b.unidade GROUP BY a.id
        ), entorno AS (
          SELECT a.id, count(*) FILTER (d2<=90000) n300, median(b.valor) FILTER (d2<=90000) m300,
            count(*) n700, median(b.valor) m700,
            count(*) FILTER (d2<=90000 AND b.predio<>a.predio) fora300,
            median(b.valor) FILTER (d2<=90000 AND b.predio<>a.predio) v300,
            count(*) FILTER (b.predio<>a.predio) fora700,
            median(b.valor) FILTER (b.predio<>a.predio) v700
          FROM alvos a JOIN viz ON a.q=origem
          JOIN historico b ON destino=b.q AND b.area BETWEEN a.area*.75 AND a.area*1.25 AND a.unidade<>b.unidade
          GROUP BY a.id
        )
        SELECT a.dia, a.predio, a.preco, p.* EXCLUDE(id),
          CASE WHEN n_sim>=5 THEN sim WHEN n_predio>=5 THEN geral WHEN n300>=5 THEN m300 WHEN n700>=5 THEN m700 END atual,
          CASE WHEN fora300>=5 THEN v300 WHEN fora700>=5 THEN v700 END vizinhos
        FROM alvos a JOIN predios p USING(id) LEFT JOIN entorno USING(id)
    """).df()


def gerar():
    fatores = json.loads((PASTA / "ipca.json").read_text())["factors"]
    with duckdb.connect(config={"threads": 3}) as db:
        preparar(db, fatores)
        # Join target blocks to the grid first, then to historical transactions.
        db.execute("SET disabled_optimizers='join_order,build_side_probe_side'")
        partes = []
        for corte in pd.date_range(INICIO, FIM - pd.DateOffset(months=1), freq="MS"):
            anterior = (corte - pd.DateOffset(months=1)).strftime("%Y-%m")
            partes.append(mes(db, corte, fatores[anterior]))
            if corte.month == 1:
                print(corte.year, flush=True)
    return pd.concat(partes, ignore_index=True)


def estimar(df, janela, tol, tipo, k):
    n = df[f"n{janela}_{tol}"]
    predio = df[f"{tipo}{janela}_{tol}"]
    # Retain the original hierarchy when either side has no usable sample.
    peso = n / (n + k)
    return (peso * predio + (1 - peso) * df.vizinhos).fillna(df.atual)


def metricas(real, estimativa):
    erro = (estimativa / real - 1) * 100
    abs_erro = erro.abs()
    return {"n": erro.count(), "mediana": abs_erro.median(), "media": abs_erro.mean(),
            "p90": abs_erro.quantile(.9), "vies": erro.median(), "ate_10": 100*(abs_erro.dropna() <= 10).mean()}


def intervalo(g, repeticoes=500):
    """Reamostra endereços inteiros para preservar vendas correlacionadas."""
    rng = np.random.default_rng(SEMENTE)
    predios, indice = np.unique(g.predio.to_numpy(), return_inverse=True)
    err = g[["atual", "sem_peso", "hierarquia"]].div(g.preco, axis=0).sub(1).abs().to_numpy() * 100
    ordem = np.argsort(err, axis=0)
    ordenado = np.take_along_axis(err, ordem, axis=0)
    grupos = indice[ordem]
    diferencas = []
    for _ in range(repeticoes):
        pesos = np.bincount(rng.integers(len(predios), size=len(predios)), minlength=len(predios))
        cumulativo = pesos[grupos].cumsum(axis=0)
        centro = cumulativo[-1, 0] // 2
        pos = [np.searchsorted(cumulativo[:, j], centro, side="right") for j in range(3)]
        med = ordenado[pos, np.arange(3)]
        diferencas.append(med[:2] - med[2])
    return np.percentile(diferencas, [2.5, 97.5], axis=0)


def avaliar(df):
    treino = df[df.dia.dt.year < 2025]
    teste = df[df.dia.dt.year >= 2025].copy()
    resultados = []
    for janela in JANELAS:
        for tol in (10, 25):
            for tipo in ("p", "r"):
                for k in PESOS:
                    parametros = (janela, tol, tipo, k)
                    estimativa = estimar(treino, *parametros)
                    m = metricas(treino.preco, estimativa.where(treino.atual.notna()))
                    resultados.append(dict(janela=janela, tolerancia=tol, preco=tipo, k=k, **m))
    grade = pd.DataFrame(resultados).sort_values("mediana")
    grade.to_csv(OUT / "hierarquia_treino.csv", index=False)
    print("Treino",len(treino), metricas(treino.preco, treino.atual))
    print(grade.head(6).round(3).to_string(index=False))
    print(grade[grade.k == 0].head(3).round(3).to_string(index=False))
    def melhor(g):
        return next(g[["janela","tolerancia","preco","k"]].itertuples(index=False, name=None))
    pars = melhor(grade[grade.k > 0])
    teste["hierarquia"] = estimar(teste, *pars)
    teste["sem_peso"] = estimar(teste, *melhor(grade[grade.k == 0]))
    teste["seis_meses"] = teste.p6_10
    print("Teste",len(teste),"prédios",teste.predio.nunique())
    for col in ("atual","vizinhos","seis_meses","sem_peso","hierarquia"):
        print(col,metricas(teste.preco,teste[col]))
    teste["n"] = teste[f"n{pars[0]}_{pars[1]}"]
    comum = teste[teste.atual.notna() & teste.hierarquia.notna()].copy()
    comum["faixa"] = pd.cut(comum.n, [-1,0,1,2,4,9,19,np.inf],labels=["0","1","2","3-4","5-9","10-19","20+"])
    poucos = comum[comum.n.between(1, 4)]
    muitos = comum[comum.n >= 5]
    print("IC 95% do ganho em pontos percentuais vs atual e sem peso, por endereço")
    for nome, g in [("todos", comum), ("1-4", poucos), ("5+", muitos)]:
        print(nome, intervalo(g).round(3))
    linhas = []
    for nome,g in [("todos",comum),("1-4", poucos),("5+", muitos),("com_6m",comum[comum.seis_meses.notna()]),
                   ("mistura",comum[(comum.n>0)&comum.vizinhos.notna()]),
                   *comum.groupby("faixa",observed=True), *comum.groupby(comum.dia.dt.to_period("Q"))]:
        for col in ["atual","sem_peso","hierarquia"] + (["seis_meses"] if nome=="com_6m" else []):
            linhas.append({"grupo":str(nome),"modelo":col,**metricas(g.preco,g[col])})
    resumo = pd.DataFrame(linhas)
    resumo.to_csv(OUT / "hierarquia_teste.csv", index=False)
    print(resumo.round(3).to_string(index=False))


def executar(gerador, nome):
    import argparse
    import hashlib
    global PASTA, OUT, INICIO, FIM, SEMENTE, ROOT
    p = argparse.ArgumentParser()
    p.add_argument('--dados', type=Path, default=PASTA)
    p.add_argument('--saida', type=Path, required=True)
    p.add_argument('--inicio', default='2022-01-01')
    p.add_argument('--fim', default='2026-10-01', help='exclusivo')
    p.add_argument('--semente', type=int, default=42)
    p.add_argument('--reusar', action='store_true')
    args = p.parse_args()
    PASTA = args.dados.resolve()
    ROOT = PASTA.parent
    INICIO, FIM = map(pd.Timestamp, (args.inicio,args.fim))
    SEMENTE = args.semente
    edicao = json.loads((PASTA/'manifest.json').read_text())['generated']
    h = hashlib.sha256(duckdb.__version__.encode())
    if nome != 'original':
        h.update((Path(__file__).resolve().parents[1]/'ref/avaliacao/estatisticas.sql').read_bytes())
    for arq in [*sorted(PASTA.glob('itbi_*.parquet')), PASTA/'manifest.json', PASTA/'ipca.json',
                ROOT/'geo/quadras_geo.parquet',Path(__file__),Path(gerador.__code__.co_filename)]:
        h.update(arq.read_bytes())
    OUT = args.saida / f'{nome}-{edicao[:10]}-{INICIO.date()}-{FIM.date()}-{SEMENTE}-{h.hexdigest()[:12]}'
    OUT.mkdir(parents=True, exist_ok=True)
    print(OUT, flush=True)
    path = OUT/'previsoes.parquet'
    if args.reusar and path.exists():
        return duckdb.read_parquet(str(path)).df()
    df = gerador()
    duckdb.from_df(df).write_parquet(str(path))
    return df


if __name__ == "__main__":
    avaliar(executar(gerar,'original'))
