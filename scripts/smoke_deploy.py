#!/usr/bin/env python3
"""
Post-deploy check of https://re.cernum.ia.br against the edition this run built.

1. /health serves the same edition as site/parquet/manifest.json (waits for
   the container to start and for a container on the previous image to be
   replaced).
2. Both resumir_transacoes and comparar_painel serve that edition.
3. The published manifest.json is this edition, and a year file downloads.
4. An edition assembled with files from an older pipeline ("misto") is
   flagged as a warning in the run summary.

Exits 1 on any failure, so the run turns red and GitHub notifies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Cloudflare refuses urllib's default User-Agent.
HEADERS = {"User-Agent": "itbi-deploy-smoke"}


def pedir(url: str, corpo: dict | None = None, metodo: str | None = None, timeout: float = 60):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    cabecalhos = dict(HEADERS)
    if corpo is not None:
        cabecalhos.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    req = urllib.request.Request(url, data=dados, headers=cabecalhos, method=metodo)
    with urllib.request.urlopen(req, timeout=timeout) as resposta:
        return resposta.status, resposta.read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="https://re.cernum.ia.br")
    ap.add_argument("--manifest", type=Path, default=ROOT / "site" / "parquet" / "manifest.json")
    ap.add_argument("--espera", type=float, default=300, help="seconds to wait for /health to serve the edition")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    manifest = json.loads(args.manifest.read_text())
    edicao = manifest["generated"]
    print(f"expected edition {edicao}")

    # 1. Health, until the new container serves this edition
    limite = time.monotonic() + args.espera
    visto = None
    while True:
        try:
            _, corpo = pedir(f"{base}/health", timeout=30)
            visto = json.loads(corpo).get("edicao")
            if visto == edicao:
                break
        except Exception as erro:  # cold start, container being replaced
            visto = f"erro: {erro}"
        if time.monotonic() > limite:
            print(f"::error::/health did not serve edition {edicao} within {args.espera:g} s (last: {visto})")
            return 1
        time.sleep(10)
    print("health ok")

    # 2. One real tool call
    ano = manifest["max_ano_mes_pag"][:4]
    _, corpo = pedir(f"{base}/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "resumir_transacoes",
                   "arguments": {"referencia": "pagamento", "de": f"{ano}-01", "ate": f"{ano}-12"}},
    })
    resposta = json.loads(corpo)
    resultado = resposta.get("result") or {}
    conteudo = resultado.get("structuredContent") or json.loads(resultado.get("content", [{}])[0].get("text", "{}"))
    linhas = conteudo.get("resultados") or [{}]
    if resultado.get("isError") or conteudo.get("edicao") != edicao or not linhas[0].get("transacoes"):
        print(f"::error::MCP call failed or served another edition: {json.dumps(resposta)[:500]}")
        return 1
    print(f"mcp ok ({linhas[0]['transacoes']:,} DTIs paid in {ano})")

    _, corpo = pedir(f"{base}/mcp", {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "comparar_painel", "arguments": {
            "anos_pagamento": [max(manifest["years"], key=lambda part: part["rows"])["year"]], "faixas_area": [60, 90], "segmento": "apt_condominio",
        }},
    })
    retorno = json.loads(corpo).get("result") or {}
    painel = retorno.get("structuredContent") or {}
    if (painel.get("edicao") != edicao or not painel.get("link_painel")
            or not painel.get("indicadores", {}).get("transacoes")):
        print("::error::comparar_painel did not return the current edition, a link and sales")
        return 1
    print("comparar_painel ok")

    # Never log addresses or cadastral identifiers from these calls.
    def chamar(nome, argumentos):
        _, body = pedir(f"{base}/mcp", {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": nome, "arguments": argumentos},
        })
        return json.loads(body).get("result", {}).get("structuredContent") or {}

    vendas = chamar("listar_transacoes", {
        "segmento": "apt_condominio", "somente_mercado": True, "limite": 20,
        "campos": ["logradouro", "numero", "area_m2"], "ate": manifest["ipca"]["base"],
    })
    for venda in vendas.get("registros", []):
        if not (venda.get("numero") and venda.get("logradouro") and venda.get("area_m2")):
            continue
        args_av = dict(logradouro=venda["logradouro"], numero=venda["numero"], area_iptu_m2=venda["area_m2"])
        av = chamar("estimar_valor", dict(args_av, modelo="hierarquico_v1")).get("avaliacao", {})
        if av.get("estado") != "ok":
            continue
        link = urlsplit(av.get("link_painel", ""))
        query = parse_qs(link.query)
        antigo = chamar("estimar_valor", args_av)
        if (av.get("edicao") == edicao and av.get("modelo") == "hierarquico_v1"
                and av.get("calibracao") == "2025-v1" and query.get("modelo") == [av["modelo"]]
                and query.get("edicao") == [edicao] and query.get("view") == ["imovel"]
                and link.netloc == urlsplit(base).netloc and "avaliacao" not in antigo
                and antigo.get("status") == "ok" and isinstance(antigo.get("valor_estimado_brl"), dict)):
            break
    else:
        print("::error::estimar_valor did not return both versions with matching edition and link")
        return 1

    # 3. Static files
    # A Cloudflare edge may still serve the previous manifest after the
    # container switches. Check the ordinary public URL until both agree.
    limite = time.monotonic() + args.espera
    while True:
        _, corpo = pedir(f"{base}/parquet/manifest.json")
        publicado = json.loads(corpo)
        if publicado.get("generated") == edicao:
            break
        if time.monotonic() >= limite:
            print(f"::error::published manifest.json is edition {publicado.get('generated')}, expected {edicao}")
            return 1
        print("Waiting for the public manifest to match the MCP edition…")
        time.sleep(10)
    arquivo = manifest["years"][0]["file"]
    status, _ = pedir(f"{base}/parquet/{arquivo}", metodo="HEAD")
    if status != 200:
        print(f"::error::{arquivo} answered HTTP {status}")
        return 1
    for relative in ("ref/modelo_avaliacao.json", "ref/avaliacao/consulta.sql", "ref/avaliacao/estatisticas.sql"):
        _, body = pedir(f"{base}/{relative}")
        if hashlib.sha256(body).digest() != hashlib.sha256((ROOT/relative).read_bytes()).digest():
            print(f"::error::Arquivo divergente no painel: {relative}")
            return 1
    print(f"files ok ({arquivo})")

    # 4. Data provenance
    if manifest.get("pipeline") == "misto":
        print("::warning::Live edition mixes years from an older pipeline: the Prefeitura blocked the download. "
              "Rebuild locally and refresh the dados release (README, Deploy).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
