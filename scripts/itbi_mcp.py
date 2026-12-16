"""Servidor MCP de consulta às transações imobiliárias do ITBI de São Paulo."""

import argparse
import json
import math
import os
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
Mes = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Grupo = Literal["total", "ano", "trimestre", "mes", "distrito", "segmento", "faixa_area"]
Cep = Annotated[str, StringConstraints(pattern=r"^[0-9]{5}-?[0-9]{3}$")]
Numero = Annotated[int, Field(ge=0)]
Area = Annotated[float, Field(ge=0, allow_inf_nan=False)]
CORTES_AREA = [40, 60, 90, 120, 200]


@dataclass(frozen=True)
class Limites:
    """Teto de recursos por consulta, para que um servidor público não seja derrubado por um pedido."""
    consultas_simultaneas: int = 4
    tempo_limite_s: float = 20
    memoria: str = "1GB"
    threads: int = 2
    max_grupos: int = 5000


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


def criar_servidor(data_dir: Path, limites: Limites = Limites()):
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

    geo = str(ROOT / "geo" / "quadras_geo.parquet")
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

    origem = """
        FROM read_parquet($arquivos, union_by_name=true) t
        LEFT JOIN read_parquet($geo) g ON g.sq = substr(lpad(t.sql, 11, '0'), 1, 6)
    """
    rua_parcial = "contains(lower(strip_accents(logradouro)), lower(strip_accents($rua)))"

    vagas = threading.BoundedSemaphore(limites.consultas_simultaneas)

    @contextmanager
    def conectar():
        if not vagas.acquire(timeout=limites.tempo_limite_s):
            raise ToolError("Servidor ocupado com outras consultas. Tente novamente em instantes.")
        try:
            with duckdb.connect(config={"memory_limit": limites.memoria, "threads": limites.threads}) as db:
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
        criterios = ["g.lat IS NOT NULL", "g.lon IS NOT NULL"]
        local = {"arquivos": arquivos, "geo": geo}
        for nome, valor, sql in [
            ("rua", centro.logradouro, rua_parcial), ("numero", centro.numero, "numero = $numero"),
            ("cep", centro.cep, "cep = replace($cep, '-', '')"), ("sq", centro.quadra, "g.sq = $sq"),
        ]:
            if valor is not None:
                local[nome] = valor
                criterios.append(sql)
        # A selected block alone identifies its centroid, independently of street aliases.
        rua = "NULL::VARCHAR" if centro.quadra and not centro.logradouro else "logradouro"
        return linhas(db.execute(f"""
            SELECT DISTINCT {rua} AS rua, sq AS quadra, lat, lon {origem}
            WHERE {' AND '.join(criterios)} ORDER BY 1, 2 LIMIT 51
        """, local))

    def consultar(projecao, filtros, sufixo="", extras=None):
        resposta = {**contexto, "filtros": filtros.model_dump(exclude_none=True)}
        mes = ("ano_mes_pag" if filtros.referencia == "pagamento"
               else "strftime(data_transacao, '%Y-%m')")
        parametros = {"arquivos": arquivos, "geo": geo}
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
                distancia = "sqrt(pow((g.lat - $lat) * 110574, 2) + pow((g.lon - $lon) * $escala, 2))"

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
                            ON strftime(t.data_transacao, '%Y-%m') = i.ym"""
                parametros.update(meses=list(ipca["factors"]), fatores=list(ipca["factors"].values()))
                fator = "i.fator"
                resposta.update(unidade="DTI paga, valores em reais corrigidos pelo IPCA", base_ipca=ipca["base"])
            registros = linhas(db.execute(f"""
                WITH base AS (
                    SELECT t.*, g.distrito, {mes} AS periodo, {distancia} AS distancia_m,
                           valor_transacao * {fator} AS valor, preco_m2 * {fator} AS m2
                    {origem} {indice}
                )
                SELECT {projecao} FROM base WHERE {' AND '.join(condicoes)} {sufixo}
            """, {**parametros, **(extras or {})}))
            return {**resposta, "resultados": registros}

    servidor = MCPServer("ITBI São Paulo", instructions=(
        "Consulte descrever_base para cobertura e códigos. Cite a fonte, o período, a referência "
        "temporal e a amostra. Os meses recentes podem estar incompletos pelo atraso no pagamento. "
        "Para moradores, liste as últimas compras e vendas no endereço exato. Para estimar uma faixa, "
        "confirme a área construída do IPTU e compare vendas integrais de apartamentos semelhantes no prédio."
    ))

    @servidor.tool()
    def descrever_base() -> dict[str, Any]:
        """Informa fonte, cobertura por ano de pagamento, distritos, segmentos e critérios de preço."""
        with conectar() as db:
            distritos = db.execute(
                "SELECT DISTINCT distrito FROM read_parquet(?) WHERE distrito IS NOT NULL ORDER BY 1",
                [geo],
            ).fetchall()
            segmentos = db.execute(
                "SELECT DISTINCT segmento FROM read_parquet(?, union_by_name=true) "
                "WHERE segmento IS NOT NULL ORDER BY 1", [arquivos],
            ).fetchall()
        return {
            **contexto,
            "dtis_por_ano_pagamento": {str(p["year"]): p["rows"] for p in manifest["years"]},
            "distritos": [d for d, in distritos],
            "segmentos": [s for s, in segmentos],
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
        return {**resposta, "ha_mais": mais, "registros": registros[:limite],
                "proximo_deslocamento": deslocamento + limite if mais else None}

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
            "separadamente. Se o prédio não tiver registros, confirme a grafia cadastral e o número. "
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
    parser.add_argument("--memoria-consulta", default=padrao.memoria, help="memory_limit do DuckDB por consulta.")
    parser.add_argument("--threads-consulta", type=int, default=padrao.threads)
    args = parser.parse_args()
    limites = Limites(args.consultas_simultaneas, args.tempo_limite, args.memoria_consulta, args.threads_consulta)
    try:
        server = criar_servidor(args.data_dir, limites)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"Base ITBI indisponível: {exc}\n")
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        # Every tool is a pure query over the edition baked at startup, so requests need no session:
        # any instance can answer any call, and plain JSON responses pass through proxies unchanged.
        server.run(transport="streamable-http", host=args.host, port=args.port,
                   stateless_http=True, json_response=True)
