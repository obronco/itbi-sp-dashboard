import { safe } from "./state.js";
export async function renderCharts({
  $,
  q,
  fmt,
  fmtMoney,
  charts,
  state,
  wBase,
  wCity,
  src,
  m2,
  maxDataTransacao,
  selYears,
  group,
}) {
  const expanded = state.view === "mapa" && $("#analysis").open;
  if (expanded && window.Chart) {
    // Time series
    const ts = await q(`
    SELECT ano_mes_pag AS ym,
           count(*) AS n,
           sum(valor_transacao)/1e9 AS vgv_bi,
           median(${m2}) AS med_m2
    FROM filt
    GROUP BY 1 ORDER BY 1
  `);

    charts.ts = new Chart($("#chart-ts"), {
      type: "bar",
      data: {
        labels: ts.map((r) => r.ym),
        datasets: [
          {
            label: "Transações",
            data: ts.map((r) => r.n),
            backgroundColor: "rgba(59,130,246,0.7)",
            yAxisID: "y",
          },
          {
            label: "VGV (R$ bi)",
            data: ts.map((r) => r.vgv_bi),
            type: "line",
            borderColor: "#086b62",
            backgroundColor: "transparent",
            yAxisID: "y1",
            tension: 0.25,
          },
        ],
      },
      options: {
        responsive: true,
        interaction: { mode: "index", intersect: false },
        scales: {
          y: { position: "left", ticks: { color: "#526572" }, grid: { color: "#dde4e8" } },
          y1: { position: "right", ticks: { color: "#526572" }, grid: { drawOnChartArea: false } },
          x: { ticks: { color: "#526572", maxRotation: 45 }, grid: { display: false } },
        },
        plugins: { legend: { labels: { color: "#172b36" } } },
      },
    });
  }
  if (state.view !== "transacoes" && window.Chart) {
    // Selection vs the same filters city-wide, by semester of the deal date.
    // Semesters with fewer than three prices are gaps. The current semester is left
    // out because ITBI arrives 1–2 months after the deal.

    const hasLocation = wCity !== wBase;
    const SEM_MIN_N = 3;
    const COMPARISON_MIN_N = 5;
    const limited = (r) => r?.n >= SEM_MIN_N && r.n < COMPARISON_MIN_N;
    const warning = (r) => (limited(r) ? " · Amostra limitada" : "");
    const semExpr = `year(data_transacao) * 10 + CASE WHEN month(data_transacao) <= 6 THEN 1 ELSE 2 END`;
    const [maxY, maxM] = maxDataTransacao.split("-").map(Number);
    const curSem = maxY * 10 + (maxM <= 6 ? 1 : 2);
    // from the first selected payment year (older transações paid later are left out)

    const firstSem = (selYears.length ? Math.min(...selYears) : maxY - 4) * 10 + 1;
    const semQuery = (from, where) =>
      q(`
    SELECT ${semExpr} AS sem, quantile_cont(${m2}, 0.25) AS p25,
           median(${m2}) AS med, quantile_cont(${m2}, 0.75) AS p75, count(${m2}) AS n
    FROM ${from}
    WHERE ${where} AND preco_m2 IS NOT NULL AND ${semExpr} >= ${firstSem} AND ${semExpr} < ${curSem}
    GROUP BY 1 ORDER BY 1`);
    const selSem = await semQuery("filt", "true");
    const citySem = hasLocation ? await semQuery(src, wCity) : selSem;
    const sems = [...new Set([...selSem, ...citySem].map((r) => r.sem))].sort();
    const semLabel = (s) => `${s % 10}º sem ${Math.floor(s / 10)}`;
    const byS = (rows) => Object.fromEntries(rows.map((r) => [r.sem, r]));
    const selBy = byS(selSem),
      cityBy = byS(citySem);
    const val = (r, field) => (r && r.n >= SEM_MIN_N ? r[field] : null);
    const series = [
      {
        label: hasLocation ? "Seleção" : "Cidade",
        by: selBy,
        color: hasLocation ? "#086b62" : "#526572",
        width: 2.5,
      },
      ...(hasLocation
        ? [{ label: "Cidade", by: cityBy, color: "#526572", width: 1.5 }]
        : []),
    ].flatMap((group) =>
      ["med", "p25", "p75"].map((field) => ({
        ...group,
        groupLabel: group.label,
        field,
        label: group.label + " · " + (field === "med" ? "P50" : field.toUpperCase()),
      })),
    );
    if (!$("#m2-sample")) {
      const note = document.createElement("p");
      note.id = "m2-sample";
      note.style.color = "var(--orange)";
      note.textContent =
        "▲ Amostra limitada de 3 ou 4 vendas. A variação percentual considera apenas semestres com pelo menos 5 vendas em cada série.";
      $("#m2-delta").before(note);
    }
    $("#m2-sample").hidden = !series.some(({ by }) => sems.some((s) => limited(by[s])));
    charts.m2 = new Chart($("#chart-m2"), {
      type: "line",
      data: {
        labels: sems.map(semLabel),
        datasets: series.map((sr) => ({
          label: sr.label,
          data: sems.map((s) => val(sr.by[s], sr.field)),
          borderColor: sr.color,
          backgroundColor: sr.color,
          city: hasLocation && sr.by === cityBy,
          fill: sr.field === "p75" ? "-1" : false,
          borderWidth: sr.field === "med" ? sr.width : 1,
          borderDash: sr.field === "med" ? [] : [3, 3],
          pointStyle: sems.map((s) => (limited(sr.by[s]) ? "triangle" : "circle")),
          pointRadius: sr.field !== "med" ? 0 : sems.map((s) => (limited(sr.by[s]) ? 6 : 3)),
          pointHoverRadius: 7,
          spanGaps: false,
          tension: 0,
        })),
      },
      options: {
        responsive: true,
        interaction: { mode: "index", intersect: false },
        scales: {
          y: { ticks: { color: "#526572", callback: (v) => fmt(v) }, grid: { color: "#dde4e8" } },
          x: { ticks: { color: "#526572", maxRotation: 45 }, grid: { display: false } },
        },
        plugins: {
          legend: {
            labels: {
              color: "#172b36",
              boxWidth: 12,
              filter: (item) => series[item.datasetIndex].field === "med",
            },
            onClick: (_, item, { chart }) => {
              const visible = !chart.isDatasetVisible(item.datasetIndex);
              series.forEach((line, i) => {
                if (line.by === series[item.datasetIndex].by) chart.setDatasetVisibility(i, visible);
              });
              chart.update();
            },
          },
          tooltip: {
            filter: (item) => series[item.datasetIndex].field === "med",
            callbacks: {
              label: (c) => {
                const line = series[c.datasetIndex];
                const r = line.by[sems[c.dataIndex]];
                return [
                  `${line.groupLabel} (n=${fmt(r.n)})${warning(r)}`,
                  `P25  ${fmtMoney(r.p25)}`,
                  `P50  ${fmtMoney(r.med)}`,
                  `P75  ${fmtMoney(r.p75)}`,
                ];
              },
            },
          },
        },
      },
    });

    $("#chart-m2").setAttribute(
      "aria-label",
      series
        .map(
          (line) =>
            line.label +
            " · " +
            sems
              .map((sem) => {
                const row = line.by[sem];
                return (
                  semLabel(sem) +
                  " " +
                  fmtMoney(val(row, line.field)) +
                  " (" +
                  fmt(row?.n || 0) +
                  " vendas)" +
                  warning(row)
                );
              })
              .join(", "),
        )
        .join(". "),
    );
    // Both endpoints must have enough observations in both series.
    const okSems = sems.filter((s) => selBy[s]?.n >= COMPARISON_MIN_N && cityBy[s]?.n >= COMPARISON_MIN_N);
    const pct = (a, b) => `${b >= a ? "+" : "−"}${fmt(Math.abs(100 * (b / a - 1)), 0)}%`;
    if (okSems.length >= 2) {
      const [s0, s1] = [okSems[0], okSems[okSems.length - 1]];
      const sel = pct(selBy[s0].med, selBy[s1].med),
        city = pct(cityBy[s0].med, cityBy[s1].med);
      $("#m2-delta").textContent = hasLocation
        ? `${semLabel(s0)} → ${semLabel(s1)}: seleção ${sel}, cidade ${city} (mediana R$/m², mesmos filtros).`
        : `${semLabel(s0)} → ${semLabel(s1)}: P50 ${city}. Filtre um endereço, raio ou região para comparar com a cidade.`;
    } else {
      $("#m2-delta").textContent =
        `Poucas vendas com preço por semestre (mínimo ${COMPARISON_MIN_N}) para comparar.`;
    }
  }
  if (expanded && window.Chart) {
    // Top regions, grouped by the card's selector

    const groupCol = { distrito: "distrito", subpref: "subpref", bairro: "bairro" }[group];
    $("#g-col").textContent = { distrito: "Distrito", subpref: "Subprefeitura", bairro: "Bairro" }[group];
    const bairros = await q(`
    SELECT coalesce(${groupCol}, '(sem ${group === "subpref" ? "subprefeitura" : group})') AS bairro,
           count(*) AS n,
           median(valor_transacao) AS med_val,
           median(${m2}) AS med_m2
    FROM filt
    GROUP BY 1
    ORDER BY n DESC
    LIMIT 15
  `);
    const tb = $("#tbl-bairros tbody");
    tb.innerHTML = bairros
      .map(
        (r, i) => `
    <tr>
      <td>${i + 1}</td>
      <td>${safe(r.bairro || "—")}</td>
      <td class="num">${fmt(r.n)}</td>
      <td class="num">${fmtMoney(r.med_val)}</td>
      <td class="num">${r.med_m2 != null ? fmtMoney(r.med_m2) : "—"}</td>
    </tr>
  `,
      )
      .join("");

    // Tipo de transação pie-ish
    const nats = await q(`
    SELECT natureza, count(*) AS n
    FROM filt
    GROUP BY 1 ORDER BY n DESC LIMIT 8
  `);
    const colors = ["#26998c", "#4789da", "#d89937", "#ef4444", "#a855f7", "#06b6d4", "#ec4899", "#84cc16"];
    charts.nat = new Chart($("#chart-nat"), {
      type: "doughnut",
      data: {
        labels: nats.map((r) => r.natureza?.slice(0, 40) || "?"),
        datasets: [{ data: nats.map((r) => r.n), backgroundColor: colors }],
      },
      options: {
        responsive: true,
        plugins: {
          legend: { position: "right", labels: { color: "#172b36", boxWidth: 12, font: { size: 10 } } },
        },
      },
    });

    // Histogram of values (log-ish buckets)
    const hist = await q(`
    SELECT
      CASE
        WHEN valor_transacao < 200000 THEN '< 200k'
        WHEN valor_transacao < 400000 THEN '200–400k'
        WHEN valor_transacao < 600000 THEN '400–600k'
        WHEN valor_transacao < 800000 THEN '600–800k'
        WHEN valor_transacao < 1000000 THEN '800k–1M'
        WHEN valor_transacao < 2000000 THEN '1–2M'
        WHEN valor_transacao < 5000000 THEN '2–5M'
        ELSE '≥ 5M'
      END AS faixa,
      count(*) AS n
    FROM filt
    GROUP BY 1
    ORDER BY min(valor_transacao)
  `);
    charts.hist = new Chart($("#chart-hist"), {
      type: "bar",
      data: {
        labels: hist.map((r) => r.faixa),
        datasets: [
          {
            label: "Transações",
            data: hist.map((r) => r.n),
            backgroundColor: "rgba(59,130,246,0.75)",
          },
        ],
      },
      options: {
        responsive: true,
        scales: {
          y: { ticks: { color: "#526572" }, grid: { color: "#dde4e8" } },
          x: { ticks: { color: "#526572" }, grid: { display: false } },
        },
        plugins: { legend: { display: false } },
      },
    });
  }
}
