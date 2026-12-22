"""Servidor MCP de consulta às transações imobiliárias do ITBI de São Paulo."""

import argparse
import csv
import functools
import hashlib
import inspect
import io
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
from urllib.parse import urlencode
from typing import Annotated, Any, Literal, get_args

import duckdb
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

ROOT = Path(__file__).resolve().parents[1]
FONTE = "https://prefeitura.sp.gov.br/web/fazenda/w/acesso_a_informacao/31501"
URL_PUBLICA = "https://re.cernum.ia.br"
VERSAO_BANCO = 4
Mes = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Grupo = Literal["total", "ano", "trimestre", "semestre", "mes", "distrito", "segmento", "faixa_area", "faixa_area_painel"]
Cep = Annotated[str, StringConstraints(pattern=r"^[0-9]{5}-?[0-9]{3}$")]
Numero = Annotated[int, Field(ge=0)]
Area = Annotated[float, Field(ge=0, allow_inf_nan=False)]
SqlIptu = Annotated[str, StringConstraints(pattern=r"^[0-9.\-]{9,16}$")]
Unidade = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{1,5}[A-Za-z]?$")]
Bloco = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9A-Za-z]{1,3}$")]
CORTES_AREA = [40, 60, 90, 120, 200]
Faixa = Literal[0, 30, 40, 60, 90, 120, 200, 300]
CORTES_PAINEL = list(get_args(Faixa))[1:]
FatorArea = Annotated[float, Field(ge=0.2, le=1, allow_inf_nan=False)]


def faixas_sql(cortes, area="area_m2"):
    casos = [f"CASE WHEN {area} IS NULL THEN NULL"]
    inicio = 0
    for corte in cortes:
        casos.append(f"WHEN {area} < {corte} THEN '{inicio}–<{corte}'")
        inicio = corte
    return " ".join(casos) + f" ELSE '{inicio}+' END"


def selecionar_faixas(faixas, area="area_m2"):
    # Only fixed numeric boundaries enter SQL. Zero denotes the first positive range.
    limites = [0, *CORTES_PAINEL]
    partes = []
    for i, inicio in enumerate(limites):
        if inicio in faixas:
            fim = f" AND {area} < {limites[i+1]}" if i+1 < len(limites) else ""
            partes.append(f"({area} {'> 0' if not inicio else f'>= {inicio}'}{fim})")
    return "(" + " OR ".join(partes) + ")"


# Same bands as scripts/preprocess_itbi.py AREA_BANDS (a test keeps them in sync): R$/m² and
# mercado_ok only exist when the IPTU area falls in the band of the property's segment.
FAIXAS_AREA_SEGMENTO = {
    "sala_condominio": (20, 500), "loja_condominio": (15, 400), "apt_condominio": (20, 600),
    "flat_residencial": (20, 200), "flat_comercial": (20, 200), "garagem_residencial": (8, 50),
    "garagem_escritorio": (8, 50), "residencia": (30, 800), "residencia_coletiva": (30, 800),
    "residencia_mista": (30, 1_000), "predio_escritorio": (50, 2_000), "predio_apt_nao_condo": (50, 2_000),
    "predio_apt_misto": (50, 2_000), "predio_misto_nao_res": (50, 2_000), "loja": (15, 800),
    "loja_residencia": (30, 1_000), "terreno": (150, 50_000), "industria": (200, 40_000),
    "deposito": (40, 20_000), "escola": (150, 40_000), "oficina": (50, 3_500), "hotel": (50, 20_000),
    "default": (20, 600),
}
PRECO_M2_FAIXA = (100, 150_000)
ATIPICO_FATOR, ATIPICO_MIN_N = 3, 5
# Declared value against the Prefeitura's valor venal de referência, on full transfers: the median
# is ~1.15 and 99.9% fall within 0.03–10, so a factor of 10 either way is a slipped decimal place
# or a missing zero far more often than a real price.
ESCALA_FATOR = 10
# Guide fields kept by preprocess_itbi.py since edition 3; older files lack them (NULL here).
CAMPOS_GUIA = {"valor_venal": "BIGINT", "valor_financiado": "BIGINT", "fracao_ideal": "DOUBLE",
               "uso": "INTEGER", "padrao": "INTEGER", "desc_uso": "VARCHAR", "desc_padrao": "VARCHAR"}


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


# Complemento → unit fields. Free text typed at the notary ("AP 132 E 3VGS", "APTO 1103 BL C",
# "TORRE 02 APT 1414"); a heuristic read, kept next to the raw text. Measured on 2021–2026: unit
# number in 99% of apartments, probable floor in 95%, bloco in 14%, parking spaces in 31%.
TIPOS_UNIDADE = [
    ("apartamento", r"APARTAMENTO|APART\w*|APTO|APT|AP|UNIDADE|UNID\w*|UND|UN|STUDIO|ST|COBERTURA|COB|"
                    r"DUPLEX|FLAT|KITNET|KIT"),
    ("sala", r"CONJUNTO|CONJ\w*|CJ|SALA|SL|ESCRITORIO|ESC"),
    ("loja", r"LOJA|LJ"),
    ("casa", r"CASA|CS|SOBRADO|SOB"),
    ("vaga", r"VAGA|VG|BOX|BX|GARAGEM|GAR"),
    ("deposito", r"DEPOSITO|DEP"),
]
_SEM_LETRA_ANTES, _SEM_LETRA_DEPOIS = r"(?<![A-Z0-9])", r"(?![A-Z0-9])"
RE_UNIDADE = re.compile(_SEM_LETRA_ANTES + "(?:" + "|".join(f"(?P<{t}>{p})" for t, p in TIPOS_UNIDADE) + ")"
                        r"\s*(?:N[O0]?\s*)?(?P<num>\d{1,5})(?P<letra>[A-Z])?(?![0-9])")
RE_SO_NUMERO = re.compile(r"^(?P<num>\d{1,5})(?: ?(?P<letra>[A-Z]))?$")
RE_BLOCO = re.compile(_SEM_LETRA_ANTES + r"(?:(?:BLOCO|BLOC|BLC|BL|TORRE|TOR|TR|EDIFICIO|EDIF|ED)(?: |(?=\d))"
                      r"(?P<b>\d{1,3}|[A-Z]{1,2}\d?)|T ?(?P<t>\d{1,2}|[A-H]))" + _SEM_LETRA_DEPOIS)
RE_ANDAR = re.compile(_SEM_LETRA_ANTES + r"(?:(?:ANDAR|AND|AN) ?(?P<a>\d{1,2})|(?P<b>\d{1,2}) ?(?:ANDAR|AND|O AND))"
                      + _SEM_LETRA_DEPOIS)
RE_VAGAS = re.compile(_SEM_LETRA_ANTES + r"(?:(?:E|C|COM) ?)?(?P<n>\d{1,2}) ?(?:VAGAS|VAGA|VGS|VG|V|GARAGENS|GAR)"
                      + _SEM_LETRA_DEPOIS)
RE_UMA_VAGA = re.compile(_SEM_LETRA_ANTES + r"(?:VAGAS?|VGS?|VAG|GARAGEM|GAR|BOX)" + _SEM_LETRA_DEPOIS)


def andar_pelo_numero(numero: str) -> int | None:
    """Andar provável pela numeração usual em São Paulo: 82 → 8, 163 → 16, 905 → 9, 1213 → 12."""
    n = int(numero)
    digitos = len(str(n))
    if digitos == 2:
        andar = n // 10
    elif digitos == 3:
        andar = n // 100 if (n // 10) % 10 == 0 or n // 10 > 45 else n // 10
    elif digitos == 4:
        andar = n // 100
    else:
        return None
    return andar if andar <= 60 else None


def ler_complemento(texto: str | None) -> dict[str, Any]:
    """Tipo e número da unidade, bloco ou torre, vagas e andar provável lidos do complemento."""
    lido = dict.fromkeys(["tipo_unidade", "unidade", "bloco", "vagas", "andar_provavel"])
    if not texto:
        return lido
    t = unicodedata.normalize("NFKD", str(texto).upper()).encode("ascii", "ignore").decode()
    t = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9]+", " ", t)).strip()
    resto = t
    if m := RE_UNIDADE.search(t) or RE_SO_NUMERO.match(t):
        tipo = next((k for k, _ in TIPOS_UNIDADE if m.groupdict().get(k)), None)
        lido.update(tipo_unidade=tipo, unidade=str(int(m["num"])) + (m["letra"] or ""))
        if tipo in (None, "apartamento", "sala"):
            lido["andar_provavel"] = andar_pelo_numero(m["num"])
        resto = f"{t[:m.start()]} {t[m.end():]}"
    if a := RE_ANDAR.search(resto):
        lido["andar_provavel"] = int(a["a"] or a["b"])
    if b := RE_BLOCO.search(resto):
        lido["bloco"] = (b["b"] or b["t"]).lstrip("0") or "0"
    # Parking that comes with the unit; a parking space sold on its own is tipo_unidade='vaga'.
    if lido["unidade"] and lido["tipo_unidade"] in (None, "apartamento", "sala", "casa"):
        if v := RE_VAGAS.search(resto):
            lido["vagas"] = int(v["n"])
        elif RE_UMA_VAGA.search(resto):
            lido["vagas"] = 1
    return lido


Ordem = Literal["recentes", "antigas", "maior_valor", "menor_valor", "maior_brl_m2", "menor_brl_m2",
                "maior_area", "menor_area", "mais_proximas"]
Campo = Literal["data_transacao", "mes_pagamento", "sql", "logradouro", "numero", "complemento", "cep",
                "distrito", "segmento", "natureza", "proporcao_pct", "tipo_financiamento", "valor_brl",
                "valor_declarado_brl", "area_m2", "base_area", "brl_m2", "mercado_ok", "motivos_exclusao",
                "atipico", "razao_mediana_quadra", "suspeita_escala", "razao_valor_venal", "valor_venal_brl",
                "valor_financiado_brl", "fracao_ideal", "uso_iptu", "padrao_iptu", "tipo_unidade", "unidade",
                "bloco", "andar_provavel", "vagas", "distancia_quadra_m"]


class Filtros(BaseModel):
    """Recorte comum a resumir_transacoes e listar_transacoes. Os campos viram argumentos planos das
    ferramentas (sem objetos aninhados nem $ref no esquema)."""
    model_config = ConfigDict(extra="forbid")

    referencia: Literal["transacao", "pagamento"] = Field(
        "transacao", description="Data usada no período: a da transação (padrão) ou o mês de pagamento do ITBI.")
    de: Mes | None = Field(None, description="Primeiro mês, inclusive (AAAA-MM).")
    ate: Mes | None = Field(None, description="Último mês, inclusive (AAAA-MM).")
    distrito: Texto | None = Field(None, description="Distrito oficial (lista em descrever_base).")
    segmento: Texto | None = Field(None, description="Segmento de uso do IPTU, como apt_condominio.")
    logradouro: Texto | None = Field(
        None, description="Grafia cadastral exata da rua (obtenha com buscar_logradouro), sem diferenciar "
                          "maiúsculas e acentos. Com numero, seleciona um prédio.")
    logradouro_contem: Texto | None = Field(None, description="Trecho do nome da rua.")
    numero: Numero | None = Field(None, description="Número do imóvel na rua.")
    cep: Cep | None = None
    sql: SqlIptu | None = Field(
        None, description="Cadastro do imóvel no IPTU (SQL), que identifica a unidade.")
    complemento_contem: Texto | None = Field(None, description="Trecho do complemento, como 'BL 3' ou 'AP 21'.")
    unidade: Unidade | None = Field(
        None, description="Número da unidade lido do complemento (AP 21, APTO 21 e 21 dão '21'), em geral com "
                          "logradouro e numero.")
    bloco: Bloco | None = Field(
        None, description="Bloco ou torre lido do complemento ('3', 'B').")
    natureza: list[Texto] | None = Field(
        None, description="Naturezas aceitas; cada item casa por trecho do texto (lista em descrever_base).")
    faixas_area: list[Faixa] | None = Field(None, description="Inícios das faixas do painel em m². Ex.: [0, 60] para menos de 30 e de 60 a menos de 90.")
    fator_area: FatorArea | None = Field(None, description="Área privativa / área do IPTU (0,2 a 1). Ajusta área, filtros e preço por m².")
    area_min_m2: Area | None = Field(None, description="Área mínima após ajuste, inclusive.")
    area_max_m2: Area | None = Field(None, description="Área máxima após ajuste, inclusive.")
    centro_logradouro: Texto | None = Field(None, description="Busca por raio: trecho da rua do ponto central.")
    centro_numero: Numero | None = Field(None, description="Busca por raio: número do ponto central.")
    centro_cep: Cep | None = Field(None, description="Busca por raio: CEP do ponto central.")
    centro_quadra: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")] | None = Field(
        None, description="Busca por raio: quadra fiscal do centro, para escolher entre alternativas.")
    raio_m: Annotated[int, Field(ge=1, le=2000)] | None = Field(None, description="Raio em metros, com um centro.")
    moeda: Literal["nominal", "ipca"] = Field("nominal", description="Valores nominais ou corrigidos pelo IPCA.")
    somente_compra_venda: bool = Field(False, description="Só naturezas de compra e venda.")
    somente_transferencia_total: bool = Field(False, description="Só transferências de 99% a 101% do imóvel.")
    somente_mercado: bool = Field(False, description="Só registros com mercado_ok (regra em descrever_base).")
    excluir_atipicos: bool = Field(
        False, description="Exclui registros marcados como atipico ou suspeita_escala (regras em descrever_base).")

    @model_validator(mode="after")
    def validar_periodo(self):
        if self.de and self.ate and self.de > self.ate:
            raise ValueError("O mês inicial deve ser anterior ou igual ao final.")
        if self.faixas_area is not None and (not self.faixas_area or self.area_min_m2 is not None or self.area_max_m2 is not None):
            raise ValueError("Escolha uma ou mais faixas ou informe limites personalizados.")
        if self.area_min_m2 is not None and self.area_max_m2 is not None and self.area_min_m2 > self.area_max_m2:
            raise ValueError("A área mínima deve ser menor ou igual à máxima.")
        if self.tem_centro != (self.raio_m is not None):
            raise ValueError("Informe raio_m junto com centro_logradouro, centro_cep ou centro_quadra.")
        if self.centro_numero is not None and not (self.centro_logradouro or self.centro_cep or self.centro_quadra):
            raise ValueError("centro_numero exige centro_logradouro, centro_cep ou centro_quadra.")
        return self

    @property
    def tem_centro(self) -> bool:
        return bool(self.centro_logradouro or self.centro_cep or self.centro_quadra)


def _parametros_filtro() -> list[inspect.Parameter]:
    return [inspect.Parameter(nome, inspect.Parameter.KEYWORD_ONLY, default=campo.default,
                              annotation=Annotated[campo.annotation, Field(description=campo.description)]
                              if campo.description else campo.annotation)
            for nome, campo in Filtros.model_fields.items()]


def com_filtros(fn):
    """Expõe os campos de Filtros como argumentos planos da ferramenta; fn recebe filtros=Filtros(...)."""
    parametros = _parametros_filtro()
    nomes = {p.name for p in parametros}

    @functools.wraps(fn)
    def ferramenta(**argumentos):
        valores = {k: argumentos.pop(k) for k in list(argumentos) if k in nomes}
        try:
            filtros = Filtros(**valores)
        except ValidationError as erro:
            raise ToolError("; ".join(e["msg"].removeprefix("Value error, ") for e in erro.errors())) from None
        return fn(filtros=filtros, **argumentos)

    proprios = [p.replace(kind=inspect.Parameter.KEYWORD_ONLY)
                for p in inspect.signature(fn).parameters.values() if p.name != "filtros"]
    ferramenta.__signature__ = inspect.signature(fn).replace(parameters=[*proprios, *parametros])
    return ferramenta


def linhas(cursor):
    nomes = [col[0] for col in cursor.description]
    return [dict(zip(nomes, row)) for row in cursor.fetchall()]


def assinatura_edicao(manifest: dict, geo: Path) -> str:
    return json.dumps({"versao": VERSAO_BANCO, "edicao": manifest["generated"], "geo": geo.stat().st_size,
                       "ipca": (manifest.get("ipca") or {}).get("base"),
                       "anos": [[p["file"], p["bytes"]] for p in manifest["years"]]}, sort_keys=True)


def banco_valido(caminho: Path, assinatura: str) -> bool:
    if not caminho.is_file():
        return False
    try:
        with duckdb.connect(str(caminho), read_only=True) as db:
            return db.execute("SELECT assinatura FROM meta").fetchone()[0] == assinatura
    except duckdb.Error:
        return False


def carregar_ipca(data_dir: Path, manifest: dict) -> dict | None:
    if not (manifest.get("ipca") and (data_dir / "ipca.json").is_file()):
        return None
    ipca = json.loads((data_dir / "ipca.json").read_text())
    if ipca["base"] != manifest["ipca"]["base"]:
        raise ValueError("Mês-base do IPCA diverge do manifesto.")
    return ipca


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
    ipca = carregar_ipca(data_dir, manifest) or {"factors": {}}
    with duckdb.connect(str(parcial)) as db:
        existentes = {c for c, in db.execute(
            "SELECT column_name FROM (DESCRIBE SELECT * FROM read_parquet($a, union_by_name=true))",
            {"a": arquivos}).fetchall()}
        guia = ", ".join(f"t.{c}::{tipo} AS {c}" if c in existentes else f"NULL::{tipo} AS {c}"
                         for c, tipo in CAMPOS_GUIA.items())
        bairro = "t.bairro" if "bairro" in existentes else "NULL::VARCHAR"
        db.execute(f"""
            CREATE TABLE base AS
            SELECT lpad(t.sql, 11, '0') AS sql, t.logradouro, t.numero, t.complemento, t.cep, t.natureza,
                   t.valor_transacao::DOUBLE AS valor_transacao, t.data_transacao, strftime(t.data_transacao, '%Y-%m') AS mes_transacao,
                   t.ano_mes_pag, t.is_compra_venda, t.proporcao_pct::DOUBLE AS proporcao_pct, t.is_transferencia_total,
                   t.tipo_financiamento, t.segmento, t.area_m2::DOUBLE AS area_m2, t.area_util_ok,
                   t.preco_m2::DOUBLE AS preco_m2, t.mercado_ok,
                   i.fator AS fator_ipca, substr(lpad(t.sql, 11, '0'), 1, 6) AS quadra_painel,
                   {bairro} AS bairro, g.subpref, g.sq, g.distrito, g.lat, g.lon, {guia}
            FROM read_parquet($arquivos, union_by_name=true) t
            LEFT JOIN read_parquet($geo) g ON g.sq = substr(lpad(t.sql, 11, '0'), 1, 6)
            LEFT JOIN (SELECT unnest($meses) AS ym, unnest($fatores) AS fator) i
                   ON i.ym = strftime(t.data_transacao, '%Y-%m')
        """, {"arquivos": arquivos, "geo": str(geo), "meses": list(ipca["factors"]),
              "fatores": list(ipca["factors"].values())})
        # One parse per distinct complemento (≈15 s for the whole base), joined back below.
        textos = [c for c, in db.execute("SELECT DISTINCT complemento FROM base WHERE complemento IS NOT NULL")
                  .fetchall()]
        lidos = [ler_complemento(c) for c in textos]
        db.execute("CREATE TABLE complementos AS SELECT * FROM (SELECT unnest($c) AS complemento, "
                   "unnest($tipo) AS tipo_unidade, unnest($unidade) AS unidade, unnest($bloco) AS bloco, "
                   "unnest($vagas)::INTEGER AS vagas, unnest($andar)::INTEGER AS andar_provavel)",
                   {"c": textos, **{k: [l[k] for l in lidos] for k in ("unidade", "bloco", "vagas")},
                    "tipo": [l["tipo_unidade"] for l in lidos], "andar": [l["andar_provavel"] for l in lidos]})
        # Atypical, as in the Explorer: IPCA-adjusted R$/m² (or value, without area) outside ⅓×–3× the
        # median of market deals of the same segment and fiscal block (≈ the building, for condos),
        # judged only where that group has enough deals. Fixed per edition, so it never depends on filters.
        db.execute(f"""
            CREATE TABLE itbi AS
            WITH escala AS (
                SELECT b.*, c.* EXCLUDE (complemento),
                       round(v.razao, 2) AS razao_valor_venal,
                       v.razao NOT BETWEEN {1 / ESCALA_FATOR!r} AND {ESCALA_FATOR} AS suspeita_escala
                FROM base b
                LEFT JOIN complementos c ON c.complemento = b.complemento
                CROSS JOIN LATERAL (SELECT CASE
                    WHEN b.is_transferencia_total AND b.valor_venal > 0 AND b.proporcao_pct > 0
                    THEN b.valor_transacao / (b.valor_venal * b.proporcao_pct / 100) END AS razao) v
            ), ref AS (
                SELECT segmento, sq,
                       median(valor_transacao * coalesce(fator_ipca, 1) / area_m2) FILTER (WHERE area_m2 > 0) AS med_m2,
                       median(valor_transacao * coalesce(fator_ipca, 1)) AS med_v
                FROM escala WHERE mercado_ok AND suspeita_escala IS NOT TRUE
                GROUP BY 1, 2 HAVING count(*) >= {ATIPICO_MIN_N}
            ), razao AS (
                SELECT b.*, CASE
                    WHEN b.valor_transacao IS NULL OR r.sq IS NULL THEN NULL
                    WHEN b.area_m2 > 0 AND r.med_m2 > 0
                        THEN b.valor_transacao * coalesce(b.fator_ipca, 1) / b.area_m2 / r.med_m2
                    WHEN r.med_v > 0 THEN b.valor_transacao * coalesce(b.fator_ipca, 1) / r.med_v
                END AS razao
                FROM escala b LEFT JOIN ref r ON r.sq = b.sq AND r.segmento IS NOT DISTINCT FROM b.segmento
            )
            SELECT * EXCLUDE (razao), round(razao, 2) AS razao_mediana_quadra,
                   razao NOT BETWEEN {1 / ATIPICO_FATOR!r} AND {ATIPICO_FATOR} AS atipico,
                   list_filter([
                       CASE WHEN NOT coalesce(is_compra_venda, false) THEN 'nao_compra_venda' END,
                       CASE WHEN NOT coalesce(is_transferencia_total, false) THEN 'transferencia_parcial' END,
                       CASE WHEN NOT coalesce(area_util_ok, false) THEN 'area_fora_da_faixa' END,
                       CASE WHEN coalesce(area_util_ok, false) AND preco_m2 IS NULL THEN 'preco_m2_fora_da_faixa' END
                   ], m -> m IS NOT NULL) AS motivos_exclusao,
                   CASE WHEN segmento = 'terreno' THEN 'area_do_terreno' ELSE 'area_construida_iptu' END AS base_area
            FROM razao ORDER BY mes_transacao
        """)
        db.execute("DROP TABLE base")
        db.execute("DROP TABLE complementos")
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
    ref_dir = ROOT / "ref"
    parametros = json.loads((ref_dir / "modelo_avaliacao.json").read_text())
    consulta_av = (ref_dir / "avaliacao/consulta.sql").read_text().replace(
        "/*estatisticas*/", (ref_dir / "avaliacao/estatisticas.sql").read_text()).replace(
        "/*escala*/", "t.suspeita_escala").replace("WITH entrada", """WITH
        geo AS (SELECT * FROM read_parquet($8)),
        entrada""").replace(
        "t.preco_m2::DOUBLE*i.f", "t.preco_m2::DOUBLE*t.fator_ipca").replace(
        "LEFT JOIN ipca i ON strftime(t.data_transacao,'%Y-%m')=i.ym", "")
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
        pares_regiao = set(db.execute(
            "SELECT DISTINCT distrito, subpref FROM read_parquet($g)", {"g": str(geo)}).fetchall())
        subprefeituras = [s for s, in db.execute(
            "SELECT DISTINCT subpref FROM read_parquet($g) WHERE subpref IS NOT NULL ORDER BY 1",
            {"g": str(geo)}).fetchall()]
        segmentos = [s for s, in db.execute(
            "SELECT DISTINCT segmento FROM itbi WHERE segmento IS NOT NULL ORDER BY 1").fetchall()]
        naturezas = dict(db.execute("SELECT natureza, count(*) FROM itbi WHERE natureza IS NOT NULL "
                                    "GROUP BY 1 ORDER BY 2 DESC").fetchall())
    ultimo_pagamento = date.fromisoformat(manifest["max_ano_mes_pag"] + "-01")
    inicio_recente = (ultimo_pagamento - timedelta(days=1)).strftime("%Y-%m")
    # Short header for every query answer; the full coverage lives in descrever_base.
    contexto = {
        "fonte": FONTE,
        "edicao": manifest["generated"],
        "ultimo_mes_pagamento": manifest["max_ano_mes_pag"],
        "unidade": "DTI paga, valores declarados em reais nominais",
    }
    cobertura = {
        "anos_pagamento_disponiveis": sorted(anos),
        "cobertura_recente_sujeita_a_revisao_desde": inicio_recente,
        "ultima_data_transacao": manifest["max_data_transacao"],
    }
    ipca = carregar_ipca(data_dir, manifest)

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

    def localizar_centro(db, f):
        criterios = ["lat IS NOT NULL", "lon IS NOT NULL"]
        local = {}
        for nome, valor, sql in [
            ("rua", f.centro_logradouro, rua_parcial), ("numero", f.centro_numero, "numero = $numero"),
            ("cep", f.centro_cep, "cep = replace($cep, '-', '')"), ("sq", f.centro_quadra, "sq = $sq"),
        ]:
            if valor is not None:
                local[nome] = valor
                criterios.append(sql)
        # A selected block alone identifies its centroid, independently of street aliases.
        rua = "NULL::VARCHAR" if f.centro_quadra and not f.centro_logradouro else "logradouro"
        return linhas(db.execute(f"""
            SELECT DISTINCT {rua} AS rua, sq AS quadra, lat, lon FROM itbi
            WHERE {' AND '.join(criterios)} ORDER BY 1, 2 LIMIT 51
        """, local))

    def consultar(projecao, filtros, sufixo="", extras=None):
        resposta = dict(contexto)
        mes = "ano_mes_pag" if filtros.referencia == "pagamento" else "mes_transacao"
        parametros = {}
        condicoes = ["TRUE"]
        distancia = "NULL::DOUBLE"
        with conectar() as db:
            if filtros.tem_centro:
                candidatos = localizar_centro(db, filtros)
                if len(candidatos) != 1:
                    return {**resposta, "status": "centro_ambiguo" if candidatos else "centro_ausente",
                            "alternativas": candidatos[:50], "ha_mais": len(candidatos) > 50,
                            "instrucao": "Refine o centro ou escolha centro_quadra e repita a consulta."}
                centro_geo = candidatos[0]
                resposta["centro_resolvido"] = centro_geo
                parametros.update(lat=centro_geo["lat"], lon=centro_geo["lon"],
                                  escala=111320 * math.cos(math.radians(centro_geo["lat"])))
                distancia = "sqrt(pow((lat - $lat) * 110574, 2) + pow((lon - $lon) * $escala, 2))"

            for nome, valor, sql in [
                ("de", filtros.de, "periodo >= $de"), ("ate", filtros.ate, "periodo <= $ate"),
                ("dist", filtros.distrito, "lower(strip_accents(distrito)) = lower(strip_accents($dist))"),
                ("seg", filtros.segmento, "lower(segmento) = lower($seg)"),
                ("logr", filtros.logradouro, "lower(strip_accents(logradouro)) = lower(strip_accents($logr))"),
                ("rua", filtros.logradouro_contem, rua_parcial), ("numero", filtros.numero, "numero = $numero"),
                ("cep", filtros.cep, "cep = replace($cep, '-', '')"),
                ("sql", filtros.sql and re.sub(r"\D", "", filtros.sql).zfill(11), "sql = $sql"),
                ("compl", filtros.complemento_contem,
                 "contains(lower(strip_accents(complemento)), lower(strip_accents($compl)))"),
                ("naturezas", filtros.natureza,
                 "list_bool_or(list_transform($naturezas, n -> "
                 "contains(lower(strip_accents(natureza)), lower(strip_accents(n)))))"),
                ("unidade", filtros.unidade and filtros.unidade.upper().lstrip("0"), "unidade = $unidade"),
                ("bloco", filtros.bloco and (filtros.bloco.upper().lstrip("0") or "0"), "bloco = $bloco"),
                ("amin", filtros.area_min_m2, "area_m2 >= $amin"), ("amax", filtros.area_max_m2, "area_m2 <= $amax"),
                ("raio", filtros.raio_m, "distancia_m <= $raio"),
            ]:
                if valor is not None:
                    condicoes.append(sql)
                    parametros[nome] = valor
            for ligado, condicao in [(filtros.somente_compra_venda, "is_compra_venda"),
                                     (filtros.somente_transferencia_total, "is_transferencia_total"),
                                     (filtros.somente_mercado, "mercado_ok"),
                                     (filtros.excluir_atipicos,
                                      "atipico IS NOT TRUE AND suspeita_escala IS NOT TRUE")]:
                if ligado:
                    condicoes.append(condicao)

            if filtros.faixas_area:
                condicoes.append(selecionar_faixas(filtros.faixas_area))
            ajuste = "1"
            origem = "t.*"
            if filtros.fator_area is not None:
                ajuste = "$ajuste"
                parametros["ajuste"] = filtros.fator_area
                resposta["fator_area"] = filtros.fator_area
                origem = ("t.* REPLACE (area_m2 * $ajuste AS area_m2, "
                          "'area_privativa_estimada' AS base_area)")
            fator = "1"
            if filtros.moeda == "ipca":
                if not ipca:
                    raise ToolError("Índice IPCA indisponível nesta edição.")
                fator = "fator_ipca"
                resposta.update(unidade="DTI paga, valores em reais corrigidos pelo IPCA", base_ipca=ipca["base"])
            registros = linhas(db.execute(f"""
                WITH base AS (
                    SELECT {origem}, {mes} AS periodo, {distancia} AS distancia_m,
                           valor_transacao * {fator} AS valor, preco_m2 * {fator} / {ajuste} AS m2,
                           valor_venal * {fator} AS venal, valor_financiado * {fator} AS financiado
                    FROM itbi t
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
        "confirme a área construída do IPTU e use estimar_valor. Para hierarquico_v1 apresente o bloco avaliacao. Para a trajetória de uma unidade, "
        "historico_unidade. "
        "Para reproduzir o painel, use comparar_painel e inclua o link retornado. "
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
        """Informa fonte, cobertura, distritos, segmentos, naturezas, campos, critérios, limites e arquivos."""
        return {
            **contexto,
            **cobertura,
            "avaliacao": "estimar_valor modelo hierarquico_v1, 36 meses, apt_condominio. Legado por padrão.",
            "dtis_por_ano_pagamento": {str(p["year"]): p["rows"] for p in manifest["years"]},
            "distritos": distritos_oficiais,
            "subprefeituras": subprefeituras,
            "segmentos": segmentos,
            "naturezas": naturezas,
            "dimensoes": list(get_args(Grupo)),
            "faixa_area": {"cortes_m2": CORTES_AREA, "convencao": "Limite inferior inclusivo e superior exclusivo."},
            "faixa_area_painel": {"cortes_m2": CORTES_PAINEL, "convencao": "Informe os limites inferiores em faixas_area. Zero representa a primeira faixa."},
            "metricas": ["contagem", "soma do valor", "P25, mediana e P75 do valor e do preço por m²", "amostras válidas"],
            "base_ipca": ipca["base"] if ipca else None,
            "mercado_ok": {
                "regra": "Compra e venda (natureza contém 'Compra e venda'), transferência de 99% a 101% do imóvel, "
                         "área do IPTU dentro da faixa do segmento e R$/m² entre "
                         f"{PRECO_M2_FAIXA[0]} e {PRECO_M2_FAIXA[1]:_}".replace("_", ".") + ".",
                "faixas_area_m2_por_segmento": {k: list(v) for k, v in FAIXAS_AREA_SEGMENTO.items()},
                "motivos_exclusao": {
                    "nao_compra_venda": "A natureza não é compra e venda.",
                    "transferencia_parcial": "Proporção transmitida fora de 99% a 101% (fração ou sem informação).",
                    "area_fora_da_faixa": "Área ausente ou fora da faixa do segmento; não há R$/m².",
                    "preco_m2_fora_da_faixa": "R$/m² fora da faixa aceita, provável erro de valor ou de área.",
                },
            },
            "atipico": (
                f"R$/m² corrigido pelo IPCA (ou o valor, sem área) fora de 1/{ATIPICO_FATOR} a {ATIPICO_FATOR} vezes "
                "a mediana dos registros mercado_ok do mesmo segmento e quadra fiscal (em condomínios, o prédio), "
                f"em toda a base. Só é avaliado onde esse grupo tem ao menos {ATIPICO_MIN_N} registros; senão fica "
                "nulo. razao_mediana_quadra traz a razão. Marca venda em bloco, fração e erro de digitação."),
            "suspeita_escala": (
                f"Em transferências integrais, valor declarado fora de 1/{ESCALA_FATOR} a {ESCALA_FATOR} vezes o "
                "valor venal de referência da guia: provável casa decimal ou zero a mais ou a menos. A mediana "
                "dessa razão é ~1,15. Nulo sem valor venal ou em transferência parcial. Esses registros não entram "
                "nas medianas da quadra usadas em atipico."),
            "campos_listagem": {
                "sql": "Cadastro do imóvel no IPTU (setor, quadra, lote, dígito): identifica a unidade.",
                "proporcao_pct": "Proporção do imóvel transmitida, em %.",
                "tipo_financiamento": "Tipo de financiamento declarado, quando houver.",
                "valor_brl": "Valor declarado; corrigido pelo IPCA quando moeda='ipca' (o nominal fica em "
                             "valor_declarado_brl).",
                "area_m2": "Área do IPTU usada no R$/m²; base_area diz qual: construída (inclui áreas comuns, "
                           "não é a privativa) ou do terreno.",
                "brl_m2": "valor_brl / area_m2, só quando a área está na faixa do segmento.",
                "mercado_ok": "Atende à regra de mercado; motivos_exclusao lista o que faltou.",
                "atipico": "Ver 'atipico'. razao_mediana_quadra: razão contra a mediana da quadra e segmento.",
                "suspeita_escala": "Ver 'suspeita_escala'. razao_valor_venal: valor declarado / valor venal "
                                   "proporcional à fração transmitida.",
                "valor_venal_brl": "Valor venal de referência do imóvel inteiro, da guia (corrigido pelo IPCA "
                                   "quando moeda='ipca').",
                "valor_financiado_brl": "Valor financiado declarado na guia; 0 sem financiamento.",
                "fracao_ideal": "Fração ideal do terreno no IPTU (1 = lote inteiro).",
                "uso_iptu": "Descrição do uso no IPTU.",
                "padrao_iptu": "Código e descrição do padrão construtivo no IPTU.",
                "tipo_unidade, unidade, bloco, andar_provavel, vagas": (
                    "Lidos por heurística do complemento, que é texto livre: o original continua em complemento. "
                    "Cobrem a unidade em ~99% dos apartamentos e as vagas em ~1/3. andar_provavel vem do número "
                    "(82 → 8, 163 → 16, 905 → 9, 1213 → 12) ou de 'ANDAR' escrito no texto."),
                "distancia_quadra_m": "Só na busca por raio: distância entre centroides de quadras.",
                "nao_incluidos_por_padrao": ["valor_declarado_brl (incluído com moeda='ipca')", "razao_valor_venal",
                                             "fracao_ideal", "uso_iptu", "tipo_unidade"],
            },
            "criterios": [
                "O índice IPCA usa o mês da transação. Sem índice para o mês, a DTI conta no volume de registros "
                "e fica fora das métricas monetárias.",
                "Amostra pequena indica menos de cinco preços por m². Período recente sinaliza os dois últimos meses "
                "de pagamento disponíveis ou negócios a partir desse intervalo, sujeitos a revisão.",
                "O raio usa distância aproximada entre centroides de quadras fiscais e inclui a quadra central.",
                "Cada registro representa uma declaração com ITBI pago. O pagamento pode ocorrer meses após o negócio.",
                "Por padrão entram todas as DTIs, inclusive atípicas e fora de mercado; use somente_mercado e "
                "excluir_atipicos para restringir.",
                "Não existe área privativa na fonte: a área construída do IPTU inclui a parte comum.",
                "A mediana por m² considera apenas linhas com preço por m² válido. Grupos sem informação têm chave nula.",
            ],
            "limites": {
                "requisicoes_por_minuto_por_ip": 60,
                "tempo_por_consulta_s": limites.tempo_limite_s,
                "registros_por_pagina": 100,
                "grupos_por_resumo": limites.max_grupos,
                "acima_disso": "use os arquivos em arquivos_brutos",
            },
            "arquivos_brutos": arquivos_brutos,
        }

    def serie_painel(db, params, condicoes, moeda, fator_area, excluir, apenas_serie=False):
        # Keep the reference population intact until after the block medians are computed.
        ultima = date.fromisoformat(manifest["max_data_transacao"][:10])
        args = {**params, "ajuste": fator_area or 1.0,
                "primeiro": min(params["anos"]) * 10 + 1,
                "atual": ultima.year * 10 + (1 if ultima.month <= 6 else 2)}
        fator = "coalesce(fator_ipca, 1)" if moeda == "ipca" else "1"
        base = f"""
            WITH dados AS (
                SELECT *, area_m2 * $ajuste AS area_ajustada, valor_transacao * {fator} AS valor,
                       preco_m2 * {fator} / $ajuste AS m2,
                       valor_transacao * coalesce(fator_ipca, 1) AS real_brl,
                       year(data_transacao)*10 + IF(month(data_transacao) <= 6, 1, 2) AS sem
                FROM itbi
            ), recorte AS (
                SELECT sem, valor, m2, segmento, quadra_painel, area_m2, real_brl, tipo_financiamento
                FROM dados WHERE {' AND '.join(condicoes)}
            )"""
        fonte = "recorte"
        if excluir:
            base += f""", referencia AS (
                SELECT segmento, quadra_painel,
                       median(real_brl / area_m2) FILTER (WHERE area_m2 > 0) AS med_m2,
                       median(real_brl) AS med_v
                FROM recorte GROUP BY 1, 2 HAVING count(*) >= {ATIPICO_MIN_N}
            ), marcadas AS (
                SELECT t.*, coalesce((CASE WHEN t.area_m2 > 0 AND r.med_m2 > 0
                    THEN t.real_brl / t.area_m2 / r.med_m2 ELSE t.real_brl / r.med_v END)
                    NOT BETWEEN {1 / ATIPICO_FATOR!r} AND {ATIPICO_FATOR}, false) AS retirar
                FROM recorte t LEFT JOIN referencia r
                    ON t.quadra_painel = r.quadra_painel AND t.segmento IS NOT DISTINCT FROM r.segmento
            )"""
            fonte = "marcadas"
        serie = """
            SELECT sem, count(m2) AS n, quantile_cont(m2, 0.25) AS p25_brl_m2,
                   median(m2) AS mediana_brl_m2, quantile_cont(m2, 0.75) AS p75_brl_m2
            FROM filtradas WHERE sem >= $primeiro AND sem < $atual AND m2 IS NOT NULL
            GROUP BY sem ORDER BY sem"""
        resumo = None
        if apenas_serie:
            registros = linhas(db.execute(base + ", filtradas AS (SELECT * FROM recorte)" + serie, args))
        else:
            retirar = "retirar" if excluir else "false"
            consulta = base + f""", filtradas AS (
                SELECT sem, valor, m2, tipo_financiamento FROM {fonte} WHERE NOT {retirar}
            ), indicadores AS (
                SELECT count(*) AS transacoes, sum(valor) AS valor_total_brl, median(valor) AS valor_mediano_brl,
                       avg(valor) AS valor_medio_brl, median(m2) AS mediana_brl_m2, count(m2) AS transacoes_com_preco_m2,
                       count(tipo_financiamento) AS com_financiamento,
                       (SELECT count(*) FROM {fonte} WHERE {retirar}) AS atipicas_excluidas
                FROM filtradas
            ) SELECT (SELECT i FROM indicadores i) AS resumo, (SELECT list(s ORDER BY sem) FROM ({serie}) s) AS serie"""
            resumo, registros = db.execute(consulta, args).fetchone()
        saida = []
        for r in registros or []:
            sem = r.pop("sem")
            if r["n"] < 3:
                r.update(p25_brl_m2=None, mediana_brl_m2=None, p75_brl_m2=None)
            saida.append({"semestre": f"{sem // 10}-S{sem % 10}", **r, "amostra_pequena": r["n"] < 5})
        return resumo, saida

    @servidor.tool()
    def comparar_painel(
        anos_pagamento: list[int] | None = None, mes_pagamento: Annotated[int, Field(ge=1, le=12)] | None = None,
        ultimos_meses: Literal[6, 12, 24, 36] | None = None,
        distrito: Texto | list[Texto] | None = None, subprefeitura: Texto | list[Texto] | None = None,
        bairro: Texto | None = None,
        segmento: Texto | None = None, natureza: Texto | None = None,
        logradouro: Texto | None = None, numero: Numero | None = None, cep: Cep | None = None,
        sql: SqlIptu | None = None, centro_quadra: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")] | None = None,
        raio_m: Literal[300, 500, 1000, 2000] | None = None,
        faixas_area: list[Faixa] | None = None, area_min_m2: Area | None = None, area_max_m2: Area | None = None,
        fator_area: FatorArea | None = None, valor_min_brl: Area | None = None, valor_max_brl: Area | None = None,
        moeda: Literal["nominal", "ipca"] = "nominal", somente_mercado: bool = True, excluir_atipicos: bool = True,
    ) -> dict[str, Any]:
        """Reproduz indicadores e quartis semestrais do painel, com referência municipal e link.

        Anos de pagamento padrão do site. Semestres pela data da venda, exceto o corrente.
        Use grafias cadastrais exatas, ou centro_quadra e raio_m. faixas_area recebe os
        inícios em m² (0, 30, 40, 60, 90, 120, 200, 300), em vez de limites inclusivos.
        fator_area é a razão área privativa / área do IPTU. Recalcula atípicos no recorte.
        """
        escolhidos = anos_pagamento if anos_pagamento is not None else [
            y["year"] for y in manifest["years"] if y.get("default", True)]
        if not escolhidos or not set(escolhidos).issubset(anos):
            raise ToolError("Escolha anos de pagamento disponíveis em descrever_base.")
        if faixas_area is not None and (not faixas_area or area_min_m2 is not None or area_max_m2 is not None):
            raise ToolError("Escolha faixas ou limites personalizados, sem combiná-los.")
        for minimo, maximo in [(area_min_m2, area_max_m2), (valor_min_brl, valor_max_brl)]:
            if minimo is not None and maximo is not None and minimo > maximo:
                raise ToolError("O mínimo deve ser menor ou igual ao máximo.")
        if moeda == "ipca" and not ipca:
            raise ToolError("Índice IPCA indisponível nesta edição.")
        if bool(centro_quadra) != bool(raio_m) or (raio_m and any(x is not None for x in (logradouro, numero, cep, sql))):
            raise ToolError("Use centro_quadra e raio_m juntos, sem endereço ou SQL.")
        if sql:
            sql = re.sub(r"\D", "", sql).zfill(11)
            if len(sql) != 11 or int(sql) == 0:
                raise ToolError("SQL inválido.")
        if cep:
            cep = cep.replace("-", "")
        if segmento and segmento not in segmentos:
            raise ToolError("Consulte os segmentos em descrever_base.")
        if natureza and natureza not in naturezas:
            raise ToolError("Informe a natureza exata de descrever_base.")

        def regioes(itens, oficiais):
            if itens is None:
                return None
            if isinstance(itens, str):
                itens = [itens]
            nomes = {unicodedata.normalize("NFKD", s).encode("ascii", "ignore").lower() for s in itens}
            selecionados = [s for s in oficiais if unicodedata.normalize("NFKD", s).encode("ascii", "ignore").lower() in nomes]
            if not nomes or len(selecionados) != len(nomes):
                raise ToolError("Consulte os distritos e subprefeituras em descrever_base.")
            return selecionados

        distrito = regioes(distrito, distritos_oficiais)
        subprefeitura = regioes(subprefeitura, subprefeituras)
        if distrito and subprefeitura and any(not any((d, s) in pares_regiao for s in subprefeitura) for d in distrito):
            raise ToolError("Há distrito fora das subprefeituras informadas.")
        escolhidos = sorted(set(escolhidos), reverse=True)
        link = {"view": "inicio", "ano": "|".join(map(str, escolhidos))}
        params = {"anos": escolhidos}
        geografia = {}
        comuns = ["valor_transacao > 0", "left(ano_mes_pag, 4)::INT IN $anos"]
        locais = []
        if somente_mercado:
            comuns.append("mercado_ok")
        else:
            link["mercado"] = 0
        if not excluir_atipicos:
            link["atip"] = 0
        if moeda == "ipca":
            link["ipca"] = 1
        if logradouro:
            link["exato"] = 1
        if fator_area is not None:
            link["fator"] = fator_area
        if faixas_area:
            link["area"] = "|".join(map(str, sorted(set(faixas_area))))
            comuns.append(selecionar_faixas(faixas_area, "area_ajustada"))
        if ultimos_meses:
            link["periodo"] = ultimos_meses
            params["ultima"] = date.fromisoformat(manifest["max_data_transacao"][:10])
            comuns.append(f"data_transacao >= $ultima - INTERVAL {ultimos_meses} MONTH")
        for chave, valor, regra, destino in [
            ("seg", segmento, "segmento = $seg", comuns), ("nat", natureza, "natureza = $nat", comuns),
            ("mes", mes_pagamento, "right(ano_mes_pag, 2)::INT = $mes", comuns),
            ("amin", area_min_m2, "area_ajustada >= $amin", comuns),
            ("amax", area_max_m2, "area_ajustada <= $amax", comuns),
            ("vmin", valor_min_brl, "valor >= $vmin", comuns), ("vmax", valor_max_brl, "valor <= $vmax", comuns),
            ("dist", distrito, "distrito IN $dist", locais), ("sub", subprefeitura, "subpref IN $sub", locais),
            ("bairro", bairro, "contains(upper(bairro), upper($bairro))", locais),
            ("rua", logradouro, "logradouro = $rua", locais), ("num", numero, "numero = $num", locais),
            ("cep", cep, "cep = $cep", locais), ("sql", sql, "sql = $sql", locais),
        ]:
            if valor is not None:
                link[chave] = "|".join(valor) if isinstance(valor, list) else valor
                valores = geografia if destino is locais else params
                valores[chave] = valor
                destino.append(regra)
        with conectar() as db:
            if raio_m:
                centro = db.execute("SELECT lat, lon FROM itbi WHERE sq = ? AND lat IS NOT NULL LIMIT 1",
                                    [centro_quadra]).fetchone()
                if not centro:
                    raise ToolError("Quadra sem coordenadas.")
                lat, lon = centro
                link.update(raio=raio_m, centro=f"{lat},{lon}")
                geografia.update(lat=lat, lon=lon, kx=round(111320 * math.cos(math.radians(lat)), 1), raio2=raio_m**2)
                locais.append("pow((lat - $lat)*110574, 2) + pow((lon - $lon)*$kx, 2) <= $raio2")
            resumo, selecao = serie_painel(db, {**params, **geografia}, comuns + locais, moeda, fator_area, excluir_atipicos)
            if locais:
                _, cidade = serie_painel(db, params, comuns, moeda, fator_area, False, apenas_serie=True)
            else:
                cidade = selecao
        precos = [{r["semestre"]: r["mediana_brl_m2"] for r in serie if r["n"] >= 5} for serie in (selecao, cidade)]
        comuns_sem = sorted(precos[0].keys() & precos[1].keys())
        variacao = None
        if len(comuns_sem) >= 2:
            de, ate = comuns_sem[0], comuns_sem[-1]
            variacao = {"de": de, "ate": ate, **{
                nome: 100 * (serie[ate] / serie[de] - 1) if serie[de] else None
                for nome, serie in zip(("selecao_pct", "cidade_pct"), precos)}}
        return {**contexto, "variacao_mediana": variacao, "unidade": "DTI paga, valores em reais " + ("corrigidos pelo IPCA" if moeda == "ipca" else "nominais"),
                "base_ipca": ipca["base"] if moeda == "ipca" else None,
                "anos_pagamento": escolhidos, "fator_area": fator_area,
                "link_painel": url_publica.rstrip("/") + "/?" + urlencode(link),
                "indicadores": resumo, "selecao": selecao, "cidade": cidade,
                "comparacao_local": bool(locais),
                "referencia_cidade": ("Sem localização e sem exclusão de atípicos, como no gráfico."
                                       if locais else "Mesmo recorte da seleção.")}

    @servidor.tool()
    @com_filtros
    def resumir_transacoes(filtros: Filtros, agrupar_por: Grupo = "total",
                           segunda_dimensao: Grupo | None = None) -> dict[str, Any]:
        """Resume DTIs em até duas dimensões: contagem, soma, mediana e quartis do valor e do R$/m².

        Os filtros (período, local, raio, segmento, natureza, mercado, atípicos, moeda) são comuns a
        listar_transacoes. Quartis contínuos usam só valores monetários válidos."""
        if segunda_dimensao and (agrupar_por == "total" or segunda_dimensao in ("total", agrupar_por)):
            raise ToolError("Escolha duas dimensões distintas para o cruzamento.")
        grupos = {"ano": "left(periodo, 4)", "mes": "periodo", "distrito": "distrito", "segmento": "segmento",
                  "trimestre": "left(periodo, 4) || '-T' || quarter((periodo || '-01')::DATE)", "faixa_area": faixas_sql(CORTES_AREA),
                  "semestre": "left(periodo, 4) || '-S' || CASE WHEN right(periodo, 2) <= '06' THEN 1 ELSE 2 END",
                  "faixa_area_painel": faixas_sql(CORTES_PAINEL)}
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

    colunas_listagem = {
        "data_transacao": "CAST(data_transacao AS DATE)::VARCHAR", "mes_pagamento": "ano_mes_pag", "sql": "sql",
        "logradouro": "logradouro", "numero": "numero::BIGINT", "complemento": "complemento", "cep": "cep",
        "distrito": "distrito", "segmento": "segmento", "natureza": "natureza",
        "proporcao_pct": "round(proporcao_pct, 2)", "tipo_financiamento": "tipo_financiamento",
        "valor_brl": "round(valor, 2)", "valor_declarado_brl": "valor_transacao", "area_m2": "area_m2",
        "base_area": "base_area", "brl_m2": "round(m2, 2)", "mercado_ok": "coalesce(mercado_ok, false)",
        "motivos_exclusao": "motivos_exclusao", "atipico": "atipico",
        "razao_mediana_quadra": "razao_mediana_quadra", "suspeita_escala": "suspeita_escala",
        "razao_valor_venal": "razao_valor_venal", "valor_venal_brl": "round(venal)",
        "valor_financiado_brl": "round(financiado)", "fracao_ideal": "round(fracao_ideal, 6)",
        "uso_iptu": "desc_uso", "padrao_iptu": "CASE WHEN padrao IS NOT NULL THEN padrao || ' ' || desc_padrao END",
        "tipo_unidade": "tipo_unidade", "unidade": "unidade", "bloco": "bloco", "andar_provavel": "andar_provavel",
        "vagas": "vagas", "distancia_quadra_m": "round(distancia_m, 1)",
    }
    # Without `campos`: what a reader needs to judge each record; the rest on request.
    campos_padrao = [c for c in colunas_listagem if c not in {
        "razao_valor_venal", "fracao_ideal", "uso_iptu", "tipo_unidade", "valor_declarado_brl"}]
    ordens = {
        "recentes": "periodo DESC NULLS LAST, data_transacao DESC NULLS LAST",
        "antigas": "periodo ASC NULLS LAST, data_transacao ASC NULLS LAST",
        "maior_valor": "valor DESC NULLS LAST", "menor_valor": "valor ASC NULLS LAST",
        "maior_brl_m2": "m2 DESC NULLS LAST", "menor_brl_m2": "m2 ASC NULLS LAST",
        "maior_area": "area_m2 DESC NULLS LAST", "menor_area": "area_m2 ASC NULLS LAST",
        "mais_proximas": "distancia_m ASC NULLS LAST, periodo DESC NULLS LAST",
    }

    @servidor.tool()
    @com_filtros
    def listar_transacoes(filtros: Filtros, limite: Annotated[int, Field(ge=1, le=100)] = 10,
                          deslocamento: Annotated[int, Field(ge=0)] = 0, ordenar_por: Ordem = "recentes",
                          campos: list[Campo] | None = None,
                          formato: Literal["json", "csv"] = "json") -> dict[str, Any]:
        """Lista registros, com o SQL da unidade, a proporção transmitida, dados da guia e as marcas
        mercado_ok, atipico e suspeita_escala.

        Reutilize proximo_deslocamento com os mesmos argumentos para continuar. `campos` escolhe as colunas
        (padrão: as principais; a lista completa está em descrever_base.campos_listagem); formato='csv'
        devolve uma tabela compacta em `csv`. Para muitos registros, use os
        arquivos de descrever_base.arquivos_brutos."""
        if ordenar_por == "mais_proximas" and not filtros.tem_centro:
            raise ToolError("ordenar_por='mais_proximas' exige uma busca por raio.")
        escolhidos = list(dict.fromkeys(campos or campos_padrao))
        if filtros.moeda == "ipca" and campos is None:
            escolhidos.insert(escolhidos.index("valor_brl") + 1, "valor_declarado_brl")
        if not filtros.tem_centro and "distancia_quadra_m" in escolhidos:
            if campos is not None:
                raise ToolError("distancia_quadra_m só existe numa busca por raio.")
            escolhidos.remove("distancia_quadra_m")
        projecao = ", ".join(f"{colunas_listagem[c]} AS {c}" for c in escolhidos)
        resposta = consultar(projecao, filtros, f"""
            ORDER BY {ordens[ordenar_por]}, sql, logradouro, numero, complemento, ano_mes_pag,
                     natureza, valor_transacao, area_m2
            LIMIT $limite OFFSET $inicio
        """, {"limite": limite + 1, "inicio": deslocamento})
        if "resultados" not in resposta:
            return resposta
        registros = resposta.pop("resultados")[:limite + 1]
        mais = len(registros) > limite
        registros = registros[:limite]
        if formato == "csv":
            tabela = io.StringIO()
            escritor = csv.writer(tabela, lineterminator="\n")
            escritor.writerow(escolhidos)
            for r in registros:
                escritor.writerow(["|".join(v) if isinstance(v, list) else "" if v is None
                                   else str(v).lower() if isinstance(v, bool)
                                   else int(v) if isinstance(v, float) and v.is_integer() else v
                                   for v in r.values()])
            resposta["csv"] = tabela.getvalue()
        else:
            resposta["registros"] = registros
        resposta.update(quantidade=len(registros), ha_mais=mais,
                        proximo_deslocamento=deslocamento + limite if mais else None)
        if not registros and (filtros.logradouro or filtros.logradouro_contem):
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
        número, e `cep` ou `distrito` para desambiguar. Só com `cep`, lista as ruas desse CEP. Passe o
        `logradouro` devolvido (com `numero`, para um prédio) às outras ferramentas. A mesma rua pode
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

    def mes_deslocado(mes: str, meses: int) -> str:
        ano, m = map(int, mes.split("-"))
        total = ano * 12 + m - 1 + meses
        return f"{total // 12:04d}-{total % 12 + 1:02d}"

    @servidor.tool()
    def historico_unidade(sql: SqlIptu | None = None, logradouro: Texto | None = None, numero: Numero | None = None,
                          unidade: Unidade | None = None, bloco: Bloco | None = None) -> dict[str, Any]:
        """Histórico de uma unidade: todas as DTIs do mesmo SQL do IPTU, em ordem, e a valorização nominal
        e real (IPCA) entre vendas integrais sucessivas.

        Passe `sql`, ou `logradouro` (grafia de buscar_logradouro) + `numero` + `unidade` (e `bloco`, se houver).
        Se a unidade casar com mais de um SQL, a resposta lista os candidatos."""
        if sql is None:
            if not (logradouro and numero is not None and unidade):
                raise ToolError("Informe sql, ou logradouro, numero e unidade.")
            achados = consultar(
                "sql, list_sort(list_distinct(list(complemento)))[1:5] AS complementos, "
                "max(area_m2) AS area_m2, count(*) AS transacoes",
                Filtros(logradouro=logradouro, numero=numero, unidade=unidade, bloco=bloco),
                "AND sql IS NOT NULL GROUP BY sql ORDER BY transacoes DESC, sql LIMIT 21")["resultados"]
            if len(achados) != 1:
                return {**contexto, "status": "unidade_ambigua" if achados else "unidade_nao_encontrada",
                        "candidatos": achados[:20], "instrucao": (
                            "Escolha um SQL e repita com sql=..., ou informe o bloco." if achados else
                            "Nenhuma DTI com essa unidade. Confira a grafia com buscar_logradouro, a unidade e "
                            "o número, ou liste o prédio com listar_transacoes.")}
            sql = achados[0]["sql"]
        resposta = consultar(
            "CAST(data_transacao AS DATE)::VARCHAR AS data_transacao, ano_mes_pag AS mes_pagamento, natureza, "
            "round(proporcao_pct, 2) AS proporcao_pct, valor_transacao AS valor_declarado_brl, "
            "round(valor_transacao * fator_ipca, 2) AS valor_ipca_brl, area_m2, complemento, logradouro, "
            "numero::BIGINT AS numero, segmento, coalesce(mercado_ok, false) AS mercado_ok, atipico, suspeita_escala, "
            "coalesce(is_compra_venda AND is_transferencia_total, false) AS venda_integral",
            Filtros(sql=sql), "ORDER BY data_transacao NULLS LAST, ano_mes_pag LIMIT 200")
        registros = resposta.pop("resultados")
        resposta.update(sql=re.sub(r"\D", "", sql).zfill(11), quantidade=len(registros), registros=registros,
                        base_ipca=ipca["base"] if ipca else None)
        if not registros:
            return {**resposta, "status": "sql_nao_encontrado"}
        vendas = [r for r in registros if r["venda_integral"] and not r["suspeita_escala"] and r["data_transacao"]]
        revendas = []
        for antes, depois in zip(vendas, vendas[1:]):
            anos = (date.fromisoformat(depois["data_transacao"])
                    - date.fromisoformat(antes["data_transacao"])).days / 365.25
            item = {"de": antes["data_transacao"], "ate": depois["data_transacao"], "anos": round(anos, 1),
                    "valor_inicial_brl": antes["valor_declarado_brl"], "valor_final_brl": depois["valor_declarado_brl"],
                    "variacao_nominal_pct": round(100 * (depois["valor_declarado_brl"] / antes["valor_declarado_brl"] - 1), 1)}
            if antes["valor_ipca_brl"] and depois["valor_ipca_brl"]:
                real = depois["valor_ipca_brl"] / antes["valor_ipca_brl"]
                item["variacao_real_pct"] = round(100 * (real - 1), 1)
                if anos >= 1:
                    item["variacao_real_anual_pct"] = round(100 * (real ** (1 / anos) - 1), 1)
            revendas.append(item)
        resposta["revendas"] = revendas
        ressalvas = ["Valores declarados pelo contribuinte; a variação real usa o IPCA do mês de cada transação.",
                     "Só entram em revendas as compras e vendas integrais sem suspeita_escala."]
        if any(r["proporcao_pct"] is not None and r["proporcao_pct"] < 99 for r in registros):
            ressalvas.append("Há transferências parciais: em lote ainda não individualizado, o mesmo SQL pode "
                             "reunir várias unidades.")
        if len({r["area_m2"] for r in registros if r["area_m2"]}) > 1:
            ressalvas.append("A área do IPTU mudou entre registros (reforma, unificação ou correção cadastral).")
        resposta["ressalvas"] = ressalvas
        return resposta

    @servidor.tool()
    def estimar_valor(logradouro: Texto | None = None, numero: Numero | None = None, sql: SqlIptu | None = None,
                      area_iptu_m2: Annotated[float, Field(gt=0, le=5000, allow_inf_nan=False)] | None = None,
                      segmento: Texto | None = None,
                      meses: Annotated[int, Field(ge=6, le=120)] = 36,
                      modelo: Literal["legado", "hierarquico_v1"] = "legado",
                      quadra: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,6}$")] | None = None) -> dict[str, Any]:
        """Estimativa por SQL ou logradouro e número com área construída do IPTU.
        Padrão legado descreve quartis. Com hierarquico_v1 (apartamentos, 36 meses),
        apresente apenas avaliacao como previsão. Campos antigos são referência descritiva."""
        args = (logradouro, numero, sql, area_iptu_m2, segmento, meses)
        if modelo == "legado":
            return estimar_legado(*args)
        try:
            resposta = estimar_legado(*args)
        except ToolError as erro:
            resposta = {**contexto, "status": "legado_indisponivel", "instrucao": str(erro)}
        av = {"modelo": modelo, "calibracao": parametros["calibracao"], "moeda": "BRL",
              "meses": 36, "edicao": manifest["generated"], "identidade_confirmada": bool(sql),
              "area_fonte": "informada" if area_iptu_m2 else "cadastro" if sql else "ausente"}
        resposta.update(avaliacao=av, apresentar="avaliacao", referencia="campos legados")
        if meses != 36 or segmento not in (None, "apt_condominio"):
            av.update(estado="fora_do_dominio", motivo="Somente apt_condominio em 36 meses.")
            return resposta
        if not ipca:
            av.update(estado="ipca_incompleto", motivo="Verifique a série mensal do IPCA.")
            return resposta
        ref = min(manifest["max_ano_mes_pag"], ipca["base"])
        corte = mes_deslocado(ref, 1) + "-01"
        av.update(mes_referencia=ref, corte=corte)
        janela = [mes_deslocado(ref, -i) for i in range(36)]
        if any(int(m[:4]) not in anos for m in janela):
            av.update(estado="particao_ausente", motivo="Falta um ano de pagamentos na janela de 36 meses.")
            return resposta
        if any(not ipca["factors"].get(m, 0) > 0 for m in janela):
            av.update(estado="ipca_incompleto", motivo="Verifique a série mensal do IPCA.")
            return resposta
        unidade = re.sub(r"\D", "", sql).zfill(11) if sql else None
        if unidade and len(unidade) != 11:
            raise ToolError("SQL inválido.")
        with conectar() as db:
            resultado = json.loads(db.execute(consulta_av, [unidade, logradouro, numero, area_iptu_m2,
                quadra.zfill(6) if quadra else None, corte, ipca["factors"][ref], str(geo)]).fetchone()[0])
        if resultado["estado"] not in ("ok", "amostra_insuficiente"):
            av.update({k: resultado[k] for k in ("estado", "alternativas", "area", "q")})
            av["motivo"] = {
                "escolha_quadra": "Informe uma das quadras em alternativas.",
                "cadastro_ausente": "Sem cadastro na janela. Confirme o endereço e informe a área.",
                "informe_area": "Informe a área construída do IPTU.",
                "fora_do_dominio": "O cadastro não indica apartamento em condomínio.",
                "sem_geolocalizacao": "Quadra sem centroide.",
                "ipca_incompleto": "Índice de preço ausente.",
            }[av["estado"]]
            return resposta
        av.update(resultado)
        if av["estado"] == "amostra_insuficiente":
            av["motivo"] = "Menos de cinco vendas elegíveis até 700 m."
        av["brl_m2"] = av["estimativa"]
        av["predio"] = dict(n=av["n"], mediana=av["pred"], peso=av["peso"])
        if av["nivel"] == "mistura":
            av["entorno"] = dict(n=av["fora300" if av["raio"] == 300 else "fora700"],
                                  mediana=av["externo"], peso=1-av["peso"], raio_m=av["raio"])
        av["segmento"] = "apt_condominio"
        av["baixa_evidencia"] = av["n"] < 5
        av["peso_entorno"] = None if av["peso"] is None else 1-av["peso"]
        grupo = parametros["grupos"]["sql" if sql else "endereco"].get(av["grupo"])
        if grupo and not (sql and area_iptu_m2):
            av["historico"] = grupo
            av["intervalos"] = {p: [av["valor_brl"]*grupo["quantis"][i] for i in idx]
                                for p,idx in (("50",(1,2)),("80",(0,3)))}
        else:
            av["motivo_intervalos"] = "Grupo sem validação suficiente ou área do SQL substituída."
        link = dict(view="imovel", modelo=modelo, edicao=manifest["generated"], quadra=av["q"],
                    seg="apt_condominio", meses=36)
        if unidade:
            link.update(sql=unidade)
        else:
            link.update(rua=av["logradouro"], num=int(av["numero"]), exato=1)
        if area_iptu_m2:
            link.update(area_iptu_m2=area_iptu_m2)
        av["link_painel"] = url_publica.rstrip("/") + "/?" + urlencode(link)
        return resposta

    def estimar_legado(logradouro: Texto | None = None, numero: Numero | None = None, sql: SqlIptu | None = None,
                      area_iptu_m2: Annotated[float, Field(gt=0, le=5000, allow_inf_nan=False)] | None = None,
                      segmento: Texto | None = None,
                      meses: Annotated[int, Field(ge=6, le=120)] = 36) -> dict[str, Any]:
        """Faixa indicativa de valor de um imóvel pelas vendas comparáveis: P25, mediana e P75 do R$/m²
        (corrigido pelo IPCA) vezes a área do IPTU, com os comparáveis, as exclusões e a tendência por ano.

        Passe `sql` (área, prédio e segmento saem do cadastro) ou `logradouro` (de buscar_logradouro) +
        `numero` + `area_iptu_m2`. Procura comparáveis do mesmo segmento nos últimos `meses`: no prédio com
        área parecida (±25%), no prédio todo, e depois num raio de 300 m e de 700 m com área parecida, até
        reunir 5 vendas de mercado não atípicas. É uma descrição das vendas, não uma avaliação: andar, vista,
        vagas e conservação não entram."""
        imovel: dict[str, Any] = {"logradouro": logradouro, "numero": numero, "area_iptu_m2": area_iptu_m2,
                                  "segmento": segmento, "sql": sql}
        if sql is not None:
            ultimo = consultar("logradouro, numero::BIGINT AS numero, area_m2, segmento, complemento",
                               Filtros(sql=sql), "ORDER BY data_transacao DESC NULLS LAST LIMIT 1")["resultados"]
            if not ultimo:
                raise ToolError("SQL sem DTIs na base. Informe logradouro, numero e area_iptu_m2.")
            u = ultimo[0]
            imovel.update(sql=re.sub(r"\D", "", sql).zfill(11), complemento=u["complemento"],
                          logradouro=logradouro or u["logradouro"],
                          numero=u["numero"] if numero is None else numero,
                          area_iptu_m2=area_iptu_m2 or u["area_m2"], segmento=segmento or u["segmento"],
                          area_fonte="informada" if area_iptu_m2 else "cadastro_da_ultima_dti")
        imovel["segmento"] = imovel["segmento"] or "apt_condominio"
        if not imovel["logradouro"] or imovel["numero"] is None:
            raise ToolError("Informe sql, ou logradouro e numero.")
        area = imovel["area_iptu_m2"]
        if not area:
            raise ToolError("Informe area_iptu_m2 (a área construída do IPTU, não a privativa).")
        predio = {"logradouro": imovel["logradouro"], "numero": imovel["numero"]}
        quadras = consultar("sq, count(*) AS n", Filtros(**predio),
                            "AND sq IS NOT NULL GROUP BY sq ORDER BY n DESC LIMIT 1")["resultados"]
        if not quadras:
            return {**contexto, "status": "predio_nao_encontrado", "imovel": imovel, "instrucao": (
                "Nenhuma DTI no endereço. Confirme a grafia cadastral com buscar_logradouro.")}
        fim = manifest["max_ano_mes_pag"]
        comum = {"segmento": imovel["segmento"], "de": mes_deslocado(fim, 1 - meses), "ate": fim}
        parecida = {"area_min_m2": round(area * 0.75, 2), "area_max_m2": round(area * 1.25, 2)}
        entorno = {"centro_quadra": quadras[0]["sq"]}
        niveis = [("predio_area_parecida", {**predio, **parecida}), ("predio", predio),
                  ("raio_300m_area_parecida", {**entorno, "raio_m": 300, **parecida}),
                  ("raio_700m_area_parecida", {**entorno, "raio_m": 700, **parecida})]
        qualidade = {"somente_mercado": True, "excluir_atipicos": True, "moeda": "ipca" if ipca else "nominal"}
        metricas = ("count(m2) AS n, round(quantile_cont(m2, 0.25)) AS p25, round(median(m2)) AS mediana, "
                    "round(quantile_cont(m2, 0.75)) AS p75")
        tentativas = []
        for nome, local in niveis:
            stats = (consultar(metricas, Filtros(**local, **comum, **qualidade)).get("resultados") or [{"n": 0}])[0]
            tentativas.append({"nivel": nome, "comparaveis": stats["n"]})
            if stats["n"] >= 5:
                break
        resposta = {**contexto, "imovel": imovel, "periodo": {"de": comum["de"], "ate": fim,
                                                              "referencia": "data da transação"},
                    "moeda": qualidade["moeda"], "base_ipca": ipca["base"] if ipca else None,
                    "tentativas": tentativas}
        if stats["n"] < 5:
            return {**resposta, "status": "amostra_insuficiente", "instrucao": (
                "Menos de 5 vendas comparáveis mesmo a 700 m. Amplie `meses`, confira o segmento ou mostre "
                "o histórico do prédio com listar_transacoes.")}
        filtros_nivel = {**local, **comum}
        resposta.update(
            status="ok", nivel=nome, comparaveis_usados=stats["n"],
            brl_m2={"p25": stats["p25"], "mediana": stats["mediana"], "p75": stats["p75"]},
            valor_estimado_brl={nome_faixa: int(round(stats[q] * area, -3)) for nome_faixa, q in
                                [("inferior", "p25"), ("central", "mediana"), ("superior", "p75")]})
        resposta["comparaveis"] = consultar(
            "CAST(data_transacao AS DATE)::VARCHAR AS data_transacao, logradouro, numero::BIGINT AS numero, "
            "complemento, unidade, andar_provavel, area_m2, round(valor) AS valor_brl, round(m2) AS brl_m2"
            + (", round(distancia_m) AS distancia_quadra_m" if "raio_m" in local else ""),
            Filtros(**filtros_nivel, **qualidade),
            "ORDER BY data_transacao DESC NULLS LAST, sql LIMIT 12")["resultados"]
        # Same place, segment, area and period, before the quality filters: what was left out and why.
        exclusoes = consultar(
            "count(*) AS dtis, count(*) FILTER (mercado_ok AND atipico IS NOT TRUE AND suspeita_escala IS NOT TRUE) "
            "AS usadas, count(*) FILTER (list_contains(motivos_exclusao, 'nao_compra_venda')) AS nao_compra_venda, "
            "count(*) FILTER (list_contains(motivos_exclusao, 'transferencia_parcial')) AS transferencia_parcial, "
            "count(*) FILTER (list_contains(motivos_exclusao, 'area_fora_da_faixa')) AS area_fora_da_faixa, "
            "count(*) FILTER (list_contains(motivos_exclusao, 'preco_m2_fora_da_faixa')) AS preco_m2_fora_da_faixa, "
            "count(*) FILTER (mercado_ok AND atipico) AS atipico, "
            "count(*) FILTER (mercado_ok AND suspeita_escala) AS suspeita_escala",
            Filtros(**filtros_nivel))["resultados"][0]
        resposta["exclusoes"] = exclusoes
        resposta["tendencia_anual"] = consultar(
            "left(periodo, 4) AS ano, count(m2) AS vendas, round(median(m2)) AS mediana_brl_m2",
            Filtros(**{**filtros_nivel, "de": mes_deslocado(fim, -59)}, **qualidade),
            "GROUP BY 1 ORDER BY 1")["resultados"]
        resposta["ressalvas"] = [
            "Faixa = P25, mediana e P75 do R$/m² das vendas comparáveis vezes a área construída do IPTU "
            "(inclui áreas comuns). Valores arredondados ao milhar.",
            "Valores declarados na guia do ITBI, que podem ficar abaixo do preço real.",
            "Andar, vista, vagas, reforma e conservação não entram; os comparáveis mostram unidade e andar provável.",
        ]
        if nome != "predio_area_parecida":
            resposta["ressalvas"].append(f"Poucas vendas no próprio prédio: comparáveis do nível '{nome}'.")
        return resposta

    @servidor.prompt()
    def meu_apartamento(logradouro: Texto, numero: Numero,
                        area_iptu_m2: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None) -> str:
        """Mostra as últimas vendas do prédio e uma faixa indicativa para o apartamento do morador."""
        predio = {"logradouro": logradouro, "numero": numero}
        historico = listar_transacoes(**predio, segmento="apt_condominio", somente_compra_venda=True, limite=5,
                                      campos=["data_transacao", "complemento", "area_m2", "valor_brl", "brl_m2",
                                              "unidade", "natureza", "proporcao_pct", "atipico",
                                              "suspeita_escala"])
        dados = {**contexto, "predio": predio, "ultimas_vendas_nominais": historico.get("registros", [])}
        if area_iptu_m2 is not None:
            dados["estimativa"] = estimar_valor(**predio, area_iptu_m2=area_iptu_m2, meses=36)
        return (
            "Responda ao morador em português. Mostre as últimas vendas registradas com data, área e valor "
            "nominal declarado. Se houver estimativa com status ok, apresente a faixa, a mediana, o mês-base "
            "do IPCA, o período, o nível dos comparáveis (prédio ou entorno) e a amostra, e cite as ressalvas. "
            "Andar, vista e estado de conservação podem influenciar o preço. "
            "Se faltar área, pergunte pela área construída do IPTU após mostrar o histórico. "
            "Com amostra insuficiente, informe a contagem e ofereça ampliar o período. "
            "Se o prédio não tiver registros, confirme a grafia cadastral com buscar_logradouro. "
            "Cite a fonte e o último mês de pagamento. Dados da consulta:\n" + json.dumps(dados, ensure_ascii=False)
        )

    # The SDK drops unknown arguments silently: a call still sending the old nested "filtros" got an
    # unfiltered answer for the whole city. Reject them, in validation and in the published schema.
    # (Private registry, pinned by mcp<3 and guarded by test_argumento_desconhecido.)
    for ferramenta in servidor._tool_manager.list_tools():
        base = ferramenta.fn_metadata.arg_model
        ferramenta.fn_metadata.arg_model = type(base.__name__, (base,), {
            "model_config": ConfigDict(**base.model_config, extra="forbid")})
        ferramenta.parameters = {**ferramenta.parameters, "additionalProperties": False}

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
