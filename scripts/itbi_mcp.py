"""Servidor MCP de consulta às transações imobiliárias do ITBI de São Paulo."""

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
import unicodedata
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

import duckdb
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ROOT = Path(__file__).resolve().parents[1]
FONTE = "https://prefeitura.sp.gov.br/web/fazenda/w/acesso_a_informacao/31501"
URL_PUBLICA = "https://re.cernum.ia.br"
VERSAO_BANCO = 1
Mes = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Grupo = Literal["total", "ano", "trimestre", "mes", "distrito", "segmento", "faixa_area"]
Cep = Annotated[str, StringConstraints(pattern=r"^[0-9]{5}-?[0-9]{3}$")]
Numero = Annotated[int, Field(ge=0)]
Area = Annotated[float, Field(ge=0, allow_inf_nan=False)]
CORTES_AREA = [40, 60, 90, 120, 200]


@dataclass(frozen=True)
class Limites:
    """Teto de recursos, para que um servidor público não seja derrubado por um pedido."""
    consultas_simultaneas: int = 4
    tempo_limite_s: float = 20
    memoria: str = "1GB"  # memory_limit do DuckDB, compartilhado pelas consultas
    threads: int = 2  # threads do DuckDB, compartilhadas pelas consultas
    max_grupos: int = 5000


# Palavra completa → abreviação usada nos logradouros da Prefeitura (a mesma tabela do Explorer).
ABREVIACOES = {
    "RUA": "R", "AVENIDA": "AV", "TRAVESSA": "TV", "PRACA": "PC", "ALAMEDA": "AL", "ESTRADA": "ES",
    "LARGO": "LG", "PASSAGEM": "PS", "PARQUE": "PQ", "VIADUTO": "VD",
    "DOUTOR": "DR", "DOUTORA": "DRA", "PROFESSOR": "PROF", "PROFESSORA": "PROFA", "PADRE": "PDE",
    "CORONEL": "CEL", "ENGENHEIRO": "ENG", "SANTA": "STA", "SANTO": "STO", "SAO": "S",
    "GENERAL": "GAL", "CAPITAO": "CAP", "SOLDADO": "SOLD", "MINISTRO": "MIN", "MONSENHOR": "MONS",
    "VISCONDE": "VISC", "TENENTE": "TTE", "SARGENTO": "SARG", "MAJOR": "MAJ", "MARECHAL": "MAL",
    "BRIGADEIRO": "BRIG", "SENADOR": "SEN", "ALMIRANTE": "ALM", "CONSELHEIRO": "CONS",
    "MARQUES": "MARQ", "EMBAIXADOR": "EMB", "DEPUTADO": "DEP", "PRESIDENTE": "PRES",
    "COMANDANTE": "COMTE", "ARQUITETO": "ARQ", "JORNALISTA": "JORN", "GOVERNADOR": "GOV",
    "VEREADOR": "VER", "CARDEAL": "CARD", "PREFEITO": "PREF",
}
SINONIMOS = {"QUATORZE": ["CATORZE"], "CATORZE": ["QUATORZE"]}
CONECTIVOS = {"DE", "DA", "DO", "DOS", "DAS", "E"}
TIPOS_LOGRADOURO = {"R", "AV", "TV", "PC", "AL", "ES", "LG", "PS", "PQ", "VD", "VP", "RP", "VE", "VIA"}
TIPOS_LOGRADOURO |= {k for k, v in ABREVIACOES.items() if v in TIPOS_LOGRADOURO}
UNIDADES = ["ZERO", "UM", "DOIS", "TRES", "QUATRO", "CINCO", "SEIS", "SETE", "OITO", "NOVE", "DEZ", "ONZE",
            "DOZE", "TREZE", "QUATORZE", "QUINZE", "DEZESSEIS", "DEZESSETE", "DEZOITO", "DEZENOVE"]
DEZENAS = ["", "", "VINTE", "TRINTA", "QUARENTA", "CINQUENTA", "SESSENTA", "SETENTA", "OITENTA", "NOVENTA"]
CENTENAS = ["", "CENTO", "DUZENTOS", "TREZENTOS", "QUATROCENTOS", "QUINHENTOS", "SEISCENTOS", "SETECENTOS",
            "OITOCENTOS", "NOVECENTOS"]


def por_extenso(n: int) -> list[str]:
    """Palavras de um número de 0 a 9999, sem o conectivo "e" (que a busca descarta)."""
    if n < 20:
        return [UNIDADES[n]]
    if n < 100:
        d, u = divmod(n, 10)
        return [DEZENAS[d]] + (por_extenso(u) if u else [])
    if n == 100:
        return ["CEM"]
    if n < 1000:
        c, r = divmod(n, 100)
        return [CENTENAS[c]] + (por_extenso(r) if r else [])
    m, r = divmod(n, 1000)
    return ([] if m == 1 else por_extenso(m)) + ["MIL"] + (por_extenso(r) if r else [])


def palavras_logradouro(texto: str) -> list[str]:
    """Normaliza como nos registros: maiúsculas sem acento, só letras e dígitos, sem conectivos."""
    texto = re.sub(r"\b1\s*[º°ºo]\b", " PRIMEIRO ", texto, flags=re.IGNORECASE)
    texto = unicodedata.normalize("NFD", texto).encode("ascii", "ignore").decode().upper()
    texto = re.sub(r"[^A-Z0-9]+", " ", texto).replace("NOSSA SENHORA", "NSRA")
    return [p for p in texto.split() if p not in CONECTIVOS]


def grafias(palavra: str) -> list[str]:
    return [palavra, *([ABREVIACOES[palavra]] if palavra in ABREVIACOES else []), *SINONIMOS.get(palavra, [])]


def variantes_logradouro(texto: str, sem_tipo: bool = False) -> list[list[list[str]]]:
    """Cada variante é uma lista de termos; cada termo, as grafias aceitas. Números ganham uma
    variante por extenso ("25 de janeiro" → VINTE CINCO JANEIRO), como os registros os escrevem."""
    palavras = palavras_logradouro(texto)
    if sem_tipo and len(palavras) > 1 and palavras[0] in TIPOS_LOGRADOURO:
        palavras = palavras[1:]
    variantes = [[grafias(p) for p in palavras]]
    if any(p.isdigit() and int(p) < 10000 for p in palavras):
        extenso = []
        for p in palavras:
            if p.isdigit() and int(p) == 1:
                extenso.append(["UM", "PRIMEIRO", "1"])
            elif p.isdigit() and int(p) < 10000:
                extenso.extend(grafias(w) for w in por_extenso(int(p)))
            else:
                extenso.append(grafias(p))
        variantes.append(extenso)
    return [v for v in variantes if v]


class Predio(BaseModel):
    model_config = ConfigDict(extra="forbid")
    logradouro: Texto = Field(description="Nome completo como consta nos registros.")
    numero: Numero


class Centro(BaseModel):
    model_config = ConfigDict(extra="forbid")
    logradouro: Texto | None = Field(None, description="Trecho do nome da rua para localizar a quadra.")
    numero: Numero | None = None
    cep: Cep | None = None
    quadra: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")] | None = None

    @model_validator(mode="after")
    def validar_local(self):
        if not (self.logradouro or self.cep or self.quadra):
            raise ValueError("Informe logradouro, CEP ou quadra para localizar o centro.")
        return self


class Filtros(BaseModel):
    model_config = ConfigDict(extra="forbid")

    referencia: Literal["transacao", "pagamento"] = "transacao"
    de: Mes | None = Field(None, description="Primeiro mês, inclusive (AAAA-MM).")
    ate: Mes | None = Field(None, description="Último mês, inclusive (AAAA-MM).")
    distrito: Texto | None = Field(None, description="Distrito oficial do GeoSampa, nome exato.")
    segmento: Texto | None = Field(None, description="Segmento de uso do imóvel, como apt_condominio.")
    logradouro: Texto | None = Field(None, description="Trecho literal do nome da rua.")
    numero: Annotated[int, Field(ge=0)] | None = None
    predio: Predio | None = None
    cep: Cep | None = None
    area_min_m2: Area | None = Field(None, description="Área IPTU mínima, inclusive.")
    area_max_m2: Area | None = Field(None, description="Área IPTU máxima, inclusive.")
    centro: Centro | None = None
    raio_m: Annotated[int, Field(ge=1, le=2000)] | None = None
    moeda: Literal["nominal", "ipca"] = "nominal"
    somente_compra_venda: bool = Field(False, description="Seleciona DTIs cuja natureza é compra e venda.")
    somente_mercado: bool = Field(False, description="Compra e venda integral com preço/m² válido.")

    @model_validator(mode="after")
    def validar_periodo(self):
        if self.de and self.ate and self.de > self.ate:
            raise ValueError("O mês inicial deve ser anterior ou igual ao final.")
        if self.area_min_m2 is not None and self.area_max_m2 is not None and self.area_min_m2 > self.area_max_m2:
            raise ValueError("A área mínima deve ser menor ou igual à máxima.")
        if (self.centro is None) != (self.raio_m is None):
            raise ValueError("Informe centro e raio_m juntos.")
        return self


def linhas(cursor):
    nomes = [col[0] for col in cursor.description]
    return [dict(zip(nomes, row)) for row in cursor.fetchall()]


def assinatura_edicao(manifest: dict, geo: Path) -> str:
    return json.dumps({"versao": VERSAO_BANCO, "edicao": manifest["generated"], "geo": geo.stat().st_size,
                       "anos": [[p["file"], p["bytes"]] for p in manifest["years"]]}, sort_keys=True)


def banco_valido(caminho: Path, assinatura: str) -> bool:
    if not caminho.is_file():
        return False
    try:
        with duckdb.connect(str(caminho), read_only=True) as db:
            return db.execute("SELECT assinatura FROM meta").fetchone()[0] == assinatura
    except duckdb.Error:
        return False


def preparar_banco(data_dir: Path, manifest: dict, arquivos: list[str], geo: Path) -> Path:
    """Monta (uma vez por edição) um banco DuckDB com a junção geográfica e as tabelas de ruas.

    Ler o banco comprimido é bem mais rápido que reler os Parquet e refazer a junção a cada consulta,
    e o cache de páginas do DuckDB fica dentro do memory_limit. Na imagem, o build já deixa o banco pronto.
    """
    assinatura = assinatura_edicao(manifest, geo)
    temporario = Path(tempfile.gettempdir()) / f"itbi-{hashlib.sha256(assinatura.encode()).hexdigest()[:12]}.duckdb"
    for caminho in (data_dir / "itbi.duckdb", temporario):
        if banco_valido(caminho, assinatura):
            return caminho
    destino = data_dir / "itbi.duckdb" if os.access(data_dir, os.W_OK) else temporario
    parcial = destino.with_name(destino.name + ".parcial")
    for resto in (parcial, parcial.with_name(parcial.name + ".wal")):
        resto.unlink(missing_ok=True)
    with duckdb.connect(str(parcial)) as db:
        db.execute("""
            CREATE TABLE itbi AS
            SELECT t.sql, t.logradouro, t.numero, t.complemento, t.cep, t.natureza, t.valor_transacao,
                   t.data_transacao, strftime(t.data_transacao, '%Y-%m') AS mes_transacao, t.ano_mes_pag,
                   t.is_compra_venda, t.segmento, t.area_m2, t.preco_m2, t.mercado_ok,
                   g.sq, g.distrito, g.lat, g.lon
            FROM read_parquet($arquivos, union_by_name=true) t
            LEFT JOIN read_parquet($geo) g ON g.sq = substr(lpad(t.sql, 11, '0'), 1, 6)
            ORDER BY mes_transacao
        """, {"arquivos": arquivos, "geo": str(geo)})
        db.execute("""
            CREATE TABLE ruas AS
            SELECT logradouro, count(*) AS transacoes,
                   list_sort(list_distinct(list(distrito))) AS distritos,
                   list_sort(list_distinct(list(cep))) AS ceps,
                   min(numero)::BIGINT AS numero_min, max(numero)::BIGINT AS numero_max
            FROM itbi WHERE logradouro IS NOT NULL GROUP BY 1
        """)
        db.execute(f"""
            CREATE TABLE rua_palavras AS
            SELECT DISTINCT logradouro, w FROM (
                SELECT logradouro, unnest(string_split(trim(regexp_replace(
                    upper(strip_accents(logradouro)), '[^A-Z0-9]+', ' ', 'g')), ' ')) AS w
                FROM ruas)
            WHERE w <> '' AND w NOT IN ({', '.join(f"'{c}'" for c in sorted(CONECTIVOS))})
        """)
        db.execute("CREATE TABLE meta AS SELECT $assinatura AS assinatura", {"assinatura": assinatura})
        db.execute("CHECKPOINT")
    os.replace(parcial, destino)
    return destino


def validar_edicao(data_dir: Path):
    manifest_path = data_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"Manifesto ausente em {data_dir}. Execute scripts/download_explorer.py.")
    manifest = json.loads(manifest_path.read_text())
    arquivos = []
    anos = []
    for part in manifest["years"]:
        ano = int(part["year"])
        caminho = data_dir / f"itbi_{ano:04d}.parquet"
        if part["file"] != caminho.name or ano in anos:
            raise ValueError(f"Partição inválida para {ano} no manifesto.")
        if not caminho.is_file() or caminho.stat().st_size != part["bytes"]:
            raise ValueError(f"Partição ausente ou incompleta: {caminho.name}")
        arquivos.append(str(caminho.resolve()))
        anos.append(ano)
    if not anos:
        raise ValueError("O manifesto não contém anos de pagamento.")
    return manifest, arquivos, anos


def criar_servidor(data_dir: Path, limites: Limites = Limites(), url_publica: str = URL_PUBLICA):
    manifest, arquivos, anos = validar_edicao(data_dir)
    geo = ROOT / "geo" / "quadras_geo.parquet"
    banco = duckdb.connect(str(preparar_banco(data_dir, manifest, arquivos, geo)), read_only=True,
                           config={"memory_limit": limites.memoria, "threads": limites.threads,
                                   # The image's data folder is read-only for the server user.
                                   "temp_directory": str(Path(tempfile.gettempdir()) / "itbi-duckdb")})
    with banco.cursor() as db:
        colunas_brutas = dict(db.execute("SELECT column_name, column_type FROM (DESCRIBE SELECT * FROM "
                                         "read_parquet($a, union_by_name=true))", {"a": arquivos}).fetchall())
        distritos_oficiais = [d for d, in db.execute(
            "SELECT DISTINCT distrito FROM read_parquet($g) WHERE distrito IS NOT NULL ORDER BY 1",
            {"g": str(geo)}).fetchall()]
        segmentos = [s for s, in db.execute(
            "SELECT DISTINCT segmento FROM itbi WHERE segmento IS NOT NULL ORDER BY 1").fetchall()]
    ultimo_pagamento = date.fromisoformat(manifest["max_ano_mes_pag"] + "-01")
    inicio_recente = (ultimo_pagamento - timedelta(days=1)).strftime("%Y-%m")
    contexto = {
        "fonte": FONTE,
        "edicao": manifest["generated"],
        "anos_pagamento_disponiveis": sorted(anos),
        "ultimo_mes_pagamento": manifest["max_ano_mes_pag"],
        "cobertura_recente_sujeita_a_revisao_desde": inicio_recente,
        "ultima_data_transacao": manifest["max_data_transacao"],
        "unidade": "DTI paga, valores declarados em reais nominais",
    }

    ipca = None
    if manifest.get("ipca") and (data_dir / "ipca.json").is_file():
        ipca = json.loads((data_dir / "ipca.json").read_text())
        if ipca["base"] != manifest["ipca"]["base"]:
            raise ValueError("Mês-base do IPCA diverge do manifesto.")

    rua_parcial = "contains(lower(strip_accents(logradouro)), lower(strip_accents($rua)))"

    vagas = threading.BoundedSemaphore(limites.consultas_simultaneas)

    @contextmanager
    def conectar():
        if not vagas.acquire(timeout=limites.tempo_limite_s):
            raise ToolError("Servidor ocupado com outras consultas. Tente novamente em instantes.")
        try:
            # Each cursor is its own connection to the shared read-only database.
            with banco.cursor() as db:
                # interrupt() on an idle connection is a no-op, so a late timer cannot hit the next call.
                relogio = threading.Timer(limites.tempo_limite_s, db.interrupt)
                relogio.start()
                try:
                    yield db
                except duckdb.InterruptException:
                    raise ToolError(f"A consulta excedeu {limites.tempo_limite_s:g} s. "
                                     "Restrinja o período, a área ou o raio.") from None
                except duckdb.OutOfMemoryException:
                    raise ToolError("A consulta excedeu a memória disponível. "
                                     "Restrinja o período, a área ou o raio.") from None
                finally:
                    relogio.cancel()
        finally:
            vagas.release()

    def localizar_centro(db, centro):
        criterios = ["lat IS NOT NULL", "lon IS NOT NULL"]
        local = {}
        for nome, valor, sql in [
            ("rua", centro.logradouro, rua_parcial), ("numero", centro.numero, "numero = $numero"),
            ("cep", centro.cep, "cep = replace($cep, '-', '')"), ("sq", centro.quadra, "sq = $sq"),
        ]:
            if valor is not None:
                local[nome] = valor
                criterios.append(sql)
        # A selected block alone identifies its centroid, independently of street aliases.
        rua = "NULL::VARCHAR" if centro.quadra and not centro.logradouro else "logradouro"
        return linhas(db.execute(f"""
            SELECT DISTINCT {rua} AS rua, sq AS quadra, lat, lon FROM itbi
            WHERE {' AND '.join(criterios)} ORDER BY 1, 2 LIMIT 51
        """, local))

    def consultar(projecao, filtros, sufixo="", extras=None):
        resposta = {**contexto, "filtros": filtros.model_dump(exclude_none=True)}
        mes = "ano_mes_pag" if filtros.referencia == "pagamento" else "mes_transacao"
        parametros = {}
        condicoes = ["TRUE"]
        distancia = "NULL::DOUBLE"
        with conectar() as db:
            if filtros.centro:
                candidatos = localizar_centro(db, filtros.centro)
                if len(candidatos) != 1:
                    return {**resposta, "status": "centro_ambiguo" if candidatos else "centro_ausente",
                            "alternativas": candidatos[:50], "ha_mais": len(candidatos) > 50,
                            "instrucao": "Refine o centro ou escolha centro.quadra e repita a consulta."}
                centro_geo = candidatos[0]
                resposta["centro_resolvido"] = centro_geo
                parametros.update(lat=centro_geo["lat"], lon=centro_geo["lon"],
                                  escala=111320 * math.cos(math.radians(centro_geo["lat"])))
                distancia = "sqrt(pow((lat - $lat) * 110574, 2) + pow((lon - $lon) * $escala, 2))"

            for nome, valor, sql in [
                ("de", filtros.de, "periodo >= $de"), ("ate", filtros.ate, "periodo <= $ate"),
                ("dist", filtros.distrito, "lower(strip_accents(distrito)) = lower(strip_accents($dist))"),
                ("seg", filtros.segmento, "lower(segmento) = lower($seg)"),
                ("rua", filtros.logradouro, rua_parcial), ("numero", filtros.numero, "numero = $numero"),
                ("cep", filtros.cep, "cep = replace($cep, '-', '')"),
                ("amin", filtros.area_min_m2, "area_m2 >= $amin"), ("amax", filtros.area_max_m2, "area_m2 <= $amax"),
                ("raio", filtros.raio_m, "distancia_m <= $raio"),
            ]:
                if valor is not None:
                    condicoes.append(sql)
                    parametros[nome] = valor
            if filtros.predio:
                condicoes.extend(["lower(strip_accents(logradouro)) = lower(strip_accents($predio))", "numero = $num_predio"])
                parametros.update(predio=filtros.predio.logradouro, num_predio=filtros.predio.numero)
            if filtros.somente_compra_venda:
                condicoes.append("is_compra_venda")
            if filtros.somente_mercado:
                condicoes.append("mercado_ok")

            indice = ""
            fator = "1"
            if filtros.moeda == "ipca":
                if not ipca:
                    raise ToolError("Índice IPCA indisponível nesta edição.")
                indice = """LEFT JOIN (SELECT unnest($meses) AS ym, unnest($fatores) AS fator) i
                            ON t.mes_transacao = i.ym"""
                parametros.update(meses=list(ipca["factors"]), fatores=list(ipca["factors"].values()))
                fator = "i.fator"
                resposta.update(unidade="DTI paga, valores em reais corrigidos pelo IPCA", base_ipca=ipca["base"])
            registros = linhas(db.execute(f"""
                WITH base AS (
                    SELECT t.*, {mes} AS periodo, {distancia} AS distancia_m,
                           valor_transacao * {fator} AS valor, preco_m2 * {fator} AS m2
                    FROM itbi t {indice}
                )
                SELECT {projecao} FROM base WHERE {' AND '.join(condicoes)} {sufixo}
            """, {**parametros, **(extras or {})}))
            return {**resposta, "resultados": registros}

    servidor = MCPServer("ITBI São Paulo", instructions=(
        "Consulte descrever_base para cobertura e códigos. Cite a fonte, o período, a referência "
        "temporal e a amostra. Os meses recentes podem estar incompletos pelo atraso no pagamento. "
        "Antes de filtrar por endereço, use buscar_logradouro para obter a grafia cadastral da rua "
        "(por exemplo, 'rua 25 de janeiro' é R VINTE E CINCO DE JANEIRO). "
        "Para moradores, liste as últimas compras e vendas no endereço exato. Para estimar uma faixa, "
        "confirme a área construída do IPTU e compare vendas integrais de apartamentos semelhantes no prédio. "
        "Para análises amplas ou muitos registros, use os arquivos Parquet de descrever_base.arquivos_brutos "
        "em vez de paginar listar_transacoes."
    ))
    url_parquet = url_publica.rstrip("/") + "/parquet/"
    arquivos_brutos = {
        "descricao": "Base completa em Parquet, um arquivo por ano de pagamento, servida como arquivo estático "
                     "(cache de CDN, CORS liberado; cada arquivo é baixado inteiro, até ~4 MB). Use-a para análises amplas "
                     "ou extração em massa.",
        "manifesto": url_parquet + "manifest.json",
        "anos": [{"ano_pagamento": int(p["year"]), "url": url_parquet + p["file"], "bytes": p["bytes"],
                  "dtis": p["rows"]} for p in manifest["years"]],
        "ipca": url_parquet + "ipca.json" if ipca else None,
        "quadras_geo": url_publica.rstrip("/") + "/geo/quadras_geo.parquet",
        "juncao_geo": "quadras_geo.sq = substr(lpad(itbi.sql, 11, '0'), 1, 6) → distrito, subprefeitura, lat, lon",
        "colunas": colunas_brutas,
        "exemplo_duckdb": (
            f"SELECT segmento, count(*), median(preco_m2) FROM read_parquet('{url_parquet}itbi_*.parquet') "
            "WHERE mercado_ok GROUP BY 1  -- no DuckDB, liste as URLs explicitamente: HTTP não aceita curinga"),
    }

    @servidor.tool()
    def descrever_base() -> dict[str, Any]:
        """Informa fonte, cobertura por ano de pagamento, distritos, segmentos e critérios de preço."""
        return {
            **contexto,
            "dtis_por_ano_pagamento": {str(p["year"]): p["rows"] for p in manifest["years"]},
            "distritos": distritos_oficiais,
            "segmentos": segmentos,
            "dimensoes": list(get_args(Grupo)),
            "faixa_area": {"cortes_m2": CORTES_AREA, "convencao": "Limite inferior inclusivo e superior exclusivo."},
            "metricas": ["contagem", "soma do valor", "P25, mediana e P75 do valor e do preço por m²", "amostras válidas"],
            "base_ipca": ipca["base"] if ipca else None,
            "criterios": [
                "IPCA usa o mês da transação. Sem fator, a DTI conta no volume de registros e fica fora das métricas monetárias.",
                "Amostra pequena indica menos de cinco preços por m². Período recente sinaliza os dois últimos meses "
                "de pagamento disponíveis ou negócios a partir desse intervalo, sujeitos a revisão.",
                "O raio usa distância aproximada entre centroides de quadras fiscais e inclui a quadra central.",
                "Cada registro representa uma declaração com ITBI pago. O pagamento pode ocorrer meses após o negócio.",
                "Por padrão entram todas as DTIs processadas. O filtro somente_mercado usa mercado_ok do Explorer.",
                "Por padrão, os valores são nominais e incluem negócios atípicos. O preço/m² usa a área construída do IPTU "
                "(incluindo áreas comuns em condomínios) ou a área do terreno para terrenos.",
                "A mediana por m² considera apenas linhas com preco_m2 válido. Grupos sem informação têm chave nula.",
            ],
            "arquivos_brutos": arquivos_brutos,
        }

    @servidor.tool()
    def resumir_transacoes(filtros: Filtros | None = None, agrupar_por: Grupo = "total",
                           segunda_dimensao: Grupo | None = None) -> dict[str, Any]:
        """Resume DTIs em até duas dimensões. Quartis contínuos usam valores monetários válidos."""
        filtros = filtros or Filtros()
        if segunda_dimensao and (agrupar_por == "total" or segunda_dimensao in ("total", agrupar_por)):
            raise ToolError("Escolha duas dimensões distintas para o cruzamento.")
        faixas = "CASE WHEN area_m2 IS NULL THEN NULL "
        inicio = 0
        for corte in CORTES_AREA:
            faixas += f"WHEN area_m2 < {corte} THEN '{inicio}–<{corte}' "
            inicio = corte
        faixas += f"ELSE '{inicio}+' END"
        grupos = {"ano": "left(periodo, 4)", "mes": "periodo", "distrito": "distrito", "segmento": "segmento",
                  "trimestre": "left(periodo, 4) || '-T' || quarter((periodo || '-01')::DATE)", "faixa_area": faixas}
        dimensoes = [g for g in (agrupar_por, segunda_dimensao) if g in grupos]
        colunas = [f"{grupos[g]} AS {nome}" for g, nome in zip(dimensoes, ["grupo", "grupo_2"])]
        metricas = """
            count(*) AS transacoes, count(valor) AS transacoes_com_valor,
            CASE WHEN count(*) = 0 THEN 0 ELSE round(sum(valor), 2) END AS valor_total_brl,
            round(median(valor), 2) AS valor_mediano_brl, count(m2) AS transacoes_com_preco_m2,
            round(median(m2), 2) AS mediana_brl_m2, count(m2) < 5 AS amostra_m2_pequena,
            round(quantile_cont(valor, 0.25), 2) AS p25_valor_brl, round(quantile_cont(valor, 0.75), 2) AS p75_valor_brl,
            round(quantile_cont(m2, 0.25), 2) AS p25_brl_m2, round(quantile_cont(m2, 0.75), 2) AS p75_brl_m2,
            coalesce(bool_or(periodo >= $inicio_recente), false) AS periodo_recente
        """
        ordem = ", ".join(str(i + 1) for i in range(len(colunas)))
        resposta = consultar(", ".join([*colunas, metricas]), filtros,
                             (f"GROUP BY {ordem} ORDER BY {ordem} " if ordem else "") + "LIMIT $max_grupos",
                             {"inicio_recente": inicio_recente, "max_grupos": limites.max_grupos + 1})
        if len(resposta.get("resultados", [])) > limites.max_grupos:
            del resposta["resultados"]
            resposta.update(status="resultado_grande", max_grupos=limites.max_grupos, instrucao=(
                "O agrupamento passa do limite de grupos. Restrinja o período ou o recorte geográfico, "
                "ou use uma dimensão menos detalhada (ano ou trimestre em vez de mês)."))
        return {**resposta, "agrupar_por": agrupar_por, "segunda_dimensao": segunda_dimensao}

    @servidor.tool()
    def listar_transacoes(filtros: Filtros | None = None, limite: Annotated[int, Field(ge=1, le=100)] = 10,
                          deslocamento: Annotated[int, Field(ge=0)] = 0) -> dict[str, Any]:
        """Lista registros recentes. Reutilize proximo_deslocamento com os mesmos filtros para continuar."""
        filtros = filtros or Filtros()
        campos = """
            CAST(data_transacao AS DATE)::VARCHAR AS data_transacao, ano_mes_pag AS mes_pagamento,
            logradouro, numero, complemento, distrito, segmento, natureza,
            valor AS valor_brl, area_m2, m2 AS brl_m2
        """
        if filtros.moeda == "ipca":
            campos += ", valor_transacao AS valor_declarado_brl"
        if filtros.centro:
            campos += ", round(distancia_m, 1) AS distancia_quadra_m"
        resposta = consultar(campos, filtros, """
            ORDER BY periodo DESC NULLS LAST, data_transacao DESC NULLS LAST, sql, logradouro, numero,
                     complemento, ano_mes_pag, distrito, segmento, natureza, valor_transacao, area_m2, preco_m2
            LIMIT $limite OFFSET $inicio
        """, {"limite": limite + 1, "inicio": deslocamento})
        if "resultados" not in resposta:
            return resposta
        registros = resposta.pop("resultados")
        mais = len(registros) > limite
        resposta.update(ha_mais=mais, registros=registros[:limite],
                        proximo_deslocamento=deslocamento + limite if mais else None)
        if not registros and (filtros.logradouro or filtros.predio):
            resposta["dica"] = "Nenhum registro. Confirme a grafia cadastral da rua com buscar_logradouro."
        elif mais and deslocamento + limite >= 300:
            resposta["dica"] = ("Para muitos registros, leia os arquivos Parquet indicados em "
                                "descrever_base.arquivos_brutos em vez de paginar.")
        return resposta

    @servidor.tool()
    def buscar_logradouro(texto: Texto | None = None, numero: Numero | None = None, cep: Cep | None = None,
                          distrito: Texto | None = None,
                          limite: Annotated[int, Field(ge=1, le=20)] = 10) -> dict[str, Any]:
        """Encontra a grafia cadastral de uma rua a partir do que a pessoa digitou.

        Tolera acentos, abreviações (Rua/R, Avenida/AV, Doutor/DR), números escritos com algarismos
        ("rua 25 de janeiro" → R VINTE E CINCO DE JANEIRO), erros de digitação e tipo de logradouro trocado.
        Passe o número do prédio em `numero` (não dentro do texto) para priorizar as ruas com negócios nesse
        número, e `cep` ou `distrito` para desambiguar. Só com `cep`, lista as ruas desse CEP. Use o
        `logradouro` devolvido em filtros.predio (com o número) ou em filtros.logradouro. A mesma rua pode
        ter mais de uma grafia nos registros (AV BRIG FARIA LIMA e AV BRIGADEIRO FARIA LIMA): considere todas
        as que forem a mesma via.
        """
        if not texto and not cep:
            raise ToolError("Informe o texto da rua ou um CEP.")
        parametros: dict[str, Any] = {"limite": limite}
        restricoes = []
        if cep:
            parametros["cep"] = cep.replace("-", "")
            restricoes.append("list_contains(r.ceps, $cep)")
        if distrito:
            parametros["distrito"] = distrito
            restricoes.append("list_contains(list_transform(r.distritos, d -> lower(strip_accents(d))), "
                              "lower(strip_accents($distrito)))")
        no_numero = "NULL::BIGINT"
        if numero is not None:
            parametros["numero"] = numero
            no_numero = "(SELECT count(*) FROM itbi i WHERE i.logradouro = r.logradouro AND i.numero = $numero)"

        def termo(grafias_aceitas, modo, params):
            ors = []
            for g in grafias_aceitas:
                nome = f"p{len(params)}"
                params[nome] = g
                if modo == "exato" or g.isdigit() or len(g) <= 2:
                    ors.append(f"w = ${nome}")
                    continue
                ors.append(f"starts_with(w, ${nome})")
                if modo == "aproximado" and len(g) >= 4:
                    k = 2 if len(g) >= 8 else 1
                    ors.append(f"(abs(length(w) - {len(g)}) <= {k} AND damerau_levenshtein(w, ${nome}) <= {k})")
            return "(" + " OR ".join(ors) + ")"

        def todas_as_palavras(variantes, modo, params, nome_completo=False):
            blocos = []
            for termos in variantes:
                sql = " INTERSECT ".join(
                    f"SELECT logradouro FROM rua_palavras WHERE {termo(t, modo, params)}" for t in termos)
                if nome_completo:
                    sql += (" INTERSECT SELECT logradouro FROM rua_palavras GROUP BY 1 "
                            f"HAVING count(*) = {len(termos)}")
                blocos.append(f"({sql})")
            return " UNION ".join(blocos)

        # Progressively looser: exact name → exact words without the street type (the user may say
        # "rua" for an avenue) → word prefixes → typo-tolerant, with and without the type.
        if texto:
            variantes = variantes_logradouro(texto)
            if not variantes:
                raise ToolError("O texto não contém um nome de rua.")
            sem_tipo = variantes_logradouro(texto, sem_tipo=True)
            niveis = [("nome_exato", lambda p: todas_as_palavras(variantes, "exato", p, nome_completo=True))]
            if sem_tipo != variantes:
                niveis.append(("palavras_exatas_sem_tipo", lambda p: todas_as_palavras(sem_tipo, "exato", p)))
            niveis += [("contem_as_palavras", lambda p: todas_as_palavras(variantes, "prefixo", p)),
                       ("aproximado", lambda p: todas_as_palavras(variantes, "aproximado", p))]
            if sem_tipo != variantes:
                niveis.append(("aproximado_sem_tipo", lambda p: todas_as_palavras(sem_tipo, "aproximado", p)))
        else:
            niveis = [("ruas_do_cep", lambda p: "SELECT logradouro FROM ruas")]

        with conectar() as db:
            for criterio, montar in niveis:
                params = dict(parametros)
                origem = montar(params)
                candidatos = linhas(db.execute(f"""
                    SELECT r.logradouro, r.transacoes, r.distritos, r.ceps[1:5] AS ceps,
                           len(r.ceps) AS total_ceps, r.numero_min, r.numero_max,
                           {no_numero} AS transacoes_no_numero, count(*) OVER () AS total
                    FROM ruas r JOIN ({origem}) c USING (logradouro)
                    {"WHERE " + " AND ".join(restricoes) if restricoes else ""}
                    ORDER BY transacoes_no_numero DESC NULLS LAST, r.transacoes DESC, r.logradouro
                    LIMIT $limite
                """, params))
                if candidatos:
                    break
        resposta = {"fonte": FONTE, "edicao": contexto["edicao"], "texto": texto, "numero": numero, "cep": cep}
        if not candidatos:
            return {**resposta, "status": "nao_encontrado", "candidatos": [], "instrucao": (
                "Nenhuma rua encontrada. Tente só o nome principal (sem tipo, título ou número), "
                "confira a grafia ou informe o CEP.")}
        total = candidatos[0]["total"]
        for c in candidatos:
            del c["total"]
            if numero is None:
                del c["transacoes_no_numero"]
            else:
                c["filtro_predio"] = {"logradouro": c["logradouro"], "numero": numero}
        return {**resposta, "criterio": criterio, "total_encontrado": total, "ha_mais": total > len(candidatos),
                "candidatos": candidatos}

    @servidor.prompt()
    def meu_apartamento(logradouro: Texto, numero: Numero,
                        area_iptu_m2: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None) -> str:
        """Mostra as últimas vendas do prédio e uma faixa indicativa para o apartamento do morador."""
        predio = Predio(logradouro=logradouro, numero=numero)
        historico = listar_transacoes(Filtros(predio=predio, segmento="apt_condominio",
                                              somente_compra_venda=True), limite=5)
        dados = {**contexto, "predio": predio.model_dump(), "ultimas_vendas_nominais": historico["registros"]}
        if area_iptu_m2 is not None:
            # First day of the 24-month window ending in the latest published payment month.
            inicio = ultimo_pagamento.replace(year=ultimo_pagamento.year - 2)
            inicio = (inicio + timedelta(days=32)).replace(day=1)
            filtros = Filtros(predio=predio, segmento="apt_condominio", somente_mercado=True,
                              de=inicio.strftime("%Y-%m"), ate=manifest["max_ano_mes_pag"],
                              area_min_m2=round(area_iptu_m2 * 0.9, 4), area_max_m2=round(area_iptu_m2 * 1.1, 4),
                              moeda="ipca" if ipca else "nominal")
            resumo = resumir_transacoes(filtros)
            amostra, = resumo["resultados"]
            dados.update(comparaveis=resumo, area_iptu_m2=area_iptu_m2)
            if not amostra["amostra_m2_pequena"]:
                dados["referencia_brl"] = {
                    nome: round(amostra[coluna] * area_iptu_m2)
                    for nome, coluna in [("inferior", "p25_brl_m2"), ("central", "mediana_brl_m2"),
                                         ("superior", "p75_brl_m2")]
                }
        return (
            "Responda ao morador em português. Mostre as últimas vendas registradas com data, área e valor "
            "nominal declarado. Se houver referência, apresente a faixa arredondada, a mediana, o mês-base "
            "ou moeda nominal, o período e a amostra. A faixa usa os quartis do preço por m² multiplicados "
            "pela área construída do IPTU. Andar, vista e estado de conservação podem influenciar o preço. "
            "Se faltar área, pergunte pela área construída do IPTU após mostrar o histórico. "
            "Com menos de cinco comparáveis válidos, informe a contagem e ofereça pesquisar o entorno "
            "separadamente. Se o prédio não tiver registros, confirme a grafia cadastral com buscar_logradouro. "
            "Cite a fonte e o último mês de pagamento. Dados da consulta:\n" + json.dumps(dados, ensure_ascii=False)
        )

    @servidor.custom_route("/health", methods=["GET"])
    async def saude(_: Request) -> JSONResponse:
        """Verificação de vida do transporte HTTP, com a edição servida."""
        return JSONResponse({"status": "ok", "edicao": contexto["edicao"],
                             "ultimo_mes_pagamento": contexto["ultimo_mes_pagamento"]})

    return servidor


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "parquet")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio",
                        help="stdio para clientes locais; http serve MCP Streamable HTTP em /mcp.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Interface HTTP. Use 0.0.0.0 em contêineres.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)),
                        help="Porta HTTP (padrão: $PORT ou 8000).")
    padrao = Limites()
    parser.add_argument("--consultas-simultaneas", type=int, default=padrao.consultas_simultaneas)
    parser.add_argument("--tempo-limite", type=float, default=padrao.tempo_limite_s, help="Segundos por consulta.")
    parser.add_argument("--memoria", default=padrao.memoria, help="memory_limit do DuckDB (total).")
    parser.add_argument("--threads", type=int, default=padrao.threads, help="Threads do DuckDB (total).")
    parser.add_argument("--url-publica", default=URL_PUBLICA, help="Onde os arquivos Parquet são servidos.")
    parser.add_argument("--preparar", action="store_true",
                        help="Só monta o banco DuckDB da edição em --data-dir e sai (usado no build da imagem).")
    args = parser.parse_args()
    if args.preparar:
        try:
            manifest, arquivos, _ = validar_edicao(args.data_dir)
            print(preparar_banco(args.data_dir, manifest, arquivos, ROOT / "geo" / "quadras_geo.parquet"))
        except (ValueError, KeyError, OSError) as exc:
            parser.exit(1, f"Base ITBI indisponível: {exc}\n")
        raise SystemExit(0)
    limites = Limites(args.consultas_simultaneas, args.tempo_limite, args.memoria, args.threads)
    try:
        server = criar_servidor(args.data_dir, limites, args.url_publica)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"Base ITBI indisponível: {exc}\n")
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        # Every tool is a pure query over the edition baked at startup, so requests need no session:
        # any instance can answer any call, and plain JSON responses pass through proxies unchanged.
        server.run(transport="streamable-http", host=args.host, port=args.port,
                   stateless_http=True, json_response=True)
