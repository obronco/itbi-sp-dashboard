import { safe } from "./state.js";

const cache = new Map();
const money = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const brl = (x) => money.format(x);
const pct = (x) => (x * 100).toFixed(1).replace(".", ",") + "%";
const version = "hierarquico_v1";

async function resource(path) {
  const response = await fetch("./ref/" + path);
  if (!response.ok) throw Error("Arquivo do modelo indisponível");
  return response.text();
}

function render(r, model, mode, override) {
  const messages = {
    escolha_quadra: "Escolha uma quadra na busca.",
    fora_do_dominio: "Esta avaliação cobre apenas apartamentos em condomínio.",
    sem_geolocalizacao: "Quadra sem localização.",
    cadastro_ausente: "Sem cadastro nos 36 meses. Pesquise pelo endereço e informe a área.",
    informe_area: "Informe a área construída do IPTU.",
    amostra_insuficiente: "Amostra insuficiente até 700 m.",
    ipca_incompleto: "Índice incompleto.",
  };
  if (r.estado !== "ok") return messages[r.estado] || "Avaliação indisponível.";
  const group = override ? null : model.grupos[mode][r.grupo];
  const range = (i) => [i, 3-i].map(j => brl(r.valor_brl * group.quantis[j])).join(" a ");
  const last = r.ultimo;
  const mix = r.nivel === "mistura";
  const sources = mix
    ? `Prédio · ${r.n} vendas · ${brl(r.pred)}/m² · peso ${pct(r.peso)}<br>
       Entorno · ${r.raio === 300 ? r.fora300 : r.fora700} vendas até ${r.raio} m · ${brl(r.externo)}/m² · peso ${pct(1-r.peso)}`
    : `Referência única · ${r.raio ? (r.raio === 300 ? r.n300 : r.n700) + " vendas até " + r.raio + " m" :
      r.nivel === "predio" ? r.total + " vendas no endereço, todas as áreas" : r.n + " vendas no prédio com área próxima"}.`;
  return `<p><strong>${brl(r.valor_brl)}</strong> · ${brl(r.estimativa)}/m² · ${r.area} m²</p>
    ${r.n<5 ? "<p>Poucas vendas semelhantes no prédio. Evidência limitada.</p>" : ""}
    ${group ? `Previsão de 50% · ${range(1)}<br>Previsão de 80% · ${range(0)}
    <br><small>Cobertura retrospectiva no grupo · ${pct(group.c50)} e ${pct(group.c80)}</small>` :
    "Sem faixa validada para este grupo ou área substituída."}
    <p>${sources}</p>
    ${last ? `Último dia no prédio · ${last.data_venda} · ${last.vendas} venda(s), medianas de ${last.area} m²,
    ${brl(last.nominal)}/m² nominal e ${brl(last.corrigido)}/m² corrigido.` : ""}
    <details><summary>Comparáveis e método</summary>
    <p>Área construída ±25%. Um endereço pode reunir várias torres. Preços pelo IPCA.
    Os intervalos usam erros de previsão de 2025, distintos dos quartis do gráfico.</p>
    <ol>${(r.comparaveis || []).map(v => `<li>${v.data_venda} · ${v.origem_venda} · ${safe(v.logradouro)} ${v.numero} · ${v.area} m² · ${brl(v.valor)}/m²</li>`).join("")}</ol></details>`;
}

export async function avaliar({ root, state, addr, manifest, ipcaFetch, conn, loadedYears, loadYears, change }) {
  const generation = state.generation;
  const current = () => state.generation === generation && root.contains(result);
  root.innerHTML = `<h3>Avaliação de apartamento · 36 meses</h3>
    <form><label>Área construída do IPTU (m²) <input type="number" step="any" min="0.01" max="5000"></label>
    <button type="submit">Avaliar</button></form><div role="status"></div>`;
  const result = root.querySelector("div");
  const input = root.querySelector("input");
  input.value = state.areaAlvo || "";
  input.required = !state.cadastro;
  root.querySelector("form").onsubmit = event => {
    event.preventDefault();
    state.areaAlvo = input.value === input.dataset.auto ? "" : input.value;
    state.modelo = version;
    state.edicao = manifest?.generated;
    change("imovel");
  };
  if (state.modelo !== version && !state.cadastro) return;
  result.textContent = "Consultando histórico…";
  try {
    const ipca = await ipcaFetch;
    if (!manifest || !ipca) throw Error("IPCA ou manifesto indisponível.");
    const ref = [manifest.max_ano_mes_pag, ipca.base].sort()[0];
    const date = new Date(ref + "-01T00:00:00Z");
    date.setUTCMonth(date.getUTCMonth()+1);
    const cutoff = date.toISOString().slice(0,10);
    const years = new Set();
    for (let i=0;i<36;i++) {
      date.setUTCMonth(date.getUTCMonth()-1);
      years.add(date.getUTCFullYear());
      if (!(ipca.factors[date.toISOString().slice(0,7)]>0)) throw Error("IPCA incompleto.");
    }
    await loadYears([...years]);
    if (!current()) return;
    if ([...years].some(y => !loadedYears.has(y))) throw Error("Histórico parcial. Tente novamente.");
    const args = [state.cadastro || null, addr.logradouro, Number(addr.numero), Number(state.areaAlvo)||null,
      state.block || null, cutoff, ipca.factors[ref]];
    const key = JSON.stringify([manifest.generated, version, ...args]);
    let entry = cache.get(key);
    if (!entry) {
      const [config, sql, stats, cols] = await Promise.all([resource("modelo_avaliacao.json"),
        resource("avaliacao/consulta.sql"),resource("avaliacao/estatisticas.sql"),conn.query("DESCRIBE itbi")]);
      const scale = cols.toArray().some(c => c.column_name === "valor_venal")
        ? "t.is_transferencia_total AND t.valor_venal>0 AND t.proporcao_pct>0 AND t.valor_transacao/(t.valor_venal*t.proporcao_pct/100) NOT BETWEEN 0.1 AND 10" : "false";
      const stmt = await conn.prepare(sql.replace("/*estatisticas*/", stats).replace("/*escala*/", scale));
      try {
        const rows = await stmt.query(...args);
        entry = [JSON.parse(rows.toArray()[0].resultado), JSON.parse(config)];
        cache.set(key,entry);
      } finally { await stmt.close(); }
    }
    if (!current()) return;
    const [r, model] = entry;
    if (state.cadastro && !state.areaAlvo && r.area) input.dataset.auto = input.value = r.area;
    if (state.modelo !== version) { result.textContent = ""; return; }
    root.dataset.resultado = JSON.stringify({ ...r, modelo: model.modelo, calibracao: model.calibracao });
    result.innerHTML = `<small>Hierárquico v1 · IPCA ${safe(ref)} · independente dos filtros do gráfico.
      ${state.cadastro ? "" : "Unidade não confirmada."}
      ${state.edicao && state.edicao!==manifest.generated ? "A edição mudou desde a criação do link." : ""}</small>
      ${render(r,model,state.cadastro ? "sql" : "endereco",state.cadastro && state.areaAlvo)}`;
  } catch (error) {
    if (current()) result.textContent = "Avaliação indisponível. " + error.message;
  }
}
