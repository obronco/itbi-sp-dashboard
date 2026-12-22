# Mercado Imobiliário SP — ITBI

Single-page dashboard of real-estate transactions in São Paulo with ITBI payment (official municipal data).

- **Source**: [Prefeitura de São Paulo — Dados das Transações Imobiliárias (ITBI)](https://prefeitura.sp.gov.br/web/fazenda/w/acesso_a_informacao/31501)
- **Lookback**: 2006 to today. The last 5 years load by default; older years load on demand (pick them in *Ano de pagamento do ITBI* or press *Incluir anos anteriores*).
- **Stack**: static HTML + DuckDB-WASM + Chart.js + MapLibre GL (basemap tiles from [OpenFreeMap](https://openfreemap.org/), no API key)
- **Pipeline**: GitHub Actions downloads the yearly Excels, cleans them into one compact Parquet per year (`parquet/itbi_YYYY.parquet` + `manifest.json`), and deploys the page with its data to Cloudflare at https://re.cernum.ia.br, together with the MCP server. The page draws the most recent year first and loads the others in the background.

## Live site

https://re.cernum.ia.br — the MCP server for agents is at https://re.cernum.ia.br/mcp.

## Local development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Download official Excel files into data/
python scripts/download_itbi.py

# Clean + build parquet/itbi_YYYY.parquet + parquet/manifest.json (+ ipca.json)
python scripts/preprocess_itbi.py

# (Optional) the history, into the same folder (~350 MB of Excel, ~10 min)
python scripts/download_itbi.py --years 2006-2021
python scripts/preprocess_itbi.py --years 2006-2021
python scripts/preprocess_itbi.py --manifest parquet   # list every year in the manifest

# (Optional) Rebuild the block → distrito/subprefeitura lookup from GeoSampa.
# geo/quadras_geo.parquet is committed; refresh it only occasionally.
python scripts/build_quadras_geo.py

# Serve (must be same origin for the parquet fetch)
python -m http.server 8080
# open http://localhost:8080
```

## Interface MCP para agentes

O cliente MCP inicia um servidor local por `stdio`. As consultas usam os mesmos arquivos anuais do Explorer e o mapa de distritos do GeoSampa. Cada resposta informa a fonte, a edição dos dados e até quando há pagamentos publicados.

### Conectar um agente

Com Python 3.11 ou superior, execute na raiz do repositório:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-mcp.txt
.venv/bin/python scripts/download_explorer.py
```

O último comando baixa o histórico publicado em `parquet/`. Se você já gerou essa pasta pelo pipeline, use-a diretamente. Para atualizar os dados, execute `scripts/download_explorer.py` com uma nova pasta de destino e informe `--data-dir /caminho/da/nova/pasta` nos argumentos do servidor ao reiniciar o cliente.

Em clientes que aceitam `mcpServers`, substitua os dois caminhos absolutos pelos da sua cópia do projeto.

```json
{
  "mcpServers": {
    "itbi-sp": {
      "command": "/caminho/itbi-sp-dashboard/.venv/bin/python",
      "args": ["/caminho/itbi-sp-dashboard/scripts/itbi_mcp.py"]
    }
  }
}
```

### Servir por HTTP

O mesmo servidor atende por MCP Streamable HTTP em `/mcp`, sem sessão: cada chamada é independente, então várias instâncias podem atender o mesmo cliente. `GET /health` informa a edição servida.

```bash
.venv/bin/python scripts/itbi_mcp.py --transport http              # http://127.0.0.1:8000/mcp
.venv/bin/python scripts/itbi_mcp.py --transport http --host 0.0.0.0 --port 8080   # em contêiner
```

Na primeira execução de cada edição, o servidor monta `itbi.duckdb` ao lado dos Parquet (a junção com as quadras e as tabelas de ruas, cerca de 140 MB) e depois só lê esse banco. `--preparar` monta o banco e sai; a imagem Docker faz isso no build.

Cada consulta tem teto de tempo (`--tempo-limite`, 20 s), e no máximo `--consultas-simultaneas` (4) rodam ao mesmo tempo; as demais esperam uma vaga até o tempo limite. O DuckDB divide entre elas `--memoria` (1GB) e `--threads` (2). Um agrupamento com mais de 5.000 grupos devolve `status="resultado_grande"` em vez dos resultados.

A porta padrão vem de `$PORT` quando definida. Em `127.0.0.1` o servidor só aceita cabeçalhos `Host` e `Origin` locais. Em outra interface essa verificação fica desligada, e o controle de acesso cabe ao proxy à frente.

### Servidor público na Cloudflare

O Worker em `cloudflare/` atende `re.cernum.ia.br`. Os arquivos do Explorer (`site/`) saem como assets estáticos, sem executar o Worker. Só `/mcp` e `/health` passam por ele: cada IP pode fazer 60 requisições por minuto, repassadas a um contêiner `basic` (1/4 vCPU, 1 GiB) criado pelo `Dockerfile` da raiz. A imagem embute a mesma edição publicada no site. O contêiner dorme após 5 minutos sem uso, e a primeira chamada seguinte espera o servidor responder em `/health`.

Conecte o cliente a `https://re.cernum.ia.br/mcp`.

### Perguntas que o agente pode responder

| Pergunta | Ferramenta e recorte |
| --- | --- |
| Até que mês a base cobre pagamentos? Quais segmentos estão disponíveis? | `descrever_base` informa a cobertura, os distritos, os códigos de segmento e os links dos arquivos Parquet. |
| Como a minha rua aparece nos registros? | `buscar_logradouro` com o que a pessoa digitou (`"rua 25 de janeiro"`, `"R. Dr. Arnaldo"`, `"oscar fraire"`) e, se souber, o número do prédio, o CEP ou o distrito. Devolve a grafia cadastral, quantos negócios há na rua e no número, distritos e CEPs. Só com o CEP, lista as ruas desse CEP. |
| Quantas compras e vendas tiveram ITBI pago por distrito em 2025? | `resumir_transacoes` com `agrupar_por="distrito"`, referência `pagamento`, meses de `2025-01` a `2025-12` e `somente_compra_venda=true`. |
| Qual foi a mediana do m² nas vendas integrais de apartamentos em Pinheiros em 2025? | `resumir_transacoes` com referência `transacao`, o mesmo intervalo, distrito `Pinheiros`, segmento `apt_condominio` e `somente_mercado=true`. O resultado inclui quantas DTIs têm preço por m² válido. |
| Quais foram as últimas transações na Rua Direita, no distrito da Sé? | `listar_transacoes` com `logradouro_contem="Direita"` e `distrito="Sé"`. O campo `limite` aceita de 1 a 100 registros, e `ha_mais` indica se há outros. |
| Quais vendas do bloco 3 saíram fora da curva? | `listar_transacoes` com `logradouro` e `numero` do prédio, `complemento_contem="BL 3"` e `ordenar_por="maior_brl_m2"`. Cada registro traz o SQL da unidade, a proporção transmitida, `mercado_ok` com os motivos de exclusão e `atipico` com a razão contra a mediana do prédio. |
| Quantas vezes a mesma unidade foi vendida, e quanto valorizou? | `historico_unidade` com `sql` (o cadastro do IPTU) ou com `logradouro`, `numero` e `unidade` (e `bloco`). Devolve todas as DTIs da unidade e, entre vendas integrais sucessivas, a variação nominal e real (IPCA), também ao ano. |
| Quanto vale um apartamento de 70 m² neste prédio? | `estimar_valor` com `logradouro`, `numero` e `area_iptu_m2`, ou só com o `sql` da unidade. Usa P25, mediana e P75 do R$/m² corrigido das vendas de mercado não atípicas dos últimos 36 meses: no prédio com área parecida (±25%), no prédio todo, ou a 300 m e 700 m, até reunir 5. Traz os comparáveis, o que foi excluído e por quê, e a mediana por ano. |
| Quais vendas parecem ter erro de digitação no valor? | `listar_transacoes` com `campos` incluindo `suspeita_escala` e `razao_valor_venal`: transferências integrais com valor declarado 10× acima ou abaixo do valor venal de referência da guia. |

### Base completa para download

Para análises amplas ou para trabalhar com muitos registros, use os arquivos em vez de paginar `listar_transacoes`. São um Parquet por ano de pagamento, servidos pela CDN da Cloudflare com CORS liberado. O servidor de arquivos não atende leitura parcial (Range), então cada ano é baixado inteiro (até ~4 MB):

- `https://re.cernum.ia.br/parquet/manifest.json`: anos, tamanhos e número de DTIs
- `https://re.cernum.ia.br/parquet/itbi_AAAA.parquet`: um arquivo por ano, de 2006 em diante
- `https://re.cernum.ia.br/parquet/ipca.json`: fatores de correção pelo IPCA por mês
- `https://re.cernum.ia.br/geo/quadras_geo.parquet`: distrito, subprefeitura e coordenadas por quadra fiscal, juntados por `substr(lpad(sql, 11, '0'), 1, 6)`

```sql
-- DuckDB
SELECT segmento, count(*), median(preco_m2)
FROM read_parquet('https://re.cernum.ia.br/parquet/itbi_2025.parquet')
WHERE mercado_ok GROUP BY 1;
```

`descrever_base` devolve a mesma lista com as colunas e seus tipos.

### Quanto vale meu apartamento e quais foram as últimas vendas no prédio?

Em clientes com suporte a prompts MCP, selecione `meu_apartamento` e informe o logradouro cadastral e o número do prédio. O agente recebe até cinco compras e vendas de apartamentos no endereço, ordenadas pela data da transação, com a metragem do IPTU e o valor declarado na ocasião.

Se você também informar `area_iptu_m2` (a área construída no IPTU), o prompt chama `estimar_valor` com uma janela de 36 meses: faixa P25–P75 em reais do mês-base do IPCA, os comparáveis usados (no prédio ou, com poucas vendas, no entorno) e as exclusões. O histórico continua disponível mesmo quando há poucos comparáveis ou quando o morador só conhece a área privativa.

Cada registro de `listar_transacoes` traz também os dados da guia (valor venal de referência, valor financiado, padrão do IPTU; fração ideal e uso sob pedido em `campos`) e o complemento lido por heurística: `unidade`, `bloco`, `andar_provavel` e `vagas` (`"AP 132 E 3VGS"` → unidade 132, andar 13, 3 vagas). O texto original continua em `complemento`. Os filtros `unidade` e `bloco` usam essa leitura.

### Comparar um prédio com o entorno

Os filtros são argumentos diretos de `resumir_transacoes` e `listar_transacoes`, sem objetos aninhados. Para resumir compras e vendas integrais de apartamentos de 60 a 90 m² em um prédio, sem vendas atípicas:

```json
{
  "logradouro": "R VINTE E CINCO DE JANEIRO", "numero": 102,
  "segmento": "apt_condominio", "somente_mercado": true, "excluir_atipicos": true,
  "area_min_m2": 60, "area_max_m2": 90,
  "de": "2024-10", "ate": "2026-09"
}
```

`logradouro` é a grafia cadastral exata (de `buscar_logradouro`); para um trecho do nome, use `logradouro_contem`. Na segunda chamada, troque `logradouro` e `numero` por `centro_logradouro` e `centro_numero` com o mesmo endereço e acrescente `"raio_m": 500`. O raio inclui a quadra do prédio e mede distâncias entre centroides. Se o centro identificar várias ruas ou quadras, o servidor devolve alternativas; escolha uma com `centro_quadra` e repita. `cep` restringe os negócios àquele CEP; `centro_cep` localiza a origem da busca por raio.

Use os mesmos argumentos em `listar_transacoes` para conferir as vendas. `ordenar_por` aceita `recentes`, `antigas`, `maior_valor`, `menor_valor`, `maior_brl_m2`, `menor_brl_m2`, `maior_area`, `menor_area` e, numa busca por raio, `mais_proximas`. `campos` escolhe as colunas e `formato="csv"` devolve uma tabela compacta: 100 registros de um prédio ocupam ~34 mil caracteres em JSON com todas as colunas, ~14 mil em CSV e ~3 mil em CSV com cinco colunas. Enquanto `ha_mais` for verdadeiro, envie `proximo_deslocamento` como `deslocamento` na página seguinte.

`mercado_ok` exige compra e venda, transferência de 99% a 101%, área do IPTU na faixa do segmento e R$/m² entre 100 e 150.000; `motivos_exclusao` diz o que faltou. `atipico` marca R$/m² corrigido pelo IPCA fora de ⅓× a 3× a mediana das vendas de mercado da mesma quadra fiscal e segmento (com ao menos 5 vendas), usando a referência pré-calculada na base inteira. `suspeita_escala` marca transferências integrais com valor declarado fora de 1/10× a 10× o valor venal de referência (mediana dessa razão: ~1,15), provável casa decimal ou zero trocado; `excluir_atipicos` tira os dois. As regras completas e as faixas de área estão em `descrever_base`.

### Comparar distritos e períodos

### Reproduzir o painel pelo MCP

Use `comparar_painel` para obter os indicadores, as séries semestrais de R$/m² da seleção e da cidade e o `link_painel` com os filtros aplicados. Por exemplo, para apartamentos de 60 a menos de 120 m² em Pinheiros, em reais corrigidos pelo IPCA, envie os seguintes argumentos.

```json
{"distrito":"PINHEIROS","segmento":"apt_condominio","faixas_area":[60,90],"moeda":"ipca"}
```

Os anos são os de pagamento do ITBI. Por padrão a ferramenta usa os anos iniciais do site e ativa os filtros de mercado e de atípicos. O painel recalcula a mediana por quadra e segmento dentro do recorte, com pelo menos cinco vendas. A série municipal comparativa retira a localização e usa a base sem essa exclusão. Sem localização, as duas séries coincidem. Os indicadores incluem o semestre corrente. O gráfico considera semestres encerrados pela data de transação, a partir do primeiro ano selecionado, e oculta preços com menos de três observações. Confira a edição retornada, pois o link abre os dados disponíveis no momento do acesso.

Em `comparar_painel`, `listar_transacoes` e `resumir_transacoes`, use `faixas_area` com os inícios 0, 30, 40, 60, 90, 120, 200 ou 300. Cada faixa termina antes do próximo corte. A primeira exige área positiva. Como alternativa, `area_min_m2` e `area_max_m2` incluem os extremos. O parâmetro `fator_area` multiplica a área antes dos filtros e divide o preço por m². A classificação de mercado continua baseada na área original. Em `resumir_transacoes`, as dimensões `semestre` e `faixa_area_painel` permitem cruzar períodos e as oito faixas. A dimensão anterior `faixa_area` preserva os seis intervalos originais.

Para obter a série trimestral de apartamentos por distrito, use `agrupar_por="trimestre"` e `segunda_dimensao="distrito"`. Para obter a referência municipal, repita a chamada apenas com `agrupar_por="trimestre"` e sem filtro geográfico. Cada linha contém a contagem, a soma dos valores, a mediana e os percentis 25 e 75 em reais e em reais por m². As contagens de valores e preços por m² válidos identificam a amostra de cada medida. A dimensão `faixa_area` permite comparar imóveis por metragem usando os intervalos publicados por `descrever_base`.

Os valores são nominais por padrão. Com `moeda="ipca"`, o servidor aplica o índice do mês da transação antes de calcular as estatísticas, mesmo quando o agrupamento usa a data de pagamento. A resposta informa o mês-base. Registros sem índice contam no número de DTIs e têm valor corrigido nulo. A listagem também conserva o valor nominal declarado.

O período é inclusivo e usa a data da transação por padrão. Sem filtros, o servidor consulta todas as DTIs processadas nos anos do manifesto local. Os resultados incluem negócios atípicos. O preço por m² usa a área construída do IPTU ou a área do terreno para terrenos. Como o pagamento pode ocorrer meses depois da transação, a contagem de negócios recentes pode crescer nas próximas edições.

## Deploy (Cloudflare)

The workflow builds `site/` (index.html, assets/, parquet/, geo/), tests the MCP server, copies `site/parquet` into `parquet/` for the container image and runs `wrangler deploy` in `cloudflare/`. It needs the Workers Paid plan (Containers), the `cernum.ia.br` zone in the same account, and the repository secrets `CLOUDFLARE_API_TOKEN` (Workers, Containers, Durable Objects, and Workers Routes/DNS on the zone) and `CLOUDFLARE_ACCOUNT_ID`.

To deploy from your machine, with Docker running and a full edition in `site/` and `parquet/`:

```bash
cd cloudflare && npm ci && npx wrangler deploy
```

The workflow also runs automatically on the 5th of every month (shortly after the municipal monthly release).

The last step, `scripts/smoke_deploy.py`, checks that `/health`, one MCP call and `parquet/manifest.json` serve the edition just built (waiting up to 5 minutes for the container), and fails the run otherwise.

The Prefeitura's server often refuses GitHub-hosted runners. A year the run cannot download comes from a copy built by the current pipeline: `manifest.json` carries `pipeline`, a hash of `download_itbi.py` and `preprocess_itbi.py`. The live site's copy is used when it is current; otherwise the `dados` release, which holds an edition built on another machine; if neither matches, the live copy stays, with a warning. After changing the pipeline while runners are blocked, rebuild locally and refresh the release:

```bash
python scripts/download_itbi.py --years 2006-2026
python scripts/preprocess_itbi.py --out-dir out/recent
python scripts/preprocess_itbi.py --years 2006-2021 --out-dir out/history
mkdir -p out/all && cp out/history/itbi_*.parquet out/recent/itbi_*.parquet out/all/
python scripts/preprocess_itbi.py --manifest out/all
gh release upload dados out/all/itbi_*.parquet out/all/manifest.json --clobber
```

## Download URLs

The Prefeitura renames the current year's Excel every month, so `scripts/download_itbi.py` reads the links from the official page on every run (https://prefeitura.sp.gov.br/web/fazenda/w/acesso_a_informacao/31501) and takes the 5 most recent years. `YEAR_URLS` in that script is only a fallback for a year the page parse misses. Each download's source link is saved next to it (`data/itbi_YYYY.url`); a changed link triggers a fresh download.

## Data notes

- Each row is a paid DTI in the **payment month** (sheet name), not necessarily the transaction month.
- Self-declared values; rural properties and PPI parcelamentos are excluded by the source.
- `preco_m2` is computed only when area (built area, or land area for `terreno`) is within the segment's expected band and the result is between R$ 100 and R$ 150 000.
- Means are sensitive to large corporate deals; prefer medians.
- Values are **nominal** by default. *Valores corrigidos pelo IPCA* expresses every value in R$ of the latest IPCA month, using IBGE's IPCA number index (SIDRA table 1737) by the month of the deal — needed for anything comparing years far apart. The index is committed in `ref/ipca_index.json`, so builds never depend on IBGE being reachable; each deploy runs `scripts/update_ipca.py`, which adds newly published months and commits the file back.
- History (2006 … this year − 5) and the recent years are processed separately, so a DTI re-published across that boundary isn't deduplicated (rare).
- `area_m2` / `preco_m2` use IPTU *built* area, which for condominium units includes the share of common areas and parking — so R$/m² runs below the private-area R$/m² quoted in listings. The dashboard has an optional per-building *privativa ÷ construída* factor.
- **Distrito / subprefeitura** come from `geo/quadras_geo.parquet`: the centroid of each fiscal block (setor + quadra, the first 6 SQL digits) from the [GeoSampa](https://geosampa.prefeitura.sp.gov.br/) WFS, spatially joined to the official 96 distritos / 32 subprefeituras. ~99.95% of rows match. The raw `bairro` field is free text and empty for ~half the rows.
- **Atypical deals** (on by default, toggle in Filtros): rows whose R$/m² (or value, without area) is outside ⅓×–3× the median of the *current filter* for the same segment and fiscal block, judged only where that group has ≥ 5 deals — catches bulk sales booked on a single unit and symbolic values without flagging expensive neighbourhoods.
- **SQL do IPTU** accepts the fiscal identifier with or without punctuation and leading zeros. Prefix short identifiers with SQL to distinguish them from CEPs. Matches come from loaded ITBI records. Unit links include the identifier. The nearby sample excludes the whole address.
- **Salvos** stores address, number, block and optional SQL in browser localStorage under `itbi.enderecos.v1`. Saved searches use the current filters. They stay on the same origin and browser profile and are independent of session history.
- **Período** filters on the transaction date, relative to the latest transaction in the data (the ITBI is paid 1–2 months after the deal, so the last months are incomplete).
- **Raio** (300 m – 2 km) turns the address/CEP filter into a center and returns every deal around it, so other filters (segment, area, period) find comparables nearby; clicking the map picks the center instead, and the map's *locate me* button uses the device's position (never written to the shareable URL). Distance is measured to fiscal-block centroids.
- When the filter lands on a single address, a **building sheet** shows sales per year, unit types (grouped by IPTU area, which units of one type share) and the latest sales.
- **Exportar CSV** downloads every filtered row (50 rows per page), formatted for Excel pt-BR (`;` separator, decimal comma, UTF-8 BOM).
- **Seleção × cidade**: median R$/m² per semester (transaction date) of the selection vs the same filters city-wide without any location filter; triangles mark 3–4 priced sales, fewer than 3 leave a gap, percentage changes require at least 5 per series at both endpoints and the current semester is left out (ITBI lag).
- **Imprimir / PDF**: print stylesheet (white, no sidebar) with a header listing the active filters, an optional name for who prepared it, the date and the link back to the same view; the map prints as a snapshot.
- All filters are mirrored in the page URL, so a filtered view can be shared as a link.
- Exact re-published DTI rows (same property, date, value and street) are deduplicated before the parquet is written.
- The sheets store numbers as Excel numbers (`573915.07`) and, rarely, as Brazilian-formatted text (`573.915,07`); `to_numeric` in `scripts/preprocess_itbi.py` handles both per cell. Until December 2026 it read every cell as text and dropped the decimal point, so values with cents came out 10× or 100× too large (a third of the rows; 2025 summed to R$ 2.4 trillion instead of R$ 141 billion) and *Proporção Transmitida (%)* — a percentage in every year, 0.01 = 0.01% — was misread.
- Guide fields kept since then: `valor_venal` (valor venal de referência of the whole property), `valor_financiado`, `fracao_ideal`, `uso` / `desc_uso` and `padrao` / `desc_padrao` (IPTU). They add ~25% to each year's file.

## License / attribution

Raw data © Prefeitura do Município de São Paulo.  
This processing pipeline and dashboard code are provided as-is for transparency and research use.

### Avaliação individual optativa

Na ficha, informe a área construída do IPTU e selecione **Avaliar**. No MCP, use
`estimar_valor(modelo="hierarquico_v1", logradouro=..., numero=..., area_iptu_m2=...)`
ou `estimar_valor(modelo="hierarquico_v1", sql=...)`. O bloco `avaliacao` contém
a previsão em `valor_brl` e `brl_m2` quando `estado="ok"`. Nos demais estados, confira
`motivo` e, se houver, `alternativas` para informar `quadra`. Os campos externos
continuam a descrever o método legado, inclusive `valor_estimado_brl` e os quartis.
Omitir `modelo` ou usar `legado` mantém a chamada antiga. O link abre a edição
disponível no painel e pode exibir dados mais recentes.

A versão 1 atende apartamentos em condomínio em São Paulo, com janela fixa de
36 meses e tolerância de área de ±25%. O cadastro vem da última declaração
válida na janela. A consulta sem SQL pode incluir a própria unidade. O IPCA
leva os preços ao mês anterior ao corte. As faixas de 50% e 80% refletem
erros retrospectivos por grupo. Uma única venda no endereço requer cautela.
Veja [o estudo e as limitações](docs/plano-avaliacao-hierarquica.md).

Sirva a raiz com `python3 -m http.server 8001 --bind 127.0.0.1` após preparar
os dados. Inclua `ref/modelo_avaliacao.json` e `ref/avaliacao/*.sql` junto ao
painel e ao servidor. Atualizações mensais preservam os parâmetros. Para
monitorar uma edição, gere as previsões com `scripts/calibrar_avaliacao.py`
usando `--inicio` e `--fim` (exclusivo) no primeiro dia do mês e rode
`scripts/monitorar_avaliacao.py DIRETORIO_IMPRESSO` no ambiente de análise.
Não copie resultados individuais para o site. Uma nova calibração requer
versão própria e revisão do relatório. Para reverter, use o legado e
reimplante o commit anterior com os mesmos dados no site e no contêiner.
