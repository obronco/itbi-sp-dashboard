// CSV for Excel pt-BR: ";" separator, decimal comma, UTF-8 BOM
export async function exportCsv({ $, q, fmt, lastExprs, ipcaBase }) {
  const { area, m2, priv } = lastExprs;
  const [{ n }] = await q(`SELECT count(*) AS n FROM filt`);
  if (!n) return;
  if (
    n > 100000 &&
    !confirm(`Exportar ${fmt(n)} linhas? O arquivo pode passar de ${fmt((n * 250) / 1e6)} MB.`)
  )
    return;
  const btn = $("#btn-csv"),
    label = btn.textContent;
  btn.textContent = "Gerando…";
  try {
    const rows = await q(`
    SELECT strftime(data_transacao, '%Y-%m-%d') AS data_transacao, ano_mes_pag AS mes_pagamento,
           logradouro, numero, complemento, bairro, distrito, subpref AS subprefeitura, cep, sql,
           segmento, natureza, round(valor_transacao, 2) AS ${$("#f-ipca").checked ? `valor_ipca_${ipcaBase.replace("-", "_")}` : "valor_transacao"},
           round(${area}, 2) AS ${priv ? "area_privativa_m2" : "area_construida_m2"},
           round(${m2}, 2) AS ${priv ? "preco_m2_privativo" : "preco_m2_construido"}${$("#f-ipca").checked ? "_ipca" : ""},
           proporcao_pct, tipo_financiamento, lat, lon
    FROM filt
    ORDER BY data_transacao DESC NULLS LAST`);
    const cols = Object.keys(rows[0]);
    const cell = (v) => {
      if (v == null) return "";
      if (typeof v === "number") return String(Number.isInteger(v) ? v : +v.toFixed(6)).replace(".", ",");
      const t = String(v);
      return /[;"\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t;
    };
    const lines = [cols.join(";"), ...rows.map((r) => cols.map((c) => cell(r[c])).join(";"))];
    const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    const rua = $("#f-rua")
      .value.trim()
      .replace(/[^\w]+/g, "-")
      .toLowerCase();
    a.download = `itbi-sp${rua ? "-" + rua : ""}${$("#f-num").value ? "-" + $("#f-num").value.replace(/\D/g, "") : ""}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  } finally {
    btn.textContent = label;
  }
}
