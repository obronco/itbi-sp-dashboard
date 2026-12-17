# Frontend validation

Run from the repository root. Use the project's Python environment with DuckDB and install Playwright as in the frontend workflow. The fixture command takes a new directory and leaves the real Parquet collection untouched.

```sh
python tests/frontend/fixture.py /tmp/itbi-browser-site
python -m http.server 8080 --bind 127.0.0.1 --directory /tmp/itbi-browser-site
```

Run these commands in another terminal.

```sh
node tests/frontend/browser.cjs chromium
node tests/frontend/browser.cjs firefox
node tests/frontend/browser.cjs webkit
```

The fixture contains three fiscal blocks. Each has 60 transactions per payment year. Only the second block is within 500 m of the first. None of the other blocks is within 300 m. The suite blocks MapLibre and fails the first history request deliberately.

## Baseline and destinations

The previous frontend is available at `f21194ae55b83c825bec5c37d72f3792fe00a62c:index.html`. See [desktop](baseline/1440.webp) and [mobile](baseline/360.webp). The browser tests use the versions in index.html. For an edition-specific comparison, serve the repository root on port 8080 with the local Parquet edition generated 2026-12-05 and run `node tests/frontend/regression.cjs`. This test expects that edition, including its IPCA factors. Public data changes separately.

| Original capability | Location |
| --- | --- |
| Street, number, CEP, fuzzy resolution | Search and Filtros |
| Segment and transaction period | Shared toolbar |
| Subprefecture, district, bairro, nature, value and area ranges | Filtros |
| IPCA, private area, market quality, atypical sales, payment year/month, downloads | Filtros |
| Median prices and counts | All views |
| Total value, mean and financing | Explorar mapa |
| Annual sales, unit sizes, latest sales | Buscar imóvel after selecting an address |
| City comparison by transaction semester | Address research and Explorar mapa |
| Hexagons, GPS, radius and metric selector | Explorar mapa |
| Region ranking, payment chart, nature and price distributions | Expand the analysis under Explorar mapa |
| Detailed transactions and full filtered CSV | Transações |
| Link, print and PDF | Results toolbar |
| Source and definitions | Sobre os dados |

The CSV header for nominal constructed area remains `data_transacao;mes_pagamento;logradouro;numero;complemento;bairro;distrito;subprefeitura;cep;sql;segmento;natureza;valor_transacao;area_construida_m2;preco_m2_construido;proporcao_pct;tipo_financiamento;lat;lon`. IPCA and private-area modes change the corresponding columns.

The local regression run reproduced all ten sets of counts, medians and excluded observations. A Chromium smoke run on the original took 6.9 s to first results and 18.1 s to final results. One redesign run took 3.1 s and 8.7 s with local libraries and hardware acceleration disabled. These runs had different network and graphics conditions. They do not establish relative performance or meet the performance measurement gate.

The 2026-12-16 public edition had 453,099 selected rows, BRL 415,000 median transaction value, BRL 4,394 median per square meter and 11,015 excluded observations in both the public preview and production.

## Release checks

The preview is a separate static Worker. Its copies of DATA_URL and GEO_URL point to the existing public origin. Production uses relative URLs. The preview passed live checks of search, radius selection, the map legend, rankings, CSV export and shared links. Before promotion, verify all historical years and measure performance on a common device with the same cache and graphics settings.

For usability testing, record independent completion, time and difficulties for each participant finding sales, reading median price per square meter, comparing the surrounding market, filtering district apartments by price, and exporting. Require at least 12 of 15 successful tasks across three unfamiliar users and success on both first tasks for each person.

After acceptance, use the main workflow and its deployment smoke tests. For a frontend rollback, assemble the same edition and substitute the previous index.html from the revision above for the redesigned entry point. Verify the manifest and health edition before and after. The previous page requires no assets directory. Keep the data, container and MCP revisions fixed.
