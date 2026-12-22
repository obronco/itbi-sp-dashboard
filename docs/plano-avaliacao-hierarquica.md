# Avaliação hierárquica de apartamentos no painel e no MCP

Plano de implementação • 22/12/2026 • ponto de partida local `3ff30dd`

## Resultado esperado

Ao consultar uma unidade pelo SQL do IPTU ou um endereço com área construída, o usuário recebe uma estimativa central em reais e em R$/m², os comparáveis que a sustentam, a contribuição do prédio e do entorno, o último negócio comparável e intervalos de previsão validados. O link do MCP abre a mesma avaliação no painel. O escopo inicial é apartamento em condomínio na cidade de São Paulo.

A mudança se limita à avaliação individual. Preservar o gráfico histórico, os indicadores agregados, o mapa e a ferramenta `comparar_painel`. A meia-vida de nove meses foi testada para segmentos do mercado e não faz parte deste modelo.

## Como retomar

1. Trabalhar em `/home/leo/itbi-sp-dashboard`. Conferir o estado do diretório e as alterações posteriores ao plano. O diretório compartilhado contém trabalho local que deve ser preservado.
2. Começar pela reprodução do teste e pela calibração. Só promover resultados obtidos com a mesma regra que irá para produção.
3. Implementar e testar em etapas. O envio à `main` aciona publicação automática. Manter o trabalho local ou em branch até a autorização de publicação.
4. Registrar neste documento ou em relatório vinculado os resultados de cada etapa, edição dos dados, pendências e comandos executados. Se a sessão terminar, deixar explícita a primeira tarefa incompleta.

```bash
git status --short --branch
git log -1 --oneline
ls -lh scripts/testar_*.py data/analises/hierarquia* parquet/manifest.json parquet/ipca.json
.venv/bin/python -m unittest tests/test_itbi_mcp.py tests/test_preprocess.py
node tests/frontend/semesters.mjs
node tests/frontend/years.mjs
```

Na elaboração deste plano, `scripts/testar_hierarquia.py`, `scripts/testar_ancoragem.py` e `scripts/testar_tendencia.py` estavam fora do controle de versão. O primeiro é necessário para a reprodução. Revisá-lo e incluí-lo explicitamente no trabalho. Os outros dois documentam experimentos independentes. A pasta `data/` é ignorada pelo Git. Manter nela os resultados por transação e versionar apenas código, parâmetros e relatórios agregados.

Se o script hierárquico faltar em outro checkout, recuperá-lo do workspace original antes de reproduzir a análise. O comando atual `.venv/bin/python scripts/testar_hierarquia.py` recalcula os CSVs, mas não grava o Parquet intermediário. Implementar uma opção de saída explícita e usar nomes por edição para preservar a referência.

## Evidência e hipótese

O teste local usou 153.503 vendas de janeiro de 2022 a dezembro de 2024 para selecionar parâmetros. A avaliação posterior incluiu 103.519 vendas de janeiro de 2025 a setembro de 2026. O comparativo usou as 102.960 vendas em que os dois métodos produziram estimativa. A cobertura foi de 99,46%. A referência foi uma reprodução retrospectiva do MCP, com exclusão da unidade e restrição temporal.

| Comparáveis no prédio | Vendas avaliadas | Erro absoluto percentual mediano da referência | Hierárquico |
|---|---:|---:|---:|
| Nenhum | 8.056 | 22,42% | 22,42% |
| 1 a 4 | 26.139 | 18,58% | 14,08% |
| 5 ou mais | 68.765 | 9,47% | 9,47% |
| Total | 102.960 | 11,81% | 11,05% |

O ganho principal veio de aproveitar os poucos comparáveis do prédio. No grupo de 1 a 4, usar o prédio sem ponderação já reduziu o erro a 14,35%. O peso do entorno produziu o ganho adicional até 14,08%. O percentil 90 do erro absoluto no conjunto todo ainda foi 51,14%. Com apenas uma venda no prédio, o erro mediano caiu, mas a média dos erros absolutos subiu de 42,64% para 43,84%. Tratar esse caso como baixa evidência e reavaliar a cauda antes de promover a versão.

Esses números são referências de uma edição local. Os intervalos de 50% e 80% ainda não foram calibrados. Não publicar limites obtidos pela soma ou subtração do erro mediano.

## Etapa 1 — Congelar a definição e reproduzir os resultados

- [x] Registrar a edição de `parquet/manifest.json`, a base do IPCA, os anos e os arquivos disponíveis. Conferir `geo/quadras_geo.parquet`, versões de DuckDB e dependências de análise. Não modificar o banco de produção para rodar o teste.
- [x] Inspecionar `data/analises/hierarquia.parquet`, `hierarquia_treino.csv` e `hierarquia_teste.csv`. Verificar datas, contagens e colunas. O Parquet existente não carrega todos os identificadores para auditar exclusões. Regerar a partir da fonte ao mudar a regra.
- [x] Tornar o teste reproduzível por linha de comando, com diretório de dados, datas, saída, semente, identificação da edição e opção de reutilizar resultados compatíveis. Não depender de arquivos em `/tmp`.
- [x] Reexecutar a configuração vencedora de 36 meses, ±25%, preço corrigido e constante 0,25. Comparar as previsões individuais, a cobertura e o erro nos sete trimestres. Identificar diferenças de edição antes de comparar totais.
- [x] Documentar diferenças entre o experimento e a versão atual de `estimar_valor`. A base local usada no estudo não tinha `valor_venal`. O MCP também remove `suspeita_escala`. O experimento usou quadra fiscal da unidade, enquanto o MCP escolhe a quadra mais frequente do endereço. O MCP legado pode incluir o próprio SQL. Preservar os resultados antigos e repetir o teste com as regras definitivas.

**Saída** — relatório agregado de reprodução com contagens, cobertura, métricas e divergências explicadas.

## Etapa 2 — Definir uma única regra para os dois ambientes

### Identidade e período

- [ ] Usar `apt_condominio` na primeira versão. Manter o comportamento legado para outros segmentos e janelas diferentes de 36 meses. Informar o motivo quando o usuário solicitar a versão nova fora do domínio validado. Revisar o prompt `meu_apartamento`, que hoje chama `estimar_valor` com 24 meses.
- [ ] Normalizar SQL para 11 dígitos, logradouro sem diferença de caixa ou acento, número e quadra de seis dígitos. Usar SQL para resolver área, segmento e endereço conhecidos até o corte. Documentar eventual substituição por área informada. Excluir todas as vendas do SQL avaliado dos comparáveis. Sem SQL, sinalizar que a identidade da unidade não foi confirmada.
- [ ] Distinguir endereço, quadra e edifício. Um endereço pode reunir torres. Se houver mais de uma quadra plausível, devolver alternativas e permitir escolha explícita. Não misturar imóveis de quadras diferentes por coincidência de nome e número.
- [ ] Usar a área construída do IPTU. Separar área-alvo do filtro de área dos comparáveis. Não aplicar o fator de área privativa do gráfico a uma avaliação calibrada em área construída. Não confundir a faixa de ±25% com uma margem de erro de preço.
- [ ] Definir `corte` como primeiro dia do mês avaliado. Para a edição corrente, propor o primeiro dia após o último mês de pagamento com cobertura e índice disponíveis. Devolver o mês usado, inclusive se for anterior ao calendário corrente. Na simulação mensal, usar apenas negócios com data de transação e mês de pagamento anteriores ao corte. Restringir a janela a `[corte − 36 meses, corte)`.
- [ ] Corrigir R$/m² pelo IPCA do mês da venda para o mês anterior ao corte. Com fatores para uma base comum, aplicar `preco_m2 × fator_mes_venda / fator_mes_referencia`. Confirmar os índices e tratar lacunas explicitamente. Registrar a defasagem de publicação do IPCA na simulação. Não substituir índice ausente por 1 silenciosamente.

### Qualidade e seleção de comparáveis

- [ ] Exigir área e preço positivos, segmento compatível e `mercado_ok`. Usar a mesma política para `suspeita_escala` nas duas implementações, inclusive quando os campos não existirem. Não aplicar retrospectivamente marcas pré-calculadas com vendas posteriores.
- [ ] Reproduzir o controle de atípicos por quadra e segmento. A partir de cinco vendas válidas, excluir preços reais fora de ⅓ a 3 vezes a mediana real da referência. Definir exatamente a base da mediana e a ordem das exclusões. O experimento usou todo o passado disponível para a referência. Os comparáveis são restritos aos 36 meses.
- [ ] O navegador pode ter só os anos recentes. Para a referência histórica, preferir uma tabela pequena de medianas por edição, segmento e quadra, gerada no pipeline e compartilhada pelos dois ambientes. Se a regra excluir também o SQL-alvo do cálculo da referência, garantir que o artefato permita essa exclusão ou calcular pelo mesmo serviço. Alternativa mais simples é restringir a referência aos 36 meses nos dois lados e repetir o teste antes de adotá-la.
- [ ] Selecionar vendas no mesmo endereço e quadra, outra unidade quando conhecida, área entre `0,75 A` e `1,25 A` inclusive. Não arredondar antes de comparar. Usar a mediana real dessas vendas como `P_predio` e sua contagem como `n`.
- [ ] Para o entorno, excluir todo o endereço do alvo e aplicar a mesma tolerância. Usar centroides de quadra e a mesma distância em metros nas duas plataformas, com constantes 110574 e 111320, cosseno da latitude central e sem arredondamento intermediário. Usar 300 m se houver pelo menos cinco vendas externas, senão testar 700 m completos. O raio maior já contém o menor.
- [ ] Definir o último comparável como a venda elegível mais recente no prédio. Mostrar data, área, R$/m² nominal, preço corrigido e mês-base. Se houver empate de data, indicar quantas vendas ocorreram e usar a mediana do dia ou listar todas de forma determinística. Não confundir a última venda do próprio SQL com um comparável.

### Cálculo e alternativas

Quando houver comparáveis dos dois lados, calcular com precisão integral.

```text
w_predio  = n / (n + 0,25)
w_entorno = 1 - w_predio
preco_m2  = w_predio × P_predio + w_entorno × P_entorno
valor_brl = preco_m2 × area_iptu_m2
```

| Situação | Resultado |
|---|---|
| n ≥ 1 e pelo menos 5 vendas externas até 700 m | Aplicar a fórmula, mesmo com 1 a 4 vendas no prédio |
| n = 0 ou entorno insuficiente | Usar a sequência de referência do experimento, informando o nível efetivo |
| Nenhum nível com pelo menos 5 vendas | Retornar amostra insuficiente, sem preço fabricado |
| Endereço ambíguo ou área inválida | Devolver ação específica para corrigir a entrada |
| Falta de geolocalização, partição ou índice | Distinguir dado ausente de ausência de vendas. Não calcular sobre histórico parcial como se fosse integral |

Na sequência de referência, procurar cinco vendas no endereço com área parecida, depois no endereço inteiro, depois em 300 m e 700 m com área parecida. Nessa alternativa os raios podem incluir o prédio porque não há mistura de duas medianas. Preservar a exclusão do SQL quando conhecido. Informar se o preço veio de mistura ou de referência única. Não exibir pesos fictícios. Arredondar só na apresentação e definir uma regra comum de arredondamento para reais e centavos.

Exemplo de teste com dois comparáveis no prédio, R$ 13.000/m² no prédio, R$ 11.650/m² no entorno e área de 100 m². Os pesos são 8/9 e 1/9. O preço combinado é R$ 12.850/m² e o valor central é R$ 1.285.000.

## Etapa 3 — Calibrar os intervalos de previsão

- [ ] Criar `scripts/calibrar_avaliacao.py` aproveitando a geração mensal de `scripts/testar_hierarquia.py`. Salvar por previsão o corte, identificador técnico do prédio, contagens, nível efetivo, preço previsto e preço observado na mesma unidade monetária.
- [ ] Separar seleção de hiperparâmetros, calibração e avaliação temporal. Proposta inicial para uma repetição limpa dentro da base disponível é selecionar a regra em 2022–2023, calibrar em 2024 e avaliar em 2025–setembro/2026. Como a análise anterior já consultou esses períodos, classificar esse teste como retrospectivo. Reservar dados posteriores ainda não usados para validação prospectiva. Não escolher novos parâmetros pelo desempenho no período final.
- [ ] Para manter a configuração original já escolhida em 2022–2024, rodar também uma verificação com parâmetros congelados, calibração em 2025 e avaliação em janeiro–setembro de 2026. Excluir da calibração negócios cujo pagamento ainda não era conhecido no início do teste. Não reintroduzir alvos futuros pela mediana, IPCA ou resolução do cadastro.
- [ ] Avaliar separadamente consultas por SQL e por endereço com área. A validação por SQL deve considerar também a disponibilidade prévia de área cadastrada. O teste original usou área da própria venda como se já fosse conhecida. Medir e comunicar a cobertura para cada caso.
- [ ] Para cada previsão positiva calcular `r = valor_realizado / valor_previsto`. Agrupar inicialmente por 0, 1, 2, 3–4, 5–9, 10–19 e 20+ comparáveis. Separar os níveis alternativos se houver amostra suficiente. Registrar contagem de vendas, quantidade de prédios, mediana do erro absoluto, viés e percentis de r.
- [ ] Faixa de 50% igual a `valor_previsto × [Q25(r), Q75(r)]`. Faixa de 80% igual a `valor_previsto × [Q10(r), Q90(r)]`. Os limites podem ser assimétricos. Os quartis dos preços dos comparáveis continuam sendo uma estatística descritiva distinta.
- [ ] Definir antes da avaliação a política para grupos escassos. Sugestão inicial de 200 vendas e 30 endereços por grupo. Quando insuficiente, agrupar classes adjacentes da mesma modalidade ou omitir a faixa com justificativa. Identificar o grupo realmente utilizado.
- [ ] Medir cobertura observada, largura relativa, erro mediano, erro médio, P90, viés e fração dentro de ±10% por trimestre e grupo. Calcular incerteza com reamostragem de endereços inteiros e semente registrada. Verificar sensibilidade a vendas atípicas de preço muito baixo e ao atraso do ITBI.
- [ ] Comparar na mesma amostra o método legado, a referência retrospectiva, o prédio sem mistura e o novo modelo. Reportar à parte a cobertura de cada método. Mostrar separadamente o grupo de uma venda e os casos sem localização.

**Critérios propostos para promoção** — redução do erro mediano no grupo de 1 a 4 e no total, sem perda relevante de cobertura ou deterioração material da cauda. Como limites iniciais de investigação, usar queda de cobertura superior a 0,5 ponto percentual ou aumento de P90 superior a 2 pontos. Para os intervalos, investigar desvios de cobertura superiores a 3 pontos no agregado ou 5 pontos nos grupos com amostra suficiente. São metas de engenharia a validar, não garantias estatísticas. Se as faixas falharem, não anunciá-las como calibradas.

## Etapa 4 — Compartilhar parâmetros, dados e consultas

- [ ] Criar `ref/modelo_avaliacao.json` com versão do modelo, versão da calibração, edição de origem, períodos, moeda, escopo, janela, tolerância, raios, mínimos, constante, regras de qualidade, quantis, amostra e cobertura observada por grupo. Gravar apenas parâmetros aprovados e números calculados. Validar esquema, unidades, ordem dos quantis e ausência de valores não finitos.
- [ ] Preferir SQL comum em `ref/avaliacao/` para selecionar candidatos e calcular estatísticas. Usar adaptadores estreitos para diferenças de esquema entre o DuckDB nativo e o WASM. Parametrizar entradas de usuário. Evitar dependência de interpolação de textos e recursos exclusivos de uma versão do motor.
- [ ] No servidor, examinar `preparar_banco` e `assinatura_edicao` em `scripts/itbi_mcp.py`. Se novas colunas ou tabelas persistirem no banco, atualizar `VERSAO_BANCO` e a chave de invalidação. No navegador, usar histórico bruto com filtros próprios, sem reutilizar a tabela `filt` limitada à unidade ou à localização.
- [ ] Empacotar só os arquivos necessários. Atualizar `.dockerignore` e `Dockerfile`, que hoje restringem os arquivos copiados. Atualizar a montagem de `site/` em `.github/workflows/update.yml`, os ambientes de teste e o fluxo local documentado no README. Garantir a mesma versão e hash no site e no contêiner.
- [ ] Separar atualização mensal de dados de recalibração. Manter parâmetros congelados por versão. Gerar relatório de monitoramento nas novas edições. Recalibrar em trabalho separado, com comparação explícita e possibilidade de retorno à versão anterior.

## Etapa 5 — Evoluir o MCP sem quebrar clientes

Arquivos principais — `scripts/itbi_mcp.py`, `tests/test_itbi_mcp.py`, `README.md`.

- [ ] Extrair o cálculo legado sem alterar sua resposta. Adicionar um argumento opcional, por exemplo `modelo="legado" | "hierarquico_v1"`, preservando o padrão atual durante a validação. Garantir que o novo caminho também rode quando o legado retornaria amostra insuficiente.
- [ ] Preservar o objeto atual `valor_estimado_brl` com `inferior`, `central` e `superior`, bem como `brl_m2`, `tentativas`, `comparaveis`, `exclusoes` e `tendencia_anual`. Não trocar um objeto por um número. Manter as estatísticas antigas identificadas como referência. Usar um novo bloco `avaliacao` para a previsão. Na chamada explícita da versão nova, tornar inequívoco qual valor apresentar e qual é a referência antiga.
- [ ] Incluir em `avaliacao` o estado, modelo, versão de calibração, origem da área, moeda, mês de referência, corte, janela, preço central por m², valor total, pesos, medianas e contagens, raio, nível efetivo, último negócio, limites de 50% e 80%, erro histórico do grupo, motivo de eventual indisponibilidade e link. Marcar comparáveis por origem e limitar a lista sem truncar as contagens.
- [ ] Manter mensagens específicas para endereço ambíguo, ausência de área, falta de amostra e modelo fora do domínio. Diferenciar ausência de estimativa de ausência de intervalo. Atualizar `descrever_base`, instruções e o prompt `meu_apartamento`. Preservar o esquema plano sem `$ref`.
- [ ] Gerar `link_painel` com a URL pública configurada, `view=imovel`, SQL ou rua exata e número, quadra quando conhecida, área informada, segmento, versão e parâmetros de avaliação. Usar codificação de URL. Documentar que o link abre a edição disponível. Mostrar aviso se a edição do link tiver mudado.
- [ ] Validar a consulta sob limites da Cloudflare, inclusive com duas consultas simultâneas. Medir tempo de resposta, memória e quantidade de leituras. Evitar recalcular consultas de cidade inteira por unidade.

## Etapa 6 — Integrar à ficha do imóvel

Arquivos principais — `index.html`, `assets/js/app.js`, `assets/js/property.js`, `assets/js/state.js`, `assets/js/cadastro.js`, `assets/js/saved.js`, `assets/css/layout.css` e `assets/css/print.css`. Isolar cálculo e apresentação em `assets/js/avaliacao.js`.

- [ ] Inserir um bloco compacto na ficha, próximo a `#comparison`. Na primeira linha, mostrar preço central, R$/m², área usada e mês-base. Exibir os intervalos e um aviso quando houver poucos comparáveis. Deixar lista detalhada e metodologia recolhidas.
- [ ] Em busca por SQL, preencher a área do último cadastro válido e permitir edição. Em endereço sem SQL, solicitar a área construída sem presumir a mediana do edifício. Limpar qualquer substituição ao trocar de imóvel. Preservar a área ao abrir um link ou voltar pelo navegador.
- [ ] Apresentar prédio e entorno com contagem, mediana, peso e raio. Mostrar o último negócio com data, metragem e valores. Quando o método usar uma única fonte, explicar a escolha. Distinguir explicitamente intervalo de previsão e dispersão dos comparáveis.
- [ ] Separar a avaliação padronizada dos filtros exploratórios. Área do alvo, segmento, modelo e período precisam estar visíveis. As escolhas gerais de ano, IPCA, raio e área não devem alterar silenciosamente a previsão de 36 meses. Se os filtros retirarem todas as transações da ficha, manter a identidade resolvida e explicar a diferença.
- [ ] Reusar a fila de `loadYears` e `loadedYears` para as partições necessárias. Não modificar a seleção de anos do usuário. Se faltar arquivo, mostrar o estado parcial e a opção de tentar novamente. Impedir que um resultado antigo apareça após troca de endereço, usando a geração da busca. Guardar cache por edição, versão, imóvel, área e corte.
- [ ] Testar telas estreitas, teclado, temas claro e escuro, impressão, links diretos e itens salvos. Não exibir informações pessoais adicionais nem transmitir consultas locais para outro serviço sem decisão explícita.

## Etapa 7 — Testes obrigatórios para considerar o trabalho pronto

| Frente | Casos | Aceitação |
|---|---|---|
| Unidade | n igual a 0, 1, 2, 4, 5 e 20, constante 0,25, exemplo de R$ 1.285.000 | Pesos somam 1 quando há mistura. Sem duplicação ou divisão por zero |
| Período | Primeiro e último dia da janela, mês de corte, pagamento tardio, índice ausente | Sem vazamento de informação posterior e sem correção duplicada |
| Área e localização | ±25% exatos, 300 e 700 m, endereço com acento, SQL com zeros, torres, quadra ambígua | Inclusão nos limites, exclusão do alvo e do prédio no entorno |
| Qualidade | Suspeita de escala, 4 e 5 observações na quadra, índice incompleto, arquivo antigo | Mesmas exclusões e motivos nos dois motores |
| Calibração | Grupo escasso, limites assimétricos, previsão nula, quantis empatados | Faixa de 50% contida na de 80%, sem dados inventados |
| MCP | Sem argumento novo, versão explícita, erro de entrada, segmento não residencial, prompt | Contrato legado preservado e documentação coerente |
| Navegador | Troca rápida de endereço, falha de download, histórico parcial, voltar, link, impressão | Sem resposta obsoleta, sem perda de filtros nem bloqueio da ficha |
| Paridade | Mesma edição e casos sintéticos em DuckDB nativo e WASM | Contagens, versão, raio e nível idênticos. Diferença monetária de até R$ 0,01 antes da formatação e pesos dentro de 0,000001 |

Ampliar `tests/frontend/parity.py` e `tests/frontend/parity.cjs` para gerar respostas reais do MCP e abrir seus links no Chromium. Incluir casos de uma venda, duas vendas, cinco ou mais, só entorno, raio ampliado e dados insuficientes. A comparação deve usar campos numéricos e estados, inclusive quando o valor visível é arredondado. Manter o teste existente de `comparar_painel`. Em `tests/frontend/browser.cjs`, verificar o fluxo de uso nos três navegadores.

Comandos de referência para o teste de paridade atual, após instalar as dependências do projeto e o Playwright conforme os workflows.

```bash
set -eu
site=$(mktemp -d)
PYTHONPATH=. .venv/bin/python tests/frontend/parity.py "$site"
.venv/bin/python -m http.server 18765 --bind 127.0.0.1 --directory "$site" &
server=$!
trap 'kill "$server"' EXIT
node tests/frontend/parity.cjs http://127.0.0.1:18765
```

## Etapa 8 — Publicar e verificar

- [ ] Revisar o diff e separar commits de reprodução, calibração, motor, MCP, interface e testes. Não incluir dados brutos, bancos, caches nem resultados identificáveis. Verificar `git diff --check` e arquivos novos.
- [ ] Disponibilizar primeiro por seleção explícita de versão. Para uso padrão, confirmar o resultado da validação e a política de compatibilidade. Documentar como desativar o modelo novo e manter a versão anterior.
- [ ] Após autorização, acompanhar os workflows `frontend.yml` e `update.yml` até o fim. Ampliar `scripts/smoke_deploy.py` com uma chamada à nova versão e verificação do link, edição e versão. Manter a espera pela propagação do manifesto na CDN.
- [ ] Conferir em produção pelo menos um endereço com 1 a 4 comparáveis e um com 5 ou mais. Comparar MCP e navegador. Não divulgar endereço ou SQL em logs públicos de CI. Validar a versão antiga pela mesma chamada de antes.
- [ ] Entregar relatório com cobertura e erros fora da amostra, intervalos e cobertura real, limitações, alterações de contrato, testes executados, versão implantada e procedimento de reversão. Se não publicado, declarar o que permanece local.

## Texto para iniciar a próxima sessão

> Leia `docs/plano-avaliacao-hierarquica.md` e execute o plano de avaliação hierárquica de apartamentos do início até a validação local do MCP e do dashboard. Comece conferindo os arquivos locais não rastreados e reproduzindo o estudo. Preserve as consultas atuais e mantenha o modelo novo optativo. Calibre e valide os intervalos antes de exibi-los. Se uma métrica falhar, investigue e documente a consequência sem alterar o conjunto de teste para obter um resultado favorável. Atualize o plano ao concluir cada etapa. Deixe os testes e o relatório prontos para revisão antes de publicar.

## Diário local

Em 22/12/26, base 3ff30dd, manifesto 2026-12-05T19:53:43+00:00, 21 partições anuais itbi_2006 até itbi_2026, pagamento e IPCA até outubro/26, geo/quadras_geo.parquet local. DuckDB 1.5.6, pandas 3.1.2, numpy 2.5.5. Rodei `.venv/bin/python scripts/testar_hierarquia.py --saida data/analises` em memória. O Parquet antigo vai de 03/01/22 a 30/09/26, sem SQL. EXCEPT ALL de dia, prédio, preço, n36_25, r36_25, vizinhos e atual deu zero diferenças em 257.022 linhas. CSV de treino confirma 36/25/r/0,25 em 153.503 alvos. Teste com 102.960 comuns de 103.519 (99,46%), sem divergências nos sete trimestres de [reprodução](reproducao.csv). A referência original usa toda a história na mediana, exclui o SQL só nos comparáveis, pode juntar quadras no fallback e presume área e quadra da venda. Legado usa quadra modal, inclui o próprio SQL e usa marcas da edição, inclusive escala quando há valor venal (ausente aqui).
