import { safe } from "./state.js";
// Building sheet: shown when the filter lands on exactly one address
export async function renderFicha({ $, q, k, area, m2, fmt, fmtDateBR, fmtCompact, fmtMoney }) {
  const card = $("#ficha");
  const [addr] =
    k.n_end === 1
      ? await q(`
    SELECT any_value(logradouro) AS logradouro, any_value(numero) AS numero,
           any_value(distrito) AS distrito, any_value(subpref) AS subpref
    FROM filt`)
      : [null];
  if (!addr || !addr.numero || addr.numero === 99999) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  $("#ficha-title").textContent =
    `Histórico deste endereço — ${addr.logradouro}, ${addr.numero}` +
    (addr.distrito ? ` · ${addr.distrito}` : "") +
    ` · ${fmt(k.n)} ${k.n === 1 ? "venda" : "vendas"} no filtro`;

  const anos = await q(`
    SELECT year(data_transacao) AS ano, count(*) AS n,
           median(valor_transacao) AS med_val, median(${m2}) AS med_m2
    FROM filt GROUP BY 1 ORDER BY 1 DESC`);
  $("#ficha-anos tbody").innerHTML = anos
    .map(
      (r) => `<tr>
      <td>${r.ano}</td><td class="num">${fmt(r.n)}</td>
      <td class="num">${fmtMoney(r.med_val)}</td><td class="num">${r.med_m2 != null ? fmtMoney(r.med_m2) : "—"}</td>
    </tr>`,
    )
    .join("");

  // Units of one type share the same IPTU area, so area ≈ tipologia
  const tipos = await q(`
    SELECT round(${area}) AS area, segmento, count(*) AS n,
           median(valor_transacao) AS med_val, median(${m2}) AS med_m2,
           max(data_transacao) AS ult_data, arg_max(valor_transacao, data_transacao) AS ult_val
    FROM filt WHERE area_m2 > 0
    GROUP BY 1, 2 ORDER BY n DESC, area LIMIT 12`);
  $("#ficha-tipos tbody").innerHTML =
    tipos
      .map(
        (r) => `<tr>
      <td class="num">${fmt(r.area)} m²</td><td>${safe(r.segmento || "—")}</td><td class="num">${fmt(r.n)}</td>
      <td class="num">${fmtMoney(r.med_val)}</td><td class="num">${r.med_m2 != null ? fmtMoney(r.med_m2) : "—"}</td>
      <td>${fmtDateBR(r.ult_data)} · ${fmtCompact(r.ult_val)}</td>
    </tr>`,
      )
      .join("") || `<tr><td colspan="6" style="color:var(--muted)">Sem área no cadastro.</td></tr>`;

  const ult = await q(`
    SELECT data_transacao, coalesce(complemento, '—') AS complemento, ${area} AS size, valor_transacao, ${m2} AS preco_m2
    FROM filt ORDER BY data_transacao DESC NULLS LAST LIMIT 8`);
  $("#ficha-ultimas tbody").innerHTML = ult
    .map(
      (r) => `<tr>
      <td>${fmtDateBR(r.data_transacao)}</td><td>${safe(r.complemento)}</td><td>${fmt(r.size)} m²</td>
      <td class="num">${fmtMoney(r.valor_transacao)}</td><td class="num">${r.preco_m2 != null ? fmtMoney(r.preco_m2) : "—"}</td>
    </tr>`,
    )
    .join("");
}
