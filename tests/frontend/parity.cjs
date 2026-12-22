// Compare the MCP responses against the rendered dashboard, including its actual Chart.js datasets.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

async function check() {
  const base = process.argv[2];
  const cases = await (await fetch(base + "/cases.json")).json();
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(120000);
    await page.route(/maplibre-gl/, (route) => route.abort());
    page.on("pageerror", (e) => console.error(e));
    for (const c of cases) {
      const path = "/" + new URL(c.link_painel).search;
      console.log(path);
      await page.goto(base + path);
      await page.waitForFunction(() => document.querySelector("#status.ok") &&
        document.querySelector("#load-banner").hidden && !document.querySelector("#basis").textContent.includes("faltam") &&
        window.Chart?.getChart("chart-m2"));
      const actual = await page.evaluate(() => {
        const chart = Chart.getChart("chart-m2");
        return {
          values: Array.from(document.querySelectorAll("#kpis .value"), el => +el.innerText.replace(/\D/g, "")),
          excluded: +document.querySelector("#basis").textContent.match(/([\d.]+) fora do padrão/)[1].replaceAll(".", ""),
          labels: chart.data.labels,
          data: chart.data.datasets.map(d => d.data),
        };
      });
      const k = c.indicadores;
      assert.equal(actual.values[0], k.transacoes);
      assert.equal(actual.values[2], Math.round(k.valor_mediano_brl));
      assert.equal(actual.values[4], Math.round(k.mediana_brl_m2));
      assert.equal(actual.excluded, k.atipicas_excluidas);
      const semesters = [...new Set([...c.selecao, ...c.cidade].map(r => r.semestre))].sort();
      assert.deepEqual(actual.labels, semesters.map(s => s.at(-1) + "º sem " + s.slice(0, 4)));
      const groups = c.comparacao_local ? [c.selecao, c.cidade] : [c.selecao];
      assert.equal(actual.data.length, groups.length * 3);
      groups.forEach((group, i) => {
        ["mediana_brl_m2", "p25_brl_m2", "p75_brl_m2"].forEach((key, j) => {
          semesters.forEach((s, t) => {
            const expected = group.find(r => r.semestre === s)?.[key] ?? null;
            const value = actual.data[i * 3 + j][t];
            if (expected === null) assert.equal(value, null);
            else assert.ok(value !== null && Math.abs(value - expected) < 0.01, [key, s, value, expected].join(" "));
          });
        });
      });
    }
  } finally {
    await browser.close();
  }
}
check().catch(e => { console.error(e); process.exitCode = 1; });
